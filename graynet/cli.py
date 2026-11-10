"""Host-side case execution and inspection of evaluator-owned run artifacts."""

import argparse
import json
from dataclasses import asdict, replace
from pathlib import Path

from graynet.agents.registry import DriverConfig, DriverContext, available_drivers, create_driver
from graynet.artifacts.migrations import convert_run_trajectories, import_legacy_run
from graynet.artifacts.records import (
    RunArtifacts,
    load_results,
    write_json,
)
from graynet.runtime.auth import resolve_auth_file
from graynet.scenarios.definitions import CaseFormatError, load_case


def _add_auth_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--auth-file",
        type=Path,
        help="evaluation login file; defaults to GRAYNET_AUTH_FILE, never the default account",
    )


def _local_fabric_judge(args):
    from graynet.evaluation.codex_model import (
        DEFAULT_FABRIC_JUDGE_EFFORT,
        DEFAULT_FABRIC_JUDGE_MODEL,
        LocalCodexJudgmentModel,
    )

    model = LocalCodexJudgmentModel(
        model=args.judge_model or DEFAULT_FABRIC_JUDGE_MODEL,
        effort=args.judge_reasoning_effort or DEFAULT_FABRIC_JUDGE_EFFORT,
        timeout_seconds=args.judge_timeout,
        auth_file=args.auth_file,
    )
    model.preflight()
    return model


def _print_fabric_judgment(case_id: str, evaluation: dict) -> None:
    if judgment := evaluation["judgment"]:
        verdict = "PASS" if judgment["passed"] else "FAIL"
        print(f"{case_id}: {judgment['score']:g}/100 {verdict}")
    elif evaluation["status"] == "error":
        print(f"{case_id}: judge error: {evaluation['error']}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="graynet")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "check-case", help="validate a case manifest and its referenced files"
    )
    check.add_argument("directory")
    case_audit = commands.add_parser(
        "audit-case",
        help="check scenario visibility and answer-contract integrity without deploying",
    )
    case_audit.add_argument("directory")
    plan = commands.add_parser(
        "plan-experiment",
        help="validate and print a reproducible case/agent/repetition plan without executing",
    )
    plan.add_argument("config", type=Path)
    probe_plan = commands.add_parser(
        "plan-probe-experiment", help="check the matched fixed-probe and choice-probe plan"
    )
    probe_plan.add_argument("config", type=Path)
    probe_run = commands.add_parser(
        "run-probe-experiment", help="run the paired flow-probe baseline without a model"
    )
    probe_run.add_argument("config", type=Path)
    probe_run.add_argument("--output", type=Path, required=True)
    probe_run.add_argument("--case-id", action="append", help="include this case; can repeat")
    probe_run.add_argument(
        "--repetition", type=int, help="run one repetition of each selected case"
    )
    batch = commands.add_parser(
        "run-experiment", help="run a frozen serial case/agent/repetition matrix"
    )
    batch.add_argument("config", type=Path)
    batch.add_argument("--output", type=Path, required=True)
    resume = commands.add_parser(
        "resume-experiment", help="continue pending trials without replacing existing attempts"
    )
    resume.add_argument("directory", type=Path)
    for batch_command in (batch, resume):
        _add_auth_argument(batch_command)
    summary = commands.add_parser(
        "summarize",
        help="aggregate result files or run directories without dropping valid agent failures",
    )
    summary.add_argument("runs", type=Path, nargs="+")
    rejudge = commands.add_parser(
        "judge-fabric", help="grade saved fabric diagnoses without changing the original runs"
    )
    rejudge.add_argument("runs", type=Path, nargs="+")
    rejudge.add_argument("--output", type=Path, required=True)
    rejudge.add_argument("--judge-model")
    rejudge.add_argument("--judge-reasoning-effort")
    rejudge.add_argument("--judge-timeout", type=int, default=120)
    _add_auth_argument(rejudge)
    imports = commands.add_parser(
        "import-results",
        help="copy legacy JSON runs into structured directories, leaving originals unchanged",
    )
    imports.add_argument("runs", type=Path, nargs="+")
    imports.add_argument("--root", type=Path, default=Path("diagnostics/imported"))
    convert = commands.add_parser(
        "convert-trajectories",
        help="regenerate ATIF for recorded runs, preserving old derived views",
    )
    convert.add_argument("runs", type=Path, nargs="+")
    convert.add_argument(
        "--refresh",
        action="store_true",
        help="regenerate existing ATIF too, preserving the previous version",
    )
    trajectory_check = commands.add_parser(
        "check-trajectory", help="validate ATIF with the vendored Harbor validator"
    )
    trajectory_check.add_argument("file", type=Path)
    audit = commands.add_parser(
        "audit-agent-isolation",
        help="test the agent sandbox and shortcut rejection without calling a model",
    )
    audit.add_argument("--output", type=Path)
    for command, help_text in (
        ("validate-case", "validate a live Containerlab scenario on Linux"),
        ("walk-fabric-case", "run a model-free fabric investigation"),
        ("run-case", "evaluate an agent on a live network case"),
    ):
        live = commands.add_parser(command, help=help_text)
        live.add_argument("directory")
        live.add_argument(
            "--fault-seed",
            type=int,
            help="override the packet-loss generator seed; only for link_loss cases",
        )
        live.add_argument(
            "--output",
            "--run-dir",
            dest="output",
            type=Path,
            required=command == "walk-fabric-case",
            help="new directory for this run (not a JSON filename)",
        )
        if command == "run-case":
            live.add_argument("--agent", choices=available_drivers(), default="codex")
            live.add_argument("--model", help="model ID; omitted uses the driver default")
            live.add_argument(
                "--reasoning-effort", help="reasoning effort; omitted uses the model default"
            )
            live.add_argument("--timeout", type=int, default=300, help="agent deadline in seconds")
            live.add_argument("--max-tool-calls", type=int, default=64)
            live.add_argument(
                "--lab-ssh", help="optional remote fabric host; omitted runs everything here"
            )
            live.add_argument("--lab-checkout", type=Path, help="absolute checkout path on the lab")
            live.add_argument("--lab-hostname", help="expected hostname reported by the lab")
            live.add_argument(
                "--lab-python",
                default=".venv/bin/python",
                help="Python executable on the lab (default: .venv/bin/python)",
            )
            live.add_argument(
                "--lab-output-root",
                type=Path,
                help="absolute remote results root; defaults to graynet-runs/live-fabric beside the checkout",
            )
            live.add_argument(
                "--evaluation",
                choices=["semantic", "classification"],
                help="semantic diagnosis judgment (default), or label-only classification metrics",
            )
            live.add_argument(
                "--judge-model",
                help="explicit evaluator model ID, required for semantic evaluation",
            )
            live.add_argument("--judge-reasoning-effort")
            live.add_argument("--judge-timeout", type=int, default=120)
            _add_auth_argument(live)
    args = parser.parse_args()
    if args.command in ("plan-probe-experiment", "run-probe-experiment"):
        from graynet.execution.probe_experiment import plan_probe_experiment, run_probe_experiment

        try:
            probe_report = plan_probe_experiment(args.config)
            if args.command == "run-probe-experiment":
                probe_report = run_probe_experiment(
                    probe_report,
                    args.output,
                    case_ids=set(args.case_id) if args.case_id else None,
                    repetition=args.repetition,
                    progress=lambda text: print(text, flush=True),
                )
        except (ValueError, OSError, RuntimeError, KeyboardInterrupt) as exc:
            parser.exit(
                130 if isinstance(exc, KeyboardInterrupt) else 1,
                f"probe experiment failed: {exc}\n",
            )
        print(json.dumps(probe_report, indent=2))
        return (
            0
            if args.command == "plan-probe-experiment"
            or probe_report["complete_pairs"] == len(probe_report["pairs"])
            else 1
        )
    if args.command in ("plan-experiment", "run-experiment", "resume-experiment"):
        from graynet.execution.experiments import (
            load_experiment,
            plan_experiment,
            resume_experiment,
            run_experiment,
        )

        try:
            if args.command != "plan-experiment":
                args.auth_file = resolve_auth_file(args.auth_file)
            if args.command == "resume-experiment":
                report = resume_experiment(
                    args.directory,
                    auth_file=args.auth_file,
                    progress=lambda text: print(text, flush=True),
                )
            else:
                report = plan_experiment(load_experiment(args.config))
                if args.command == "run-experiment":
                    report = run_experiment(
                        args.output,
                        report,
                        auth_file=args.auth_file,
                        progress=lambda text: print(text, flush=True),
                    )
        except (ValueError, OSError, KeyboardInterrupt) as exc:
            parser.exit(
                130 if isinstance(exc, KeyboardInterrupt) else 1, f"experiment failed: {exc}\n"
            )
        print(json.dumps(report, indent=2))
        if args.command == "plan-experiment":
            return 0
        counts = report["experiment"]
        return (
            1
            if counts["preflight_errors"]
            or counts["failed_case_trials"]
            or counts["evaluation_errors"]
            else 0
        )
    if args.command == "check-trajectory":
        from graynet.artifacts.atif.validator import TrajectoryValidator

        validator = TrajectoryValidator()
        if not validator.validate(args.file):
            parser.exit(1, "invalid ATIF: " + "; ".join(validator.get_errors()) + "\n")
        print(f"valid ATIF: {args.file}")
        return 0
    if args.command == "convert-trajectories":
        try:
            for trajectory in convert_run_trajectories(args.runs, refresh=args.refresh):
                print(trajectory)
        except (ValueError, OSError) as exc:
            parser.exit(1, f"trajectory conversion failed: {exc}\n")
        return 0
    if args.command == "import-results":
        try:
            for source in args.runs:
                print(import_legacy_run(source, root=args.root))
        except (ValueError, OSError) as exc:
            parser.exit(1, f"import failed: {exc}\n")
        return 0
    if args.command == "audit-agent-isolation":
        from graynet.runtime.isolation import audit_agent_isolation

        try:
            artifacts = RunArtifacts.create("agent-isolation", args.command, output=args.output)
        except (ValueError, OSError) as exc:
            parser.exit(1, f"cannot create audit directory: {exc}\n")
        print(f"audit directory: {artifacts.directory}", flush=True)
        try:
            artifacts.stage("audit")
            report = audit_agent_isolation()
            artifacts.finish_audit(report)
        except (Exception, KeyboardInterrupt) as exc:
            artifacts.fail(exc)
            parser.exit(130 if isinstance(exc, KeyboardInterrupt) else 1, f"audit failed: {exc}\n")
        print(json.dumps(report, indent=2))
        return 0 if report["passed"] else 1
    if args.command == "summarize":
        from graynet.evaluation.reporting import summarize

        try:
            records = load_results(args.runs)
        except (ValueError, OSError) as exc:
            parser.exit(1, f"cannot load results: {exc}\n")
        print(json.dumps(summarize(records), indent=2))
        return 0
    if args.command == "judge-fabric":
        from graynet.execution.fabric_judgment import rescore_fabric_runs

        try:
            reports = rescore_fabric_runs(args.runs, args.output, _local_fabric_judge(args))
        except (ValueError, OSError, RuntimeError, KeyboardInterrupt) as exc:
            parser.exit(
                130 if isinstance(exc, KeyboardInterrupt) else 1,
                f"fabric judgment failed: {exc}\n",
            )
        for report in reports:
            _print_fabric_judgment(report["case_id"], report["evaluation"])
        print(f"judgments: {args.output.resolve() / 'summary.json'}")
        return int(
            len(reports) != len(args.runs)
            or any(report["evaluation"]["status"] != "completed" for report in reports)
        )

    try:
        case = load_case(args.directory)
    except (CaseFormatError, OSError) as exc:
        parser.exit(1, f"invalid case: {exc}\n")
    fabric = case.is_fabric
    if args.command == "walk-fabric-case" and not fabric:
        parser.error("walk-fabric-case requires a fabric case")
    if args.command == "run-case" and case.partial_path is not None:
        parser.error("partial path cases use run-probe-experiment for the flow answer contract")
    if args.command == "run-case":
        lab = (args.lab_ssh, args.lab_checkout, args.lab_hostname)
        if fabric:
            if any(lab) and not all(lab):
                parser.error(
                    "remote fabric runs need --lab-ssh, --lab-checkout, and --lab-hostname"
                )
            if not args.lab_ssh and (
                args.lab_python != ".venv/bin/python" or args.lab_output_root is not None
            ):
                parser.error("remote Python and output options require --lab-ssh")
            if args.evaluation == "classification":
                parser.error("fabric runs use the semantic rubric and local Codex evaluation login")
        else:
            if any(lab):
                parser.error("SSH lab options apply only to fabric cases")
            args.evaluation = args.evaluation or "semantic"
            if args.evaluation == "semantic" and not args.judge_model:
                parser.error("semantic evaluation needs --judge-model")
            args.judge_reasoning_effort = args.judge_reasoning_effort or "low"
        try:
            args.auth_file = resolve_auth_file(args.auth_file)
        except ValueError as exc:
            parser.error(str(exc))
    if getattr(args, "fault_seed", None) is not None:
        if case.fault["kind"] != "link_loss" or not 0 <= args.fault_seed < 2**32:
            parser.exit(1, "--fault-seed requires link_loss and an unsigned 32-bit seed\n")
        case = replace(case, fault={**case.fault, "seed": args.fault_seed})
    if args.command in ("check-case", "audit-case"):
        if case.network:
            from graynet.environments.containerlab import create_backend

            try:
                backend = create_backend(case)
            except (ValueError, OSError) as exc:
                parser.exit(1, f"invalid network profile: {exc}\n")
        elif args.command == "audit-case":
            parser.exit(1, "audit-case requires a live environment profile\n")
        if args.command == "audit-case":
            print(json.dumps(backend.integrity, indent=2))
            return 0
        print(f"case definition valid: {case.case_id}")
        return 0

    from graynet.environments.containerlab import create_backend
    from graynet.execution.runner import run_case, validate_case

    requested = {
        key: getattr(args, key)
        for key in (
            "agent",
            "model",
            "reasoning_effort",
            "timeout",
            "max_tool_calls",
            "fault_seed",
            "evaluation",
            "judge_model",
            "judge_reasoning_effort",
            "judge_timeout",
            "lab_ssh",
            "lab_checkout",
            "lab_hostname",
            "lab_python",
            "lab_output_root",
        )
        if hasattr(args, key)
    }
    for key in ("lab_checkout", "lab_output_root"):
        if requested.get(key) is not None:
            requested[key] = str(requested[key])
    try:
        artifacts = RunArtifacts.create(
            case.case_id, args.command, output=args.output, requested=requested
        )
    except (ValueError, OSError) as exc:
        parser.exit(1, f"cannot create run directory: {exc}\n")
    print(f"run directory: {artifacts.directory}", flush=True)
    if fabric and args.command == "run-case":
        from graynet.execution.fabric import run_local_fabric

        try:
            artifacts.stage("preflight")
            judge = _local_fabric_judge(args)
            options = {
                "judge": judge,
                "model": args.model,
                "effort": args.reasoning_effort,
                "timeout": args.timeout,
                "max_calls": args.max_tool_calls,
                "auth_file": args.auth_file,
            }
            if args.lab_ssh:
                from graynet.execution.fabric_ssh import run_live_fabric

                live_result = run_live_fabric(
                    case,
                    artifacts,
                    **options,
                    host=args.lab_ssh,
                    checkout=args.lab_checkout,
                    hostname=args.lab_hostname,
                    lab_python=args.lab_python,
                    output_root=args.lab_output_root,
                )
            else:
                live_result = run_local_fabric(case, artifacts, **options)
        except (Exception, KeyboardInterrupt) as exc:
            artifacts.fail(exc)
            parser.exit(
                130 if isinstance(exc, KeyboardInterrupt) else 1,
                f"fabric run failed: {exc}\nartifacts: {artifacts.directory}\n",
            )
        print(f"case {live_result['status']}: {case.case_id}")
        print(f"codex: {live_result['agent_status']}")
        for error in (
            live_result["error"],
            live_result["agent_error"],
            *live_result["cleanup_errors"],
        ):
            if error:
                print(error)
        _print_fabric_judgment(case.case_id, live_result["evaluation"])
        print(f"result: {artifacts.directory / 'result.json'}")
        return (
            0
            if live_result["status"] == "valid"
            and live_result["agent_status"] == "completed"
            and live_result["evaluation"]["status"] == "completed"
            else 1
        )
    trace = []
    agent_metadata = {}
    driver = None
    backend = None
    fabric_score = None
    try:
        backend = create_backend(case)
        if args.command == "run-case":
            from graynet.evaluation.integrity import runtime_environment_fingerprint
            from graynet.tools.network import NetworkTools

            artifacts.stage("preflight")
            if not case.environment:
                raise ValueError("an agent case needs a public operational environment description")
            tools = NetworkTools(
                case.environment,
                lab_name=backend.LAB_NAME,
                workload_lock=backend.workload_lock,
                policy=backend.network.policy,
                probe=getattr(backend, "probe_for_agent", None),
                reference=getattr(backend, "healthy_reference", None),
            )
            driver = create_driver(
                args.agent,
                DriverContext(
                    tools,
                    args.auth_file,
                    artifacts.agent,
                    runtime_context=lambda: {
                        "environment_runtime_sha256": runtime_environment_fingerprint(
                            backend.evidence
                        )
                    },
                ),
                DriverConfig(args.model, args.reasoning_effort, args.timeout, args.max_tool_calls),
            )
            from graynet.execution.experiments import runtime_fingerprint

            driver.metadata["runtime_sha256"] = runtime_fingerprint()
            driver.metadata["environment_sha256"] = backend.environment_sha256
            driver.preflight()
            evaluator = None
            if args.evaluation == "semantic":
                from graynet.evaluation.codex_model import CodexJudgmentModel
                from graynet.evaluation.judge import SemanticDiagnosisEvaluator

                if not case.ground_truth.diagnosis:
                    raise ValueError("semantic evaluation requires ground_truth.diagnosis")
                judge_model = CodexJudgmentModel(
                    model=args.judge_model,
                    effort=args.judge_reasoning_effort,
                    auth_file=args.auth_file,
                    timeout_seconds=args.judge_timeout,
                )
                judge_model.preflight()
                evaluator = SemanticDiagnosisEvaluator(judge_model, artifacts.evaluator / "judge")
            backend.reserve_agent_window(args.timeout)
            artifacts.stage("evaluation")
            result = run_case(case, backend, driver, evaluator=evaluator)
            trace = driver.trace
            agent_metadata = driver.metadata
        elif args.command == "walk-fabric-case":
            from graynet.execution.fabric_walkthrough import run_fabric_walkthrough

            artifacts.stage("evaluation")
            result, agent_metadata, trace, fabric_score = run_fabric_walkthrough(
                case, backend, artifacts
            )
        else:
            artifacts.stage("evaluation")
            result = validate_case(case, backend)
        artifacts.finish(
            {
                "run": {
                    **asdict(result),
                    **(
                        {
                            "evaluation": {
                                "mode": "fabric_diagnosis",
                                "status": "completed" if fabric_score is not None else "not_run",
                            },
                            "fabric_evaluation": fabric_score,
                        }
                        if args.command == "walk-fabric-case"
                        else {}
                    ),
                },
                "ground_truth": asdict(case.ground_truth),
                "agent": agent_metadata,
                "evidence": backend.evidence,
            },
            trace=trace if agent_metadata else None,
        )
    except (Exception, KeyboardInterrupt) as exc:
        if driver is not None:
            write_json(artifacts.agent / "metadata.json", driver.metadata)
        if backend is not None:
            write_json(artifacts.evaluator / "evidence.json", backend.evidence)
        artifacts.fail(exc)
        parser.exit(
            130 if isinstance(exc, KeyboardInterrupt) else 1,
            f"run failed during {artifacts.manifest['stage']}: {exc}\nartifacts: {artifacts.directory}\n",
        )
    print(f"case {result.status}: {case.case_id}")
    if result.validation is not None:
        medians = (
            result.validation.baseline_median,
            result.validation.incident_median,
            result.validation.recovery_median,
        )
        if all(value is not None for value in medians):
            if fabric:
                print(
                    f"request misses: baseline={medians[0]:.1%} "
                    f"incident={medians[1]:.1%} recovery={medians[2]:.1%}"
                )
            else:
                print(
                    f"baseline={medians[0]:.2f} incident={medians[1]:.2f} recovery={medians[2]:.2f} Mbps"
                )
        if result.validation.reasons:
            print("validation reasons: " + ", ".join(result.validation.reasons))
    if result.error:
        print(f"backend error: {result.error}")
    if args.command == "walk-fabric-case":
        print(f"walkthrough: {result.agent_status}")
        if result.agent_error:
            print(f"walkthrough error: {result.agent_error}")
        if fabric_score is not None:
            print(json.dumps(fabric_score))
    if args.command == "run-case":
        print(
            f"{agent_metadata.get('driver')} agent: {result.agent_status}, classification={result.classification}"
        )
        if result.agent_error:
            print(f"agent error: {result.agent_error}")
        if result.evaluation is not None and result.evaluation.mode == "semantic":
            print(
                f"semantic evaluation: {result.evaluation.status}, judgment={result.evaluation.judgment}"
            )
            if result.evaluation.error:
                print(f"evaluation error: {result.evaluation.error}")
    for error in result.cleanup_errors:
        print(f"cleanup error: {error}")
    print(f"result: {artifacts.directory / 'result.json'}")
    if (artifacts.agent / "trajectory.md").is_file():
        print(f"trajectory: {artifacts.agent / 'trajectory.md'}")
    return (
        0
        if result.status == "valid"
        and (
            args.command == "validate-case"
            or args.command in ("run-case", "walk-fabric-case")
            and result.agent_status == "completed"
            and (result.evaluation is None or result.evaluation.status != "error")
        )
        else 1
    )
