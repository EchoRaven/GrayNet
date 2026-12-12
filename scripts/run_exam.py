"""Take an exam: run each question with an agent, then score it into a CSV.

Run on the Linux host as root, from the repository root:

    sudo .venv/bin/python scripts/run_exam.py exams/exam_a \
        --auth-file /absolute/path/to/auth.json --judge-model gpt-6-astra

Questions run one at a time (they share lab names). A question whose faults do
not measurably degrade the service is rejected before the agent starts and
costs no model tokens. Scoring: 1 point per question the semantic judge passes
(all four dimensions correct). "Named interfaces" is a heuristic count of
disaster locations the answer mentions, not a judged score.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
LABEL = {
    "loss": "packet loss",
    "jitter": "jitter",
    "reorder": "reordering",
    "corrupt": "corruption",
    "duplicate": "duplication",
    "rate_limit": "rate limit",
    "congestion": "congestion",
}


def latest_run(case_id: str, after: str) -> Path | None:
    runs = sorted((REPOSITORY / "results" / "runs" / case_id).glob("*/"))
    runs = [run for run in runs if run.name >= after]
    return runs[-1] if runs else None


def load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def link_peers(network: str) -> dict[str, str]:
    import yaml

    topology_path = REPOSITORY / "environments" / network / "topology.clab.yml"
    topology = yaml.safe_load(topology_path.read_text(encoding="utf-8"))
    peers = {}
    for link in topology["topology"]["links"]:
        a, b = link["endpoints"]
        peers[a], peers[b] = b, a
    return peers


def score(question: dict, run: Path | None) -> dict:
    disasters = (
        "; ".join(
            f"{LABEL.get(d['type'], d['type'])} ({d['location']}, {d['detail']})"
            for d in question["disasters"]
        )
        or "none (healthy)"
    )
    row = {
        "Question": question["id"],
        "Network": f"{question['tier']} - {question['network']}",
        "Disasters": len(question["disasters"]),
        "GT fault type": disasters,
        "Status": "not run",
        "Judge point": "",
        "Detection": "",
        "Localization": "",
        "Mechanism": "",
        "Grounding": "",
        "Named interfaces (heuristic)": "",
        "Run": "",
    }
    if run is None:
        return row
    result = load(run / "result.json")
    status = (result.get("run") or {}).get("status") or load(run / "run.json").get("status", "")
    evaluation = load(run / "evaluator" / "judge" / "evaluation.json")
    dims = (evaluation.get("judgment") or evaluation).get("dimensions", {}) if evaluation else {}
    answer = load(run / "agent" / "diagnosis.json")
    text = f"{answer.get('component', '')} {answer.get('explanation', '')}"
    mentioned = set(re.findall(r"[a-z][a-z0-9-]*:eth\d+", text))
    peers = link_peers(question["network"])
    named = sum(
        1 for d in question["disasters"] if {d["location"], peers.get(d["location"])} & mentioned
    )
    row.update(
        Status=status if dims else f"{status} (not scored)",
        Run=str(run.relative_to(REPOSITORY)),
    )
    if dims:
        row.update(
            {
                "Judge point": int(all(v.get("status") == "correct" for v in dims.values())),
                "Detection": dims.get("detection", {}).get("status", ""),
                "Localization": dims.get("localization", {}).get("status", ""),
                "Mechanism": dims.get("mechanism", {}).get("status", ""),
                "Grounding": dims.get("grounding", {}).get("status", ""),
                "Named interfaces (heuristic)": f"{named} of {len(question['disasters'])}",
            }
        )
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exam", type=Path, help="exam directory, such as exams/exam_a")
    parser.add_argument("--auth-file", type=Path)
    parser.add_argument("--judge-model", default="gpt-6-astra")
    parser.add_argument("--agent", default="codex")
    parser.add_argument("--model", help="agent model, such as qwen3:8b for --agent ollama")
    parser.add_argument("--reasoning-effort", help="agent reasoning effort")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--max-tool-calls", type=int, default=150)
    parser.add_argument("--first", type=int, default=1, help="first question number")
    parser.add_argument("--last", type=int, help="last question number")
    parser.add_argument("--questions", help="comma-separated question numbers, such as 3,4,7")
    parser.add_argument(
        "--prompt-variant",
        choices=["multi"],
        help="prompt ablation: multi adds stronger multi-fault wording (default: benchmark prompt)",
    )
    parser.add_argument("--score-only", action="store_true", help="score existing runs only")
    parser.add_argument("--output", type=Path, help="CSV path (default: <exam>/results.csv)")
    args = parser.parse_args()
    exam = (REPOSITORY / args.exam).resolve() if not args.exam.is_absolute() else args.exam
    key = load(exam / "answer_key.json")
    if not key:
        parser.error(f"{exam} has no answer_key.json")
    last = args.last or key["questions_total"]
    questions = [q for q in key["questions"] if args.first <= q["question"] <= last]
    if args.questions:
        wanted = {int(n) for n in args.questions.split(",") if n.strip()}
        questions = [q for q in questions if q["question"] in wanted]
    environment = dict(os.environ)
    environment.pop("GRAYNET_PROMPT_VARIANT", None)
    if args.prompt_variant:
        environment["GRAYNET_PROMPT_VARIANT"] = args.prompt_variant
    started = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    if not args.score_only:
        if args.auth_file is None:
            parser.error("--auth-file is required unless --score-only is used")
        for q in questions:
            print(f"=== {q['id']} ({q['tier']}, {len(q['disasters'])} disasters)", flush=True)
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "graynet",
                    "run-case",
                    str(exam.parent / q["case"]),
                    "--agent",
                    args.agent,
                    "--judge-model",
                    args.judge_model,
                    "--auth-file",
                    str(args.auth_file.resolve()),
                    "--timeout",
                    str(args.timeout),
                    "--max-tool-calls",
                    str(args.max_tool_calls),
                    *(["--model", args.model] if args.model else []),
                    *(
                        ["--reasoning-effort", args.reasoning_effort]
                        if args.reasoning_effort
                        else []
                    ),
                ],
                cwd=REPOSITORY,
                env=environment,
                check=False,
            )
    after = "" if args.score_only else started
    rows = [score(q, latest_run(q["id"], after)) for q in questions]
    output = args.output or exam / "results.csv"
    with output.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    scored = [r for r in rows if r["Judge point"] != ""]
    points = sum(r["Judge point"] for r in scored)
    print(
        f"{points} / {len(scored)} points on scored questions ({len(rows)} questions) -> {output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
