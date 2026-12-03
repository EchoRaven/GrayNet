"""Run the hard cases and an exam with Claude Code on several models, one lab at a time.

Case-major order (every model on case 1, then case 2, ...) so a partial run still
compares models on the same cases. Resumable: a (model, case) pair with a finished
run directory is skipped. The agent is graded offline later (scripts/judge_claude.py).

    python3 scripts/run_claude_matrix.py --models haiku sonnet opus
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
CLAUDE = "/data/common/haibotong/.tools/bin/claude"
CREDENTIALS = Path.home() / ".claude" / ".credentials.json"

CASES = [
    "cases/healthy_control",
    "cases/link_jitter",
    "cases/link_reorder",
    "cases/link_corrupt",
    "cases/link_duplicate",
    "cases/link_rate_limit",
    "cases/two_path_mix",
    "cases/mesh_control",
    "cases/mesh_jitter",
    "cases/mesh_reorder",
    "cases/mesh_corrupt",
    "cases/mesh_rate_limit",
    "cases/mesh_decoy",
    "cases/mesh_multi_sick",
    "cases/mesh_asymmetric",
    "cases/mesh_storm",
]


def budget(case: str) -> tuple[int, int]:
    """Same budgets as the Codex runs in reports/: two-path 300 s / 64, larger 900 s / 150."""
    if case.startswith("exams/"):
        return 900, 150
    return (900, 150) if "/mesh_" in case else (300, 64)


def token_seconds_left() -> float:
    oauth = json.loads(CREDENTIALS.read_text())["claudeAiOauth"]
    return oauth["expiresAt"] / 1000 - time.time()


def ensure_token(needed: int, log) -> None:
    """Never refresh inside a container; let the host CLI rotate the login when it expires."""
    left = token_seconds_left()
    if left >= needed:
        return
    if left > 0:
        log(f"token has {left:.0f}s left, need {needed}s; waiting for expiry to refresh")
        time.sleep(left + 30)
    for attempt in range(5):
        subprocess.run(
            [CLAUDE, "-p", "--model", "haiku", "--tools", "", "reply ok"],
            capture_output=True, text=True, timeout=180, check=False,
        )
        if token_seconds_left() >= needed:
            log(f"token refreshed: {token_seconds_left() / 3600:.1f}h left")
            return
        time.sleep(30 * (attempt + 1))
    raise SystemExit("could not refresh the Claude login")


def finished(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for run in directory.iterdir():
        result = run / "result.json"
        if result.is_file():
            try:
                data = json.loads(result.read_text())
            except ValueError:
                continue
            # A run cut off by a usage limit or infra error is retried.
            error = (data.get("run") or {}).get("agent_error") or ""
            if "usage limit" in error.lower() or "rate_limit" in error.lower():
                continue
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=["haiku", "sonnet", "opus"])
    parser.add_argument("--exam", default="exams/exam_a")
    parser.add_argument("--no-cases", action="store_true")
    parser.add_argument("--no-exam", action="store_true")
    parser.add_argument("--only", nargs="*", help="restrict to these case paths")
    parser.add_argument("--root", type=Path, default=REPOSITORY / "results" / "claude-matrix")
    args = parser.parse_args()
    cases = [] if args.no_cases else list(CASES)
    if not args.no_exam:
        key = json.loads((REPOSITORY / args.exam / "answer_key.json").read_text())
        cases += [f"exams/{q['case']}" for q in key["questions"]]
    if args.only:
        cases = [c for c in cases if c in args.only]
    log_path = args.root / "matrix.log"
    args.root.mkdir(parents=True, exist_ok=True)

    def log(text: str) -> None:
        line = f"{datetime.now(UTC).isoformat(timespec='seconds')} {text}"
        print(line, flush=True)
        with log_path.open("a") as stream:
            stream.write(line + "\n")

    for case in cases:
        timeout, calls = budget(case)
        for model in args.models:
            target = args.root / model / case.replace("/", "__")
            if finished(target):
                continue
            ensure_token(timeout + 1800, log)
            output = target / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            target.mkdir(parents=True, exist_ok=True)
            log(f"start {model} {case} timeout={timeout} calls={calls}")
            started = time.monotonic()
            with (target / "console.log").open("a") as console:
                process = subprocess.run(
                    [
                        str(REPOSITORY / "scripts" / "graynet-root"),
                        "run-case", case,
                        "--agent", "claude-code",
                        "--model", model,
                        "--evaluation", "classification",
                        "--timeout", str(timeout),
                        "--max-tool-calls", str(calls),
                        "--output", str(output),
                    ],
                    cwd=REPOSITORY, stdout=console, stderr=subprocess.STDOUT, check=False,
                )
            summary = {}
            try:
                summary = json.loads((output / "result.json").read_text())["run"]
            except (OSError, ValueError, KeyError):
                pass
            log(
                f"done  {model} {case} rc={process.returncode} "
                f"case={summary.get('status')} agent={summary.get('agent_status')} "
                f"cls={summary.get('classification')} {time.monotonic() - started:.0f}s"
            )
    log("matrix complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
