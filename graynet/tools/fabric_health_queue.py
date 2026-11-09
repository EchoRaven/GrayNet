"""Expose queued check work and normal service observations."""

from graynet.environments.fabric_health import SERVICE_PORT
from graynet.environments.fabric_health_queue import (
    AUX_COUNT,
    AUX_PORT,
    CHECK_WORKERS,
    HealthQueueBackend,
)
from graynet.tools.fabric_health import PHASES, HealthFeedbackTools


class HealthQueueTools(HealthFeedbackTools):
    """Allow an operator to distinguish queue delay from a failed health endpoint."""

    def __init__(self, backend: HealthQueueBackend) -> None:
        super().__init__(backend)
        self.targets = tuple(
            task["target"] for task in backend._supervisor_configuration()["targets"]
        )

    def definitions(self) -> list[dict]:
        """Include timing and admission records for the shared checker."""
        definitions = super().definitions()
        for tool in definitions:
            if tool["name"] == "http_probe":
                tool["inputSchema"]["properties"]["port"] = {
                    "enum": [SERVICE_PORT, *range(AUX_PORT, AUX_PORT + AUX_COUNT)]
                }
                tool["inputSchema"]["required"].append("port")
            elif tool["name"] == "health_checks":
                tool["description"] = (
                    "Read completed HTTP checks and their scheduling, start, and completion times."
                )
        for name, description, properties in (
            (
                "checker_activity",
                "Read checker worker use, queue depth, and health freshness over one measurement window.",
                {
                    "phase": {"enum": list(PHASES)},
                    "window": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": self.backend.case.validation.min_samples,
                        "description": "Measurement windows start at 1.",
                    },
                },
            ),
            (
                "check_schedule",
                "Read completed and dropped check jobs for a target.",
                {"phase": {"enum": list(PHASES)}, "target": {"enum": list(self.targets)}},
            ),
        ):
            definitions.append(
                {
                    "name": name,
                    "description": description,
                    "annotations": {"readOnlyHint": True},
                    "inputSchema": {
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                }
            )
        return definitions

    def call(self, name: str, arguments: dict) -> dict:
        """Return measured check timing without access to queue or membership controls."""
        if name not in ("checker_activity", "check_schedule"):
            result = super().call(name, arguments)
            if name == "network_inventory":
                config = self.backend._supervisor_configuration()
                result.update(
                    {
                        "health_targets": {
                            node: self.backend.hosts[node].address for node in self.backend.managed
                        },
                        "static_replicas": [self.backend.fallback],
                        "check_jobs": config["targets"],
                        "checker_workers": config["workers"],
                        "checker_queue_limit": config["queue_limit"],
                        "check_interval_seconds": config["interval"],
                        "check_timeout_seconds": config["timeout"],
                        "health_freshness_seconds": config["freshness"],
                    }
                )
            return result
        required = {"phase", "window" if name == "checker_activity" else "target"}
        if (
            not isinstance(arguments, dict)
            or set(arguments) != required
            or arguments["phase"] not in PHASES
        ):
            raise ValueError("choose a recorded phase and checker query")
        data = self.backend.evidence["phases"][arguments["phase"]]
        if name == "check_schedule":
            if arguments["target"] not in self.targets:
                raise ValueError("choose a configured check target")
            completed = [row for row in data["checks"] if row["target"] == arguments["target"]]
            dropped = [row for row in data["admissions"] if row["target"] == arguments["target"]]
            return {
                **arguments,
                "completed": completed[:120],
                "dropped": dropped[:120],
                "total_completed": len(completed),
                "total_dropped": len(dropped),
                "truncated": max(len(completed), len(dropped)) > 120,
            }
        index = arguments["window"]
        if type(index) is not int or not 1 <= index <= self.backend.case.validation.min_samples:
            raise ValueError("choose a measurement window from 1")
        requests = data["windows"][index - 1]["requests"]
        start = min(row["started"] for row in requests)
        end = max(row["started"] + row["latency_ms"] / 1000 for row in requests)
        samples = [row for row in data["checker"] if start <= row["time"] <= end]
        return {
            **arguments,
            "workers": CHECK_WORKERS,
            "samples": samples[:120],
            "total_samples": len(samples),
            "truncated": len(samples) > 120,
        }
