"""Run the hard cases and an exam with Claude Code on several models, one lab at a time.

Case-major order (every model on case 1, then case 2, ...) so a partial run still
compares models on the same cases. Resumable: a (model, case) pair with a finished
run directory is skipped. The agent is graded offline later (scripts/judge_claude.py).

    python3 scripts/run_claude_matrix.py --models haiku sonnet opus
"""

import argparse
import fcntl
import hashlib
import json
import os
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
    """Same budgets as the Codex runs in reports/: two-path 300 s / 64, larger 900 s / 150.
    Exams and GraynetBench-200 use 900 s / 150 for every question."""
    if case.startswith(("exams/", "bench/")):
        return 900, 150
    return (900, 150) if "/mesh_" in case else (300, 64)


def token_seconds_left() -> float:
    oauth = json.loads(CREDENTIALS.read_text())["claudeAiOauth"]
    return oauth["expiresAt"] / 1000 - time.time()


def ensure_token(needed: int, log) -> None:
    """Never refresh inside a container; let the host CLI rotate the login when it expires.
    Lanes share one login, so only one process may check or refresh it at a time."""
    lock = CREDENTIALS.with_name(".graynet-refresh.lock")
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _ensure_token(needed, log)


def _ensure_token(needed: int, log) -> None:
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


KEY_SPENT = ("credit balance", "billing", "usage limit", "spend limit", "quota")


class KeyPool:
    """API keys used in order; a key that runs out of credit is skipped for good.

    The active key is written as {"ANTHROPIC_API_KEY": ...} to a 0600 file the agent
    runtime reads; lanes share the pool under a file lock."""

    def __init__(self, keys_file: Path):
        self.keys_file = keys_file
        self.state = keys_file.with_name("graynet-keys-spent")
        self.active = keys_file.with_name("graynet-claude-api.json")
        self.lock = keys_file.with_name(".graynet-keys.lock")

    def _keys(self) -> list[str]:
        return [k.strip() for k in self.keys_file.read_text().splitlines() if k.strip()]

    def _spent(self) -> set[str]:
        return set(self.state.read_text().split()) if self.state.exists() else set()

    @staticmethod
    def _tag(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def current(self) -> Path | None:
        with self.lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            spent = self._spent()
            for key in self._keys():
                if self._tag(key) not in spent:
                    descriptor = os.open(self.active, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(descriptor, "w") as stream:
                        json.dump({"ANTHROPIC_API_KEY": key}, stream)
                    return self.active
            return None

    def retire(self, key_file: Path) -> None:
        key = json.loads(key_file.read_text())["ANTHROPIC_API_KEY"]
        with self.lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with self.state.open("a") as stream:
                stream.write(self._tag(key) + "\n")


INFRA_ATTEMPTS = 3


def finished(directory: Path) -> bool:
    """A finished run is one the model was judged on. Runs cut off by a spent key, a
    rate limit, or a lab failure (deploy, BGP, teardown) are retried, up to
    INFRA_ATTEMPTS lab failures per question."""
    if not directory.is_dir():
        return False
    infra = 0
    for run in directory.iterdir():
        result = run / "result.json"
        if not result.is_file():
            continue
        try:
            data = (json.loads(result.read_text()).get("run")) or {}
        except ValueError:
            continue
        error = (data.get("agent_error") or "").lower()
        if any(word in error for word in (*KEY_SPENT, "rate_limit", "overloaded")):
            continue
        if data.get("status") == "error" or error.startswith("sessionerror"):
            infra += 1
            continue
        return True
    return infra >= INFRA_ATTEMPTS


def teardown(topology: Path, log) -> None:
    """Destroy any lab still running from this topology (a lost teardown keeps its
    management addresses and breaks the next large lab)."""
    pinned = topology.with_name(".graynet-mgmt." + topology.name)
    left = subprocess.run(
        ["docker", "ps", "-q", "--filter", f"label=clab-topo-file={pinned}"],
        capture_output=True, text=True, check=False,
    ).stdout.split()
    if not left or not pinned.is_file():
        return
    log(f"destroying {len(left)} leftover containers of {topology.parent.name}")
    repo = str(REPOSITORY)
    subprocess.run(
        [
            "docker", "run", "--rm", "--privileged", "--pid", "host", "--network", "host",
            "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-v", "/var/run/netns:/var/run/netns:rshared",
            "-v", f"{repo}:{repo}", "-w", repo,
            "--entrypoint", "/usr/bin/containerlab", "graynet-runner:0.1",
            "destroy", "--topo", str(pinned), "--cleanup",
        ],
        capture_output=True, text=True, check=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=["haiku", "sonnet", "opus"])
    parser.add_argument("--exam", default="exams/exam_a")
    parser.add_argument("--no-cases", action="store_true")
    parser.add_argument("--no-exam", action="store_true")
    parser.add_argument("--only", nargs="*", help="restrict to these case paths")
    parser.add_argument("--root", type=Path, default=REPOSITORY / "results" / "claude-matrix")
    parser.add_argument("--effort", help="Claude Code --effort level for the agent")
    parser.add_argument(
        "--spec", action="append", default=[],
        help="MODEL:all or MODEL:foundation; replaces --models (foundation runs come first)",
    )
    parser.add_argument(
        "--api-keys", type=Path, help="file of Anthropic API keys, one per line; no Max login"
    )
    parser.add_argument(
        "--infra-attempts", type=int, default=INFRA_ATTEMPTS,
        help="lab failures per question before giving up",
    )
    parser.add_argument("--lanes", type=int, default=1, help="parallel lanes in total")
    parser.add_argument("--lane", type=int, default=0, help="this process's lane, 0-based")
    args = parser.parse_args()
    global INFRA_ATTEMPTS
    INFRA_ATTEMPTS = args.infra_attempts
    cases = [] if args.no_cases else list(CASES)
    foundation: set[str] = set()
    topology: dict[str, Path] = {}
    if not args.no_exam:
        exam = Path(args.exam)
        key = json.loads((REPOSITORY / exam / "answer_key.json").read_text())
        for q in key["questions"]:
            path = str(exam.parent / q["case"])
            cases.append(path)
            if q.get("network"):
                topology[path] = REPOSITORY / "environments" / q["network"] / "topology.clab.yml"
            if q.get("foundation"):
                foundation.add(path)
    if args.only:
        cases = [c for c in cases if c in args.only]
    if args.spec:
        specs = [tuple(spec.split(":", 1)) for spec in args.spec]
        first = [(m, c) for m, sel in specs if sel == "foundation" for c in cases if c in foundation]
        first += [(m, c) for m, sel in specs if sel == "all" for c in cases if c in foundation]
        rest = [(m, c) for m, sel in specs if sel == "all" for c in cases if c not in foundation]
        items = sorted(first, key=lambda item: cases.index(item[1])) + rest
    else:
        items = [(m, c) for c in cases for m in args.models]
    # Split by question, never by run: two runs of one question share a lab name.
    order = list(dict.fromkeys(c for _, c in items))
    items = [(m, c) for m, c in items if order.index(c) % args.lanes == args.lane]
    if args.lanes > 1:
        os.environ["CLAB_MGMT_NETWORK"] = f"graynet-clab{args.lane}"
        os.environ["CLAB_MGMT_SUBNET"] = f"10.214.{4 * args.lane}.0/22"
        os.environ["GRAYNET_AGENT_SUBNET_PREFIX"] = f"10.{213 - args.lane}"
    log_path = args.root / (f"matrix-lane{args.lane}.log" if args.lanes > 1 else "matrix.log")
    args.root.mkdir(parents=True, exist_ok=True)

    def log(text: str) -> None:
        line = f"{datetime.now(UTC).isoformat(timespec='seconds')} {text}"
        print(line, flush=True)
        with log_path.open("a") as stream:
            stream.write(line + "\n")

    pool = KeyPool(args.api_keys) if args.api_keys else None
    queue = list(items)
    while queue:
        model, case = queue.pop(0)
        timeout, calls = budget(case)
        target = args.root / model / case.replace("/", "__")
        if finished(target):
            continue
        if pool:
            key_file = pool.current()
            if key_file is None:
                log("all API keys are spent; stopping")
                return 1
            os.environ["GRAYNET_AUTH_FILE"] = str(key_file)
        else:
            ensure_token(timeout + 1800, log)
        if case in topology:
            teardown(topology[case], log)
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
                    *(["--reasoning-effort", args.effort] if args.effort else []),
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
        if case in topology:
            teardown(topology[case], log)
        error = (summary.get("agent_error") or "").lower()
        if pool and any(word in error for word in KEY_SPENT):
            pool.retire(key_file)
            log(f"API key retired after: {error[:160]}")
            queue.insert(0, (model, case))
        elif "rate_limit" in error or "overloaded" in error:
            time.sleep(120)
            queue.insert(0, (model, case))
        elif not finished(target):
            log(f"lab failure on {case}; queued for retry")
            queue.append((model, case))
    log("matrix complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
