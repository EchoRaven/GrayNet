from graynet.reporting import summarize


def record(status="valid", agent_status="completed", correct=True, anomaly=True):
    return {"run": {"status": status, "agent_status": agent_status,
        "score": {"detection_correct": correct, "localization_correct": correct, "mechanism_correct": correct} if agent_status == "completed" else None,
        "agent_answer": {"detected": anomaly if correct else not anomaly}},
        "agent": {"driver": "codex", "model": "test", "tool_calls": 2}, "ground_truth": {"anomaly": anomaly}}


def test_valid_agent_errors_stay_in_denominator_broken_cases_do_not():
    result = summarize([record(), record(agent_status="error"), record(status="invalid"), record(status="error"), record(agent_status="not_run")])
    agent = result["agents"][0]
    assert agent["valid_episodes"] == 2
    assert agent["success_rate"] == 0.5
    assert agent["agent_errors"] == 1
    assert result["excluded"] == {"invalid": 1, "error": 1, "no_agent": 1}


def test_healthy_controls_count_false_alarms_and_not_localization():
    agent = summarize([record(anomaly=False), record(anomaly=False, correct=False)])["agents"][0]
    assert agent["false_alarm_rate"] == 0.5
    assert agent["localization_accuracy"] is None
    assert agent["estimated_cost_usd"] is None


def test_healthy_timeout_is_not_mistaken_for_an_observed_negative():
    agent = summarize([record(anomaly=False, correct=False), record(anomaly=False, agent_status="error")])["agents"][0]
    assert agent["valid_episodes"] == 2
    assert agent["healthy_agent_errors"] == 1
    assert agent["false_alarm_rate"] == 1
    assert agent["success_rate"] == 0


def test_partial_usage_is_not_reported_as_a_complete_total():
    known = record()
    known["agent"]["usage"] = {"input_tokens": 10, "cached_input_tokens": 5, "output_tokens": 2}
    agent = summarize([known, record(agent_status="error")])["agents"][0]
    assert agent["usage"]["input_tokens"] is None
    assert agent["observed_usage"]["input_tokens"] == 10
    assert agent["episodes_with_missing_usage"]["input_tokens"] == 1


def test_different_budgets_and_answer_contracts_are_not_pooled():
    first, second, third = record(), record(), record()
    first["agent"].update(timeout_seconds=180, answer_schema_sha256="contract-a")
    second["agent"].update(timeout_seconds=5, answer_schema_sha256="contract-a")
    third["agent"].update(timeout_seconds=180, answer_schema_sha256="contract-b")
    assert len(summarize([first, second, third])["agents"]) == 3


def test_historical_missing_reference_is_not_backfilled_or_scored():
    incomplete = record()
    incomplete["ground_truth"] = None
    result = summarize([record(), incomplete])
    assert result["excluded"]["missing_reference"] == 1
    assert result["agents"][0]["valid_episodes"] == 1
