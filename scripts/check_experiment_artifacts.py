"""Read-only verification of a finished experiment and its native ATIF files.

Usage: python scripts/check_experiment_artifacts.py results/experiments/pilot
Incorrect diagnoses and explicitly excluded cases are retained outcomes, not
artifact corruption. This checks frozen identities, hashes, exports, recorded
visibility checks and the stored aggregate; it does not judge explanations.
"""

import argparse
import hashlib
import json
from pathlib import Path

from graynet.artifacts import load_results
from graynet.atif.validator import TrajectoryValidator
from graynet.experiments import plan_digest
from graynet.integrity import audit_observations
from graynet.reporting import summarize


def check(directory: Path) -> dict:
    directory = directory.resolve()
    plan = json.loads((directory / "experiment.json").read_text())
    if plan["status"] != "finished" or plan["plan_sha256"] != plan_digest(plan):
        raise ValueError("experiment is unfinished or its frozen identity changed")
    records = []
    trajectories = 0
    visibility_checked = 0
    for trial in plan["trials"]:
        if trial["status"] != "finished":
            raise ValueError("planned trial was not finalized")
        relative = "runs/" + trial["id"]
        if trial.get("run_directory") != relative:
            raise ValueError("trial directory differs from frozen identity")
        run_dir = directory / relative
        if not run_dir.resolve().is_relative_to(directory):
            raise ValueError("trial path escaped experiment directory")
        if trial.get("case_status") == "preflight_error":
            manifest = json.loads((run_dir / "run.json").read_text())
            if manifest.get("status") != "failed" or (run_dir / "result.json").exists():
                raise ValueError("preflight error has inconsistent artifacts")
            for name, expected in manifest.get("artifacts", {}).items():
                path = run_dir / name
                if path.is_symlink() or not path.resolve().is_relative_to(run_dir) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected["sha256"]:
                    raise ValueError("preflight artifact does not match manifest")
            continue
        loaded = load_results([run_dir])
        if not loaded:
            if trial.get("case_status") != "preflight_error":
                raise ValueError("finished case is missing its evaluation result")
            continue
        record = loaded[0]
        if record["run"]["case_id"] != trial["case_id"]:
            raise ValueError("run belongs to another planned case")
        metadata = record.get("agent", {})
        if metadata.get("runtime_sha256") != plan["runtime_sha256"]:
            raise ValueError("run runtime differs from frozen experiment")
        if any(metadata.get(key) != trial["agent"][key] for key in ("driver", "model", "reasoning_effort", "timeout_seconds", "max_tool_calls")):
            raise ValueError("run agent differs from frozen matrix")
        if trial["fault_seed"] is not None:
            evidence = json.loads((run_dir / "evaluator/evidence.json").read_text())
            if evidence.get("injection", {}).get("seed") != trial["fault_seed"]:
                raise ValueError("recorded loss seed differs from frozen matrix")
        trajectory = run_dir / "agent/trajectory.json"
        if trajectory.exists():
            validator = TrajectoryValidator()
            if not validator.validate(trajectory):
                raise ValueError("invalid ATIF: " + "; ".join(validator.get_errors()))
            trajectories += 1
        elif record["run"]["agent_status"] != "not_run":
            raise ValueError("attempted agent is missing its native trajectory")
        tool_trace = run_dir / "agent/tools.json"
        if tool_trace.exists():
            observed = audit_observations(json.loads(tool_trace.read_text()))
            if observed != metadata.get("visibility_audit"):
                raise ValueError("recorded visibility audit disagrees with actual returned observations")
            if not observed["passed"] and record["run"]["status"] == "valid":
                raise ValueError("exposed private observations were admitted as a valid episode")
            visibility_checked += 1
        records.append(record)
    computed = summarize(records)
    stored = json.loads((directory / "summary.json").read_text())
    # This optional cohort field was added after the first hardened pilot.
    # Missing historical values stay unknown; do not rewrite old summaries.
    for agent in stored.get("agents", []):
        agent.setdefault("environment_runtime_sha256", None)
    if any(stored.get(key) != value for key, value in computed.items()):
        raise ValueError("stored summary differs from artifact-verified records")
    return {"planned_trials": len(plan["trials"]), "evaluation_records": len(records),
            "valid_atif": trajectories, "checked_visibility_audits": visibility_checked,
            "preflight_errors": sum(trial.get("case_status") == "preflight_error" for trial in plan["trials"]),
            "excluded": computed["excluded"], "scope": "Artifact consistency, not semantic diagnosis validation."}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(check(args.directory), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
