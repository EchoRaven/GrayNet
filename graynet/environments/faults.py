"""Private, bounded fault primitives. Never expose these controls to agents."""

import math
import re
import threading
import time
from typing import TYPE_CHECKING, Any

from graynet.environments.extra_faults import EXTRA_FAULTS
from graynet.runtime.commands import run_process

if TYPE_CHECKING:
    from graynet.environments.containerlab import ContainerlabBackend


def loss_parameters(raw: str) -> tuple[float, int | None]:
    """Read effective loss and seed from a private netem queue snapshot."""
    loss = re.search(r"\bloss\s+(?:random\s+)?([\d.]+)%", raw)
    seed = re.search(r"\bseed (\d+)\b", raw)
    return float(loss[1]) if loss else 0.0, int(seed[1]) if seed else None


def positive(value: Any, name: str, maximum: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 < value <= maximum
    ):
        raise ValueError(f"{name} must be positive and at most {maximum}")
    return float(value)


# Additional netem link impairments. Each value is (field, maximum); the
# private injector applies them to one managed interface's egress.
NETEM_IMPAIRMENTS: dict[str, tuple[tuple[str, float], ...]] = {
    "link_jitter": (("delay_ms", 500), ("jitter_ms", 500)),
    "link_reorder": (("delay_ms", 500), ("reorder_percent", 50)),
    "link_corrupt": (("corrupt_percent", 20),),
    "link_duplicate": (("duplicate_percent", 50),),
    "link_rate_limit": (("rate_mbps", 10000),),
    # Gilbert-Elliott loss: enter a loss burst with enter_percent, leave it with leave_percent.
    "link_loss_burst": (("enter_percent", 50), ("leave_percent", 100)),
    # A short queue behind a small delay: bursts overflow it and drop.
    "link_shallow_buffer": (("delay_ms", 100), ("limit_packets", 1000)),
}
# Token-bucket policing: drops above the rate with almost no queue.
POLICER_FIELDS = (("rate_mbps", 10000), ("burst_kbytes", 1000))
LINK_FAULTS = ("link_loss", "link_delay", *NETEM_IMPAIRMENTS, "link_policer")
# Unresponsive UDP above a shaper's rate overflows it by thousands of packets per
# measurement; a healthy TCP flow alone produces at most occasional drops.
MIN_CONGESTION_DROPS = 100


class FaultController:
    changes_routing = False

    def __init__(self, backend: "ContainerlabBackend", spec: dict[str, Any] | None = None) -> None:
        self.backend = backend
        self.spec = backend.case.fault if spec is None else spec
        self.kind = self.spec["kind"]
        self.active = False
        self.started = False
        self.rate = 0.0
        default_pair = backend.network.background or {}
        self.load_client = default_pair.get("client")
        self.load_server_ip = default_pair.get("server_ip")
        self.queue_ref: tuple[str, str] | None = None
        self.track_queue = False  # Composite children record their target queue counters.
        allowed = {
            "none": {"kind"},
            "cross_traffic": {
                "kind",
                "client",
                "server",
                "server_ip",
                "rate_mbps",
                "duration_seconds",
                "pattern",
            },
            "link_loss": {"kind", "node", "interface", "loss_percent", "seed", "duration_seconds"},
            "link_delay": {"kind", "node", "interface", "delay_ms", "duration_seconds"},
            "endpoint_overload": {"kind", "node", "workers", "duration_seconds"},
            **{
                kind: {
                    "kind",
                    "node",
                    "interface",
                    "seed",
                    "duration_seconds",
                    *(field for field, _ in fields),
                }
                for kind, fields in (*NETEM_IMPAIRMENTS.items(), ("link_policer", POLICER_FIELDS))
            },
        }
        if self.kind not in allowed or set(self.spec) - allowed[self.kind]:
            raise ValueError("unsupported fault primitive or unexpected injector fields")
        if self.kind == "none":
            if set(self.spec) != {"kind"}:
                raise ValueError("healthy controls cannot contain injector parameters")
        elif self.kind == "cross_traffic":
            endpoints = (
                self.spec.get("client"),
                self.spec.get("server"),
                self.spec.get("server_ip"),
            )
            pairs = {
                (pair["client"], pair["server"], pair["server_ip"]): pair
                for pair in backend.network.background_pairs
            }
            if endpoints not in pairs:
                raise ValueError(
                    "this backend only supports profile-defined cross traffic endpoints"
                )
            self.load_client, _, self.load_server_ip = endpoints
            pair = pairs[endpoints]
            # The shaped queue this traffic is meant to congest, when the profile names it.
            if "queue" in pair:
                self.queue_ref = (pair["queue"]["node"], pair["queue"]["interface"])
            elif pair is backend.network.background:
                self.queue_ref = (backend.queue_node, backend.queue_interface)
            self.rate = positive(self.spec.get("rate_mbps"), "rate_mbps", 10000)
        elif self.kind == "endpoint_overload":
            self.node = self.spec.get("node")
            self.workers = self.spec.get("workers")
            if (
                self.node != backend.server
                or type(self.workers) is not int
                or not 1 <= self.workers <= 64
            ):
                raise ValueError("endpoint overload needs the service endpoint and 1..64 workers")
            if backend.case.workload.get("cpu_limit_cores") is None:
                raise ValueError("endpoint contention needs a fixed CPU limit in all phases")
        elif self.kind in LINK_FAULTS:
            self.node, self.interface = self.spec.get("node"), self.spec.get("interface")
            if (
                self.node not in backend.network.policy.interfaces
                or self.interface not in backend.network.policy.interfaces[self.node]
            ):
                raise ValueError("link impairment needs an existing managed data-plane interface")
            if (self.node, self.interface) == (backend.queue_node, backend.queue_interface):
                raise ValueError("do not replace the operational shaper with a fault injector")
            if self.kind in NETEM_IMPAIRMENTS or self.kind == "link_policer":
                if backend.case.partial_path is not None:
                    raise ValueError("partial path cases only support steady link loss")
                fields = NETEM_IMPAIRMENTS.get(self.kind, POLICER_FIELDS)
                self.values = {
                    field: positive(self.spec.get(field), field, maximum)
                    for field, maximum in fields
                }
                self.value = next(iter(self.values.values()))
            else:
                self.value = positive(
                    self.spec.get("loss_percent" if self.kind == "link_loss" else "delay_ms"),
                    self.kind,
                    50 if self.kind == "link_loss" else 500,
                )
            self.seed = self.spec.get("seed", 11)
            if type(self.seed) is not int or not 0 <= self.seed < 2**32:
                raise ValueError("fault seed must be an unsigned 32-bit integer")
        else:
            raise ValueError(f"unsupported fault primitive: {self.kind}")

    def _load_running(self) -> bool:
        return self.backend._load_running(self.load_client)

    def netem_options(self) -> list[str]:
        if self.kind == "link_loss":
            return ["loss", "random", f"{self.value:g}%", "seed", str(self.seed)]
        if self.kind == "link_delay":
            return ["delay", f"{self.value:g}ms"]
        values = self.values
        options = {
            "link_jitter": [
                "delay",
                f"{values.get('delay_ms', 0):g}ms",
                f"{values.get('jitter_ms', 0):g}ms",
            ],
            "link_reorder": [
                "delay",
                f"{values.get('delay_ms', 0):g}ms",
                "reorder",
                f"{values.get('reorder_percent', 0):g}%",
            ],
            "link_corrupt": ["corrupt", f"{values.get('corrupt_percent', 0):g}%"],
            "link_duplicate": ["duplicate", f"{values.get('duplicate_percent', 0):g}%"],
            "link_rate_limit": ["rate", f"{values.get('rate_mbps', 0):g}mbit"],
            "link_loss_burst": [
                "loss",
                "gemodel",
                f"{values.get('enter_percent', 0):g}%",
                f"{values.get('leave_percent', 0):g}%",
            ],
            # A later limit overrides the default netem limit.
            "link_shallow_buffer": [
                "delay",
                f"{values.get('delay_ms', 0):g}ms",
                "limit",
                str(int(values.get("limit_packets", 1))),
            ],
        }[self.kind]
        return [*options, "seed", str(self.seed)]

    @property
    def qdisc(self) -> str:
        return "tbf" if self.kind == "link_policer" else "netem"

    def verify(self, phase: str) -> None:
        expected = phase == "incident" and self.kind != "none"
        if self.kind == "cross_traffic" or self.kind == "none":
            if self._load_running() != expected:
                raise RuntimeError(f"unexpected cross traffic state during {phase}")
        elif self.kind in LINK_FAULTS:
            partial = self.backend.case.partial_path is not None
            raw = self.backend._docker(
                self.node,
                "tc",
                *(("-d",) if partial else ()),
                "-s",
                "qdisc",
                "show",
                "dev",
                self.interface,
            )
            if partial:
                loss, seed = loss_parameters(raw)
                matched = "qdisc netem" in raw and (
                    math.isclose(loss, self.value, abs_tol=0.0001) and seed == self.seed
                    if expected
                    else loss == 0
                )
            else:
                matched = (f"qdisc {self.qdisc}" in raw) == expected
            if not matched:
                raise RuntimeError(f"link impairment state changed during {phase}")
        elif self.kind == "endpoint_overload":
            result = run_process(
                ["docker", "exec", self.backend._container(self.node), "pgrep", "-x", "sha256sum"],
                check=False,
            )
            if result.returncode not in (0, 1) or (result.returncode == 0) != expected:
                raise RuntimeError(f"endpoint contention state changed during {phase}")

    def start(self) -> None:
        self.verify("baseline")
        if self.kind == "none":
            return
        self.started = True  # Cleanup is necessary even if the command partially fails.
        if self.kind == "cross_traffic":
            self.backend._docker(
                self.load_client,
                "iperf3",
                "-c",
                self.load_server_ip,
                "-u",
                "-b",
                f"{self.rate:g}M",
                "-l",
                "1200",
                "-t",
                str(self.backend.fault_duration),
                detached=True,
            )
        elif self.kind == "endpoint_overload":
            # All work stays inside the owned, CPU-limited endpoint container.
            # The shell is an evaluator control, never an agent tool.
            script = f"i=0; while [ $i -lt {self.workers} ]; do sha256sum /dev/zero >/dev/null & i=$((i+1)); done; wait"
            self.backend._docker(self.node, "sh", "-c", script, detached=True)
        else:
            existing = self.backend._docker(self.node, "tc", "qdisc", "show", "dev", self.interface)
            uses_neutral_queue = self.backend.case.partial_path is not None
            if not uses_neutral_queue and existing.strip() and "qdisc noqueue" not in existing:
                self.started = False
                raise RuntimeError("refusing to replace an existing operational queue")
            if self.kind == "link_policer":
                burst = f"{self.values['burst_kbytes']:g}kb"
                self.backend._docker(
                    self.node,
                    "tc",
                    "qdisc",
                    "add",
                    "dev",
                    self.interface,
                    "root",
                    "tbf",
                    "rate",
                    f"{self.values['rate_mbps']:g}mbit",
                    "burst",
                    burst,
                    "limit",
                    burst,
                )
                self.active = True
                time.sleep(1)
                self.verify("incident")
                return
            option = self.netem_options()
            self.backend._docker(
                self.node,
                "tc",
                "qdisc",
                "change" if uses_neutral_queue else "add",
                "dev",
                self.interface,
                "root",
                "netem",
                "limit",
                "10000",
                *option,
            )
        self.active = True
        time.sleep(1)
        self.verify("incident")

    def snapshot(self) -> dict[str, Any]:
        result: dict[str, Any] = {"kind": self.kind, "active": self.active}
        if self.kind in LINK_FAULTS:
            raw = self.backend._docker(
                self.node, "tc", "-s", "qdisc", "show", "dev", self.interface
            )
            dropped = re.search(r"dropped (\d+)", raw)
            result.update(raw=raw.strip(), dropped=int(dropped.group(1)) if dropped else 0)
        elif self.kind == "cross_traffic" and self.track_queue and self.queue_ref:
            node, interface = self.queue_ref
            raw = self.backend._docker(node, "tc", "-s", "qdisc", "show", "dev", interface)
            counters = {key: re.search(rf"{key} (\d+)", raw) for key in ("dropped", "overlimits")}
            result.update(
                queue=f"{node}:{interface}",
                raw=raw.strip(),
                **{key: int(match.group(1)) if match else 0 for key, match in counters.items()},
            )
        return result

    def stop(self) -> None:
        if not self.started:
            return
        if self.kind == "cross_traffic":
            result = run_process(
                [
                    "docker",
                    "exec",
                    self.backend._container(self.load_client),
                    "pkill",
                    "-x",
                    "iperf3",
                ],
                check=False,
            )
            if result.returncode not in (0, 1):
                raise RuntimeError("could not stop competing traffic")
        elif self.kind == "endpoint_overload":
            result = run_process(
                ["docker", "exec", self.backend._container(self.node), "pkill", "-x", "sha256sum"],
                check=False,
            )
            if result.returncode not in (0, 1):
                raise RuntimeError("could not stop endpoint competing work")
        elif self.backend.case.partial_path is not None:
            self.backend._docker(
                self.node,
                "tc",
                "qdisc",
                "change",
                "dev",
                self.interface,
                "root",
                "netem",
                "limit",
                "10000",
                "loss",
                "random",
                "0%",
                "seed",
                "0",
            )
        else:
            self.backend._docker(self.node, "tc", "qdisc", "del", "dev", self.interface, "root")
        self.active = self.started = False
        time.sleep(1)
        self.verify("recovery")


class ScheduledTraffic(FaultController):
    """Clock-driven cross traffic with recorded actual transition times."""

    def __init__(self, backend: "ContainerlabBackend", spec: dict[str, Any] | None = None) -> None:
        super().__init__(backend, spec)
        pattern = self.spec["pattern"]
        self.pattern = pattern.get("kind")
        if self.pattern == "bursty" and set(pattern) == {"kind", "on_seconds", "off_seconds"}:
            self.stages = [
                (self.rate, positive(pattern["on_seconds"], "on_seconds", 300)),
                (0.0, positive(pattern["off_seconds"], "off_seconds", 300)),
            ]
        elif self.pattern == "gradual" and set(pattern) == {"kind", "step_seconds", "rates_mbps"}:
            step = positive(pattern["step_seconds"], "step_seconds", 300)
            rates = pattern["rates_mbps"]
            if not isinstance(rates, list) or not 3 <= len(rates) <= 10:
                raise ValueError("a gradual schedule needs 3..10 rate levels")
            rates = [positive(rate, "rates_mbps", self.rate) for rate in rates]
            if rates[-1] != self.rate or any(
                second <= first for first, second in zip(rates, rates[1:], strict=False)
            ):
                raise ValueError("gradual rates must strictly increase to rate_mbps")
            self.stages = [(rate, step) for rate in rates]
        else:
            raise ValueError("invalid cross traffic schedule")
        self.events: list[dict[str, Any]] = []
        self.epochs: list[list[dict[str, Any]]] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: str | None = None
        self.level = 0.0

    def _change(self, rate: float, cycle: int) -> None:
        with self._lock:
            if self.events and "finished_monotonic" not in self.events[-1]:
                self.events[-1]["finished_monotonic"] = time.monotonic()
            result = run_process(
                [
                    "docker",
                    "exec",
                    self.backend._container(self.load_client),
                    "pkill",
                    "-x",
                    "iperf3",
                ],
                check=False,
            )
            if result.returncode not in (0, 1):
                raise RuntimeError("could not switch scheduled cross traffic")
            if rate:
                self.backend._docker(
                    self.load_client,
                    "iperf3",
                    "-c",
                    self.load_server_ip,
                    "-u",
                    "-b",
                    f"{rate:g}M",
                    "-l",
                    "1200",
                    "-t",
                    str(self.backend.fault_duration),
                    detached=True,
                )
            self.level = rate
            self.events.append(
                {"started_monotonic": time.monotonic(), "rate_mbps": rate, "cycle": cycle}
            )

    def start(self) -> None:
        if self._load_running():
            raise RuntimeError("cross traffic was already active before the scheduled episode")
        self._stop.clear()
        self._error = None
        self.events = []
        self.epochs.append(self.events)
        self.started = self.active = True
        self._change(self.stages[0][0], 0)
        started = time.monotonic()

        def run():
            index = cycle = 0
            try:
                while not self._stop.wait(self.stages[index][1]):
                    if time.monotonic() - started >= self.backend.fault_duration:
                        raise RuntimeError("scheduled fault exceeded its reserved duration")
                    if index + 1 < len(self.stages):
                        index += 1
                    elif self.pattern == "bursty":
                        index = 0
                        cycle += 1
                    else:
                        continue  # Hold the final ramp level, without restarting traffic.
                    self._change(self.stages[index][0], cycle)
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        time.sleep(1)
        self.verify("incident")

    def verify(self, phase: str) -> None:
        with self._lock:
            if self._error:
                raise RuntimeError("fault scheduler failed: " + self._error)
            if self._load_running() != (phase == "incident" and self.level > 0):
                raise RuntimeError("scheduled traffic stopped or changed unexpectedly")

    def timeline(self) -> list[dict[str, Any]]:
        with self._lock:
            now = time.monotonic()
            return [
                {**event, "finished_monotonic": event.get("finished_monotonic", now)}
                for event in self.events
            ]

    def mean_rate(self, start: float, end: float) -> float:
        return sum(
            max(0, min(end, event["finished_monotonic"]) - max(start, event["started_monotonic"]))
            * event["rate_mbps"]
            for event in self.timeline()
        ) / (end - start)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=35)
            if self._thread.is_alive():
                raise RuntimeError("fault scheduler did not stop")
        with self._lock:
            if self.events and "finished_monotonic" not in self.events[-1]:
                self.events[-1]["finished_monotonic"] = time.monotonic()
            # Stop preserves errors in the record but still cleans up.
            error, self._error = self._error, None
            self.level = 0
            try:
                super().stop()
            finally:
                self.backend.evidence["fault_epochs"] = self.epochs
                self.backend.evidence["scheduler_error"] = error


class CompositeFault:
    """Several independent primitives active at the same time.

    Children share the case's reserved fault duration. Each child keeps its own
    verification, so one silently stopped cause invalidates the episode.
    """

    kind = "composite"

    def __init__(self, backend: "ContainerlabBackend") -> None:
        self.backend = backend
        self.spec = backend.case.fault
        self.rate = 0.0
        self.active = self.started = False
        if set(self.spec) - {"kind", "faults", "duration_seconds"}:
            raise ValueError("a composite fault only contains kind, faults, and duration_seconds")
        children = self.spec.get("faults")
        # One child is allowed so single-fault exam questions get the same checks.
        if not isinstance(children, list) or not 1 <= len(children) <= 8:
            raise ValueError("a composite fault needs 1..8 child faults")
        self.children: list[FaultController] = []
        # Decoys are active but harmless by design; their effect is not required.
        self.decoys: list[bool] = []
        links, controllers, endpoints = set(), set(), 0
        for child in children:
            if (
                not isinstance(child, dict)
                or child.get("kind") in (None, "none", "composite")
                or "duration_seconds" in child
            ):
                raise ValueError("composite children are primitives without their own duration")
            decoy = child.get("decoy", False)
            if type(decoy) is not bool:
                raise ValueError("a composite child's decoy flag must be a boolean")
            child = {key: value for key, value in child.items() if key != "decoy"}
            pattern = child.get("pattern")
            if pattern is not None and (
                not isinstance(pattern, dict) or pattern.get("kind") != "bursty"
            ):
                raise ValueError("composite cross traffic may be sustained or bursty only")
            controller = make_controller(backend, child)
            if controller.kind in LINK_FAULTS or controller.kind in EXTRA_FAULTS:
                if not hasattr(controller, "interface"):
                    self.children.append(controller)
                    self.decoys.append(decoy)
                    continue
                target = (controller.node, controller.interface)
                if target in links:
                    raise ValueError("composite children cannot share an impaired interface")
                links.add(target)
            elif controller.kind == "cross_traffic":
                if controller.load_client in controllers:
                    raise ValueError("composite cross traffic needs distinct controller pairs")
                controllers.add(controller.load_client)
                if not decoy and controller.queue_ref is None:
                    raise ValueError(
                        "composite cross traffic needs a profile queue to verify congestion"
                    )
                controller.track_queue = controller.queue_ref is not None
            elif controller.kind == "endpoint_overload":
                endpoints += 1
                if endpoints > 1:
                    raise ValueError("a composite fault supports one endpoint overload")
            self.children.append(controller)
            self.decoys.append(decoy)

    @property
    def changes_routing(self) -> bool:
        return any(child.changes_routing for child in self.children)

    def verify(self, phase: str) -> None:
        for child in self.children:
            child.verify(phase)

    def start(self) -> None:
        self.verify("baseline")
        self.started = True  # Teardown stops every started child.
        for child in self.children:
            child.start()
        self.active = True

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "active": self.active,
            "children": [child.snapshot() for child in self.children],
        }

    def check_incident(self, before: dict[str, Any], after: dict[str, Any]) -> None:
        """Every non-decoy child must show its effect during the measurement.

        Lossy links must drop packets, and cross traffic must push its target
        shaper over its rate. Otherwise a listed cause was not actually present
        and the reference diagnosis would be unfair.
        """
        for child, decoy, first, last in zip(
            self.children, self.decoys, before["children"], after["children"], strict=True
        ):
            if decoy:
                continue
            if child.kind == "link_loss" and last["dropped"] <= first["dropped"]:
                raise RuntimeError(
                    f"no loss was observed on impaired interface {child.node}:{child.interface}"
                )
            if (
                child.kind == "cross_traffic"
                and last["dropped"] - first["dropped"] < MIN_CONGESTION_DROPS
            ):
                raise RuntimeError(f"cross traffic did not congest its queue {last['queue']}")

    def stop(self) -> None:
        if not self.started:
            return
        errors = []
        for child in reversed(self.children):
            try:
                child.stop()
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
        self.active = self.started = False
        if errors:
            raise RuntimeError("composite fault cleanup failed: " + "; ".join(errors))


def make_controller(backend: "ContainerlabBackend", spec: dict[str, Any]) -> Any:
    if spec.get("kind") in EXTRA_FAULTS:
        return EXTRA_FAULTS[spec["kind"]](backend, spec)
    if spec.get("pattern"):
        return ScheduledTraffic(backend, spec)
    return FaultController(backend, spec)


def build_fault(backend: "ContainerlabBackend") -> Any:
    if backend.case.fault.get("kind") == "composite":
        return CompositeFault(backend)
    return make_controller(backend, backend.case.fault)
