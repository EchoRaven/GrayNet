"""Small host-side CLI for checking case definitions before they are run."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

from graynet.case import CaseFormatError, load_case


def main() -> int:
    parser = argparse.ArgumentParser(prog="graynet")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-case", help="validate a case manifest and its referenced files")
    check.add_argument("directory")
    summary = commands.add_parser("summarize", help="aggregate JSON runs without dropping valid agent failures")
    summary.add_argument("runs", type=Path, nargs="+")
    audit = commands.add_parser("audit-agent-isolation", help="test the agent sandbox and shortcut rejection without calling a model")
    audit.add_argument("--output", type=Path)
    for command, help_text in (
        ("validate-case", "validate the first live Containerlab scenario on Linux"),
        ("smoke-case", "run the live scenario with a scripted diagnostic smoke agent"),
        ("run-case", "evaluate Codex in an isolated container on a live network case"),
    ):
        live = commands.add_parser(command, help=help_text)
        live.add_argument("directory")
        live.add_argument("--output", type=Path, help="path for the complete JSON run and evidence")
        if command == "run-case":
            live.add_argument("--agent", choices=["codex"], default="codex")
            live.add_argument("--model", help="Codex model ID; omitted uses the CLI default")
            live.add_argument("--reasoning-effort", help="reasoning effort; omitted uses the model default")
            live.add_argument("--timeout", type=int, default=300, help="Codex deadline in seconds")
            live.add_argument("--max-tool-calls", type=int, default=64)
            live.add_argument("--auth-file", type=Path, default=Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json")
    args = parser.parse_args()
    if args.command == "audit-agent-isolation":
        from graynet.isolation import audit_agent_isolation
        report = audit_agent_isolation()
        content = json.dumps(report, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(content, encoding="utf-8")
        print(content)
        return 0 if report["passed"] else 1
    if args.command == "summarize":
        from graynet.reporting import summarize
        print(json.dumps(summarize(json.loads(path.read_text(encoding="utf-8")) for path in args.runs), indent=2))
        return 0

    try:
        case = load_case(args.directory)
    except (CaseFormatError, OSError) as exc:
        parser.exit(1, f"invalid case: {exc}\n")
    if args.command == "check-case":
        print(f"case definition valid: {case.case_id}")
        return 0

    from graynet.containerlab import ContainerlabCongestionBackend
    from graynet.runner import run_case, validate_case

    try:
        backend = ContainerlabCongestionBackend(case)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"cannot run case: {exc}\n")
    output = args.output or Path("results") / f"{case.case_id}-{args.command}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}.json"
    if output.exists():
        parser.exit(1, f"refusing to overwrite an existing run artifact: {output}\n")
    trace = []
    agent_metadata = {}
    if args.command == "smoke-case":
        from graynet.diagnostics import PrimaryCongestionDiagnostics, SmokeDiagnosisAgent

        diagnostics = PrimaryCongestionDiagnostics()
        result = run_case(case, backend, SmokeDiagnosisAgent(diagnostics))
        trace = diagnostics.trace
        agent_metadata = {"driver": "smoke", "tool_calls": len(trace)}
    elif args.command == "run-case":
        from graynet.codex_driver import CodexDriver
        from graynet.tools import NetworkTools

        if not case.environment:
            parser.exit(1, "a Codex case needs a public operational environment description\n")
        tools = NetworkTools(case.environment, lab_name=backend.LAB_NAME, workload_lock=backend.workload_lock)
        try:
            driver = CodexDriver(tools, auth_file=args.auth_file, artifacts=output.with_suffix("").with_name(output.stem + "-agent"),
                model=args.model, effort=args.reasoning_effort, timeout_seconds=args.timeout, max_tool_calls=args.max_tool_calls)
            driver.preflight()
        except (ValueError, RuntimeError, OSError) as exc:
            parser.exit(1, f"Codex preflight failed: {exc}\n")
        backend.reserve_agent_window(args.timeout)
        result = run_case(case, backend, driver)
        trace = driver.trace
        agent_metadata = driver.metadata
    else:
        result = validate_case(case, backend)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"run": asdict(result), "ground_truth": asdict(case.ground_truth), "agent": agent_metadata,
        "evidence": backend.evidence, "diagnostic_trace": trace}, indent=2) + "\n", encoding="utf-8")
    print(f"case {result.status}: {case.case_id}")
    if result.validation is not None:
        medians = (
            result.validation.baseline_median,
            result.validation.incident_median,
            result.validation.recovery_median,
        )
        if all(value is not None for value in medians):
            print(f"baseline={medians[0]:.2f} incident={medians[1]:.2f} recovery={medians[2]:.2f} Mbps")
        if result.validation.reasons:
            print("validation reasons: " + ", ".join(result.validation.reasons))
    if result.error:
        print(f"backend error: {result.error}")
    if args.command in ("smoke-case", "run-case"):
        print(f"{agent_metadata.get('driver')} agent: {result.agent_status}, score={result.score}")
        if result.agent_error:
            print(f"agent error: {result.agent_error}")
    for error in result.cleanup_errors:
        print(f"cleanup error: {error}")
    print(f"evidence: {output.resolve()}")
    smoke_passed = result.score is not None and all(
        (result.score.detection_correct, result.score.localization_correct, result.score.mechanism_correct)
    )
    # A completed but incorrect Codex diagnosis is a valid experiment, not a CLI infrastructure error.
    return 0 if result.status == "valid" and (
        args.command == "validate-case" or args.command == "smoke-case" and smoke_passed
        or args.command == "run-case" and result.agent_status == "completed"
    ) else 1
