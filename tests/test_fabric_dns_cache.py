from pathlib import Path

from graynet.environments.containerlab import create_backend
from graynet.environments.dns_resolver import upstream_exchanges
from graynet.scenarios.definitions import load_case
from graynet.tools.fabric import create_fabric_tools

ROOT = Path(__file__).resolve().parents[1]


def test_cache_variants_have_identical_public_tools():
    variants = ("control", "cached", "authority", "both")
    cases = [load_case(ROOT / "cases" / f"dns_cache_{name}") for name in variants]
    tools = [create_fabric_tools(create_backend(case)) for case in cases]
    for case, tool in zip(cases, tools, strict=True):
        assert (case.incident, case.environment) == (cases[0].incident, cases[0].environment)
        assert tool.definitions() == tools[0].definitions()
        assert tool.call("network_inventory", {}) == tools[0].call("network_inventory", {})


def test_upstream_exchanges_join_reply_and_deduplicate_router_observations():
    query = (
        "1794218519.003767 eth4  In  IP 10.83.23.2.39042 > 10.83.13.2.53: "
        "9466+ [1au] A? catalog.svc.graynet.test. (53)"
    )
    response = (
        "1794218519.010000 eth2  In  IP 10.83.13.2.53 > 10.83.23.2.39042: "
        "9466 NXDomain* 0/1/1 (123)"
    )
    assert upstream_exchanges({"ord-l1": [query, query, response, response, ""]}) == [
        {
            "time": 1794218519.003767,
            "resolver": "10.83.23.2",
            "authority": "10.83.13.2",
            "name": "catalog.svc.graynet.test.",
            "query_id": 9466,
            "rcode": "NXDOMAIN",
        }
    ]
