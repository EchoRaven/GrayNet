# Results from the first runs

All runs used the Codex driver with `gpt-6-astra` at the account's default (low)
reasoning effort, judged by `gpt-6-astra`. Each result is a **single run**; results vary
between runs. See [docs/hard-cases.md](../docs/hard-cases.md) for the cases and exams.

| File | Contents |
| --- | --- |
| `test_cases.csv` | One row per hand-written case: network, ground-truth faults, what the agent solved and missed |
| `exam_a_partial.csv` | Exam A questions 1-15 (11 scored), with judge points and a strict all-faults-found point |
| `qwen_vs_codex_small.csv` | Codex vs a local Qwen3 8B (the `ollama` driver) on the seven two-path cases: 6/7 vs 0/7 |
| `runs/<case-id>/<run-id>/` | Per run: `result.json`, `run.json`, the agent's `diagnosis.json`, readable `trajectory.md`, `metadata.json` (model, time, tool calls, tokens), and the judge's `evaluation.json` |

Exam A runs are stored under their earlier case ids `exam-qNN`, which are exam A
question NN (`exams/exam_a/qNN`). Raw driver logs, private evaluator evidence, and
source snapshots were left out; they stay in the local `results/` directory.

## Summary

- **Single faults: solved every time** on the two-path network (jitter, reordering,
  corruption, duplication, rate limit, healthy control) and on the 16- and 26-node
  networks in exam A.
- **One real cause hidden among decoys: solved** (`mesh_decoy`).
- **Several simultaneous faults: often missed.** The agent tends to report the loudest
  faults (congestion, loss) and stop. Corruption was missed in every exam question that
  contained it.
- **Exam A so far:** 7 of 11 scored questions by the judge, 6 of 11 strict; 17 of 28
  disasters solved. The 50-node tier was not reached before the usage limit.
- Three early mixed-case runs (`two_path_mix`, `mesh_asymmetric`, `mesh_multi_sick`
  before 2026-12-01 04:00 UTC in `runs/`) came from case versions whose congestion never
  really congested; their scores are unreliable. `test_cases.csv` uses the fixed reruns,
  and the composite effect check now rejects such cases.
