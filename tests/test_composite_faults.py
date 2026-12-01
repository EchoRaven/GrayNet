import importlib.util
import random
from dataclasses import replace
from pathlib import Path

import pytest

from graynet.environments.containerlab import ContainerlabBackend
from graynet.environments.faults import CompositeFault, FaultController, ScheduledTraffic
from graynet.runtime.commands import CommandError
from graynet.scenarios.definitions import load_case

ROOT = Path(__file__).parent.parent
MESH = load_case(ROOT / "cases" / "mesh_multi_sick")
SINGLE = load_case(ROOT / "cases" / "mesh_jitter")


def _composite(children: list[dict]) -> ContainerlabBackend:
    return ContainerlabBackend(
        replace(MESH, fault={"kind": "composite", "duration_seconds": 300, "faults": children})
    )


@pytest.mark.parametrize(
    ("spec", "options"),
    [
        ({"kind": "link_jitter", "delay_ms": 20, "jitter_ms": 15}, ["delay", "20ms", "15ms"]),
        (
            {"kind": "link_reorder", "delay_ms": 8, "reorder_percent": 30},
            ["delay", "8ms", "reorder", "30%"],
        ),
        ({"kind": "link_corrupt", "corrupt_percent": 3}, ["corrupt", "3%"]),
        ({"kind": "link_duplicate", "duplicate_percent": 5}, ["duplicate", "5%"]),
        ({"kind": "link_rate_limit", "rate_mbps": 24}, ["rate", "24mbit"]),
    ],
)
def test_new_link_impairments_build_bounded_netem_options(spec, options) -> None:
    case = replace(
        SINGLE,
        fault={**spec, "node": "r15", "interface": "eth4", "seed": 5, "duration_seconds": 240},
    )
    fault = ContainerlabBackend(case).fault
    assert fault.netem_options() == [*options, "seed", "5"]


def test_new_impairments_reject_missing_or_out_of_range_values() -> None:
    base = {"node": "r15", "interface": "eth4", "duration_seconds": 240}
    with pytest.raises(ValueError, match="jitter_ms"):
        ContainerlabBackend(replace(SINGLE, fault={**base, "kind": "link_jitter", "delay_ms": 5}))
    with pytest.raises(ValueError, match="corrupt_percent"):
        ContainerlabBackend(
            replace(SINGLE, fault={**base, "kind": "link_corrupt", "corrupt_percent": 80})
        )
    with pytest.raises(ValueError, match="managed data-plane interface"):
        ContainerlabBackend(
            replace(
                SINGLE,
                fault={**base, "interface": "eth9", "kind": "link_corrupt", "corrupt_percent": 1},
            )
        )


def test_composite_builds_each_child_with_its_own_controller_pair() -> None:
    backend = ContainerlabBackend(MESH)
    fault = backend.fault
    assert isinstance(fault, CompositeFault)
    kinds = [child.kind for child in fault.children]
    assert kinds == ["link_loss", "link_loss", "link_jitter", "cross_traffic", "cross_traffic"]
    bursty = fault.children[3:]
    assert all(isinstance(child, ScheduledTraffic) for child in bursty)
    assert [child.load_client for child in bursty] == ["load-client2", "load-client4"]
    assert [child.load_server_ip for child in bursty] == ["10.4.1.2", "10.4.3.2"]
    assert backend.rate == 0
    assert "load-server4" in backend._service_servers()


@pytest.mark.parametrize(
    ("children", "message"),
    [
        ([], "1..8"),
        (
            [
                {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1},
                {"kind": "link_loss", "node": "r15", "interface": "eth4", "loss_percent": 1},
            ],
            "share an impaired interface",
        ),
        (
            [
                {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1},
                {"kind": "composite", "faults": []},
            ],
            "primitives",
        ),
        (
            [
                {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1},
                {
                    "kind": "link_loss",
                    "node": "r31",
                    "interface": "eth1",
                    "loss_percent": 1,
                    "duration_seconds": 60,
                },
            ],
            "own duration",
        ),
        (
            [
                {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1},
                {
                    "kind": "cross_traffic",
                    "client": "load-client2",
                    "server": "load-server2",
                    "server_ip": "10.4.1.2",
                    "rate_mbps": 10,
                    "pattern": {"kind": "gradual", "step_seconds": 5, "rates_mbps": [2, 5, 10]},
                },
            ],
            "sustained or bursty",
        ),
        (
            [
                {
                    "kind": "cross_traffic",
                    "client": "load-client2",
                    "server": "load-server2",
                    "server_ip": "10.4.1.2",
                    "rate_mbps": 10,
                },
                {
                    "kind": "cross_traffic",
                    "client": "load-client2",
                    "server": "load-server2",
                    "server_ip": "10.4.1.2",
                    "rate_mbps": 20,
                },
            ],
            "distinct controller pairs",
        ),
        (
            [
                {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1},
                {
                    "kind": "cross_traffic",
                    "client": "load-client2",
                    "server": "load-server4",
                    "server_ip": "10.4.1.2",
                    "rate_mbps": 10,
                },
            ],
            "profile-defined",
        ),
    ],
)
def test_composite_rejects_unsafe_combinations(children, message) -> None:
    with pytest.raises(ValueError, match=message):
        _composite(children)


def test_composite_starts_in_order_and_stops_every_child_even_after_an_error(monkeypatch) -> None:
    fault = ContainerlabBackend(MESH).fault
    calls = []
    for index, child in enumerate(fault.children):
        monkeypatch.setattr(child, "verify", lambda phase, i=index: calls.append(("verify", i)))
        monkeypatch.setattr(child, "start", lambda i=index: calls.append(("start", i)))

        def stop(i=index):
            calls.append(("stop", i))
            if i == 2:
                raise RuntimeError("tc failed")

        monkeypatch.setattr(child, "stop", stop)
    fault.start()
    assert [c for c in calls if c[0] == "start"] == [("start", i) for i in range(5)]
    assert fault.active and fault.started
    with pytest.raises(
        RuntimeError, match="composite fault cleanup failed: RuntimeError: tc failed"
    ):
        fault.stop()
    assert [c for c in calls if c[0] == "stop"] == [("stop", i) for i in reversed(range(5))]
    assert not fault.active and not fault.started


def _queue(dropped: int, queue: str) -> dict:
    return {"dropped": dropped, "overlimits": dropped, "queue": queue}


def test_composite_incident_needs_loss_on_every_lossy_child(monkeypatch) -> None:
    backend = ContainerlabBackend(MESH)
    fault = backend.fault
    before = {
        "children": [
            {"dropped": 0},
            {"dropped": 0},
            {},
            _queue(0, "r35:eth1"),
            _queue(0, "r19:eth1"),
        ]
    }
    congested = [_queue(5000, "r35:eth1"), _queue(3000, "r19:eth1")]
    fault.check_incident(before, {"children": [{"dropped": 4}, {"dropped": 2}, {}, *congested]})
    with pytest.raises(RuntimeError, match="r10:eth2"):
        fault.check_incident(before, {"children": [{"dropped": 4}, {"dropped": 0}, {}, *congested]})


def test_composite_cross_traffic_must_overflow_its_target_queue() -> None:
    fault = ContainerlabBackend(MESH).fault
    assert [child.queue_ref for child in fault.children[3:]] == [("r35", "eth1"), ("r19", "eth1")]
    assert all(child.track_queue for child in fault.children[3:])
    before = {
        "children": [
            {"dropped": 0},
            {"dropped": 0},
            {},
            _queue(0, "r35:eth1"),
            _queue(0, "r19:eth1"),
        ]
    }
    # A few drops are normal TCP behavior at a full queue, not cross-traffic congestion.
    after = {
        "children": [
            {"dropped": 4},
            {"dropped": 2},
            {},
            _queue(5000, "r35:eth1"),
            _queue(12, "r19:eth1"),
        ]
    }
    with pytest.raises(RuntimeError, match="did not congest its queue r19:eth1"):
        fault.check_incident(before, after)


def test_decoys_are_exempt_from_the_effect_check() -> None:
    decoy = load_case(ROOT / "cases" / "mesh_decoy")
    fault = ContainerlabBackend(decoy).fault
    assert fault.decoys == [False, True, True]
    before = {"children": [{}, _queue(0, "r14:eth2"), _queue(0, "r09:eth1")]}
    fault.check_incident(before, before)
    with pytest.raises(ValueError, match="decoy flag must be a boolean"):
        _composite(
            [
                {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1},
                {
                    "kind": "link_loss",
                    "node": "r31",
                    "interface": "eth1",
                    "loss_percent": 1,
                    "decoy": "yes",
                },
            ]
        )


def test_composite_cross_traffic_without_a_known_queue_must_be_a_decoy() -> None:
    backend = ContainerlabBackend(MESH)
    backend.network = replace(
        backend.network,
        extra_background=tuple(
            {key: value for key, value in pair.items() if key != "queue"}
            for pair in backend.network.extra_background
        ),
    )
    child = {
        "kind": "cross_traffic",
        "client": "load-client2",
        "server": "load-server2",
        "server_ip": "10.4.1.2",
        "rate_mbps": 58,
    }
    corrupt = {"kind": "link_corrupt", "node": "r15", "interface": "eth4", "corrupt_percent": 1}
    backend.case = replace(
        backend.case,
        fault={"kind": "composite", "duration_seconds": 300, "faults": [corrupt, child]},
    )
    with pytest.raises(ValueError, match="needs a profile queue"):
        CompositeFault(backend)
    backend.case = replace(
        backend.case,
        fault={
            "kind": "composite",
            "duration_seconds": 300,
            "faults": [corrupt, {**child, "decoy": True}],
        },
    )
    assert CompositeFault(backend).decoys == [False, True]


def test_cross_traffic_snapshot_reads_its_target_queue(monkeypatch) -> None:
    fault = ContainerlabBackend(MESH).fault
    bursty = fault.children[3]
    calls = []

    def docker(node, *args, **kwargs):
        calls.append((node, args[-1]))
        return "qdisc tbf 8001: root rate 60Mbit\n Sent 10 bytes 1 pkt (dropped 321, overlimits 654 requeues 0)\n"

    monkeypatch.setattr(fault.backend, "_docker", docker)
    snapshot = bursty.snapshot()
    assert calls == [("r35", "eth1")]
    assert (snapshot["dropped"], snapshot["overlimits"], snapshot["queue"]) == (
        321,
        654,
        "r35:eth1",
    )


def test_cross_traffic_checks_its_own_controller(monkeypatch) -> None:
    backend = ContainerlabBackend(MESH)
    seen = []
    monkeypatch.setattr(backend, "_load_running", lambda client=None: seen.append(client) or False)
    child = FaultController(
        backend,
        {
            "kind": "cross_traffic",
            "client": "load-client3",
            "server": "load-server3",
            "server_ip": "10.4.2.2",
            "rate_mbps": 10,
        },
    )
    child.verify("baseline")
    assert seen == ["load-client3"]


def test_large_profile_waits_for_expected_routes(monkeypatch) -> None:
    backend = ContainerlabBackend(SINGLE)
    monkeypatch.setattr(backend, "_bgp_summary", lambda node: None)
    attempts = []

    def route(node, destination, expected):
        attempts.append(node)
        if len(attempts) == 1:
            raise CommandError("not converged yet")
        return expected

    monkeypatch.setattr(backend, "_route", route)
    monkeypatch.setattr("graynet.environments.containerlab.time.sleep", lambda seconds: None)
    backend._wait_for_routing()
    assert len(attempts) == 1 + len(backend.network.routes)


def _generator():
    spec = importlib.util.spec_from_file_location(
        "generate_network", ROOT / "scripts" / "generate_network.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_graph_is_connected_bounded_and_deterministic() -> None:
    generator = _generator()
    edges = generator.build_graph(random.Random(23), 40, 0.5)
    assert edges == generator.build_graph(random.Random(23), 40, 0.5)
    adjacency = {i: [] for i in range(40)}
    for a, b in edges:
        adjacency[a].append(b)
        adjacency[b].append(a)
    assert max(len(neighbors) for neighbors in adjacency.values()) <= generator.MAX_DEGREE - 1
    dist = generator.distances(40, adjacency)
    assert all(value >= 0 for row in dist for value in row)


def test_best_path_breaks_ties_by_lowest_router_id() -> None:
    generator = _generator()
    adjacency = {0: [2, 1], 1: [0, 3], 2: [0, 3], 3: [1, 2]}
    dist = generator.distances(4, adjacency)
    assert generator.best_path(0, 3, adjacency, dist) == [0, 1, 3]
    assert generator.best_path(3, 0, adjacency, dist) == [3, 1, 0]


def test_generated_profile_matches_the_committed_large_mesh() -> None:
    backend = ContainerlabBackend(SINGLE)
    network = backend.network
    assert len(network.policy.routers) == 40 and len(network.nodes) == 50
    assert [pair["client"] for pair in network.background_pairs] == [
        "load-client",
        "load-client2",
        "load-client3",
        "load-client4",
    ]
    assert all(route["node"] in network.policy.routers for route in network.routes.values())
