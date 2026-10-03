"""Aggregate only admitted cases; valid agent failures remain in the denominator."""

from collections import defaultdict
from typing import Any, Iterable


def summarize(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    groups = defaultdict(list)
    excluded = {"invalid": 0, "error": 0, "no_agent": 0}
    for record in records:
        run = record["run"]
        if run["status"] != "valid":
            excluded[run["status"]] += 1
            continue
        if run["agent_status"] == "not_run":
            excluded["no_agent"] += 1
            continue
        reference = record.get("ground_truth")
        if not isinstance(reference, dict) or type(reference.get("anomaly")) is not bool:
            excluded["missing_reference"] = excluded.get("missing_reference", 0) + 1
            continue
        agent = record.get("agent", {})
        key = (agent.get("driver", "unknown"), agent.get("model"), agent.get("reasoning_effort"),
               agent.get("timeout_seconds"), agent.get("max_tool_calls"), agent.get("answer_schema_sha256"))
        groups[key].append(record)
    summaries = []
    for (driver, model, effort, timeout, tool_budget, schema_hash), episodes in groups.items():
        total = len(episodes)
        passed = 0
        completed = 0
        healthy = completed_healthy = false_alarms = 0
        detection = localization = mechanism = anomalous = 0
        tokens = {key: 0 for key in ("input_tokens", "cached_input_tokens", "output_tokens")}
        tokens_available = False
        missing_usage = {key: 0 for key in tokens}
        for episode in episodes:
            run, agent = episode["run"], episode.get("agent", {})
            score = run.get("score") or {}
            completed += run["agent_status"] == "completed"
            detection += score.get("detection_correct") is True
            anomaly = episode["ground_truth"]["anomaly"]
            if anomaly:
                anomalous += 1
                localization += score.get("localization_correct") is True
                mechanism += score.get("mechanism_correct") is True
            else:
                healthy += 1
                completed_healthy += run["agent_status"] == "completed"
                answer = run.get("agent_answer") or {}
                false_alarms += answer.get("detected") is True
            passed += bool(score) and score.get("detection_correct") is True and (
                not anomaly or score.get("localization_correct") is True and score.get("mechanism_correct") is True
            )
            for key in tokens:
                value = agent.get("usage", {}).get(key)
                if type(value) is int:
                    tokens_available = True
                    tokens[key] += value
                else:
                    missing_usage[key] += 1
        summaries.append({
            "driver": driver, "model": model, "reasoning_effort": effort,
            "timeout_seconds": timeout, "max_tool_calls": tool_budget, "answer_schema_sha256": schema_hash,
            "valid_episodes": total, "completed": completed, "agent_errors": total - completed,
            "correct_diagnoses": passed, "success_rate": passed / total,
            "detection_accuracy": detection / total,
            "localization_accuracy": localization / anomalous if anomalous else None,
            "mechanism_accuracy": mechanism / anomalous if anomalous else None,
            "healthy_episodes": healthy, "false_alarms": false_alarms,
            "completed_healthy_episodes": completed_healthy, "healthy_agent_errors": healthy - completed_healthy,
            "false_alarm_rate": false_alarms / completed_healthy if completed_healthy else None,
            "tool_calls": sum(episode.get("agent", {}).get("tool_calls", 0) for episode in episodes),
            "duration_seconds": sum(episode.get("agent", {}).get("duration_seconds", 0) for episode in episodes),
            "usage": {key: value if not missing_usage[key] else None for key, value in tokens.items()} if tokens_available else None,
            "observed_usage": tokens if tokens_available else None, "episodes_with_missing_usage": missing_usage,
            "estimated_cost_usd": None,
        })
    return {"excluded": excluded, "agents": summaries}
