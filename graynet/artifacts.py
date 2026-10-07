"""Versioned, evaluator-owned run directories and lossless legacy imports."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
from typing import Any, Iterable
import uuid

SCHEMA_VERSION = 1


def default_output_root(command: str) -> Path:
    """Keep scored agent runs separate from development diagnostics."""
    if command == "run-case":
        return Path("results/runs")
    diagnostics = {"validate-case": "validation", "smoke-case": "smoke", "audit-agent-isolation": "audits",
                   "audit-network-tools": "audits", "stress-workloads": "stress"}
    return Path("diagnostics") / diagnostics.get(command, "other")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: Any) -> None:
    """Replace a JSON document atomically, including on interrupted runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _component(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]", "-", value)
    if value in ("", ".", ".."):
        raise ValueError("invalid run path component")
    return value


class RunArtifacts:
    """One exclusive directory per attempt; never mounted into the agent."""

    def __init__(self, directory: Path, *, case_id: str, command: str,
                 requested: dict[str, Any] | None = None, origin: dict[str, Any] | None = None):
        if directory.suffix == ".json":
            raise ValueError("--output is now a run directory, not a JSON file")
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=False)
        self.agent = self.directory / "agent"
        self.evaluator = self.directory / "evaluator"
        self.evaluator.mkdir()
        self.manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION, "run_id": self.directory.name,
            "case_id": case_id, "command": command, "status": "running",
            "stage": "setup", "created_at": utc_now(), "finished_at": None,
            "requested": requested or {}, "origin": origin or {"kind": "execution"},
            "artifacts": {},
        }
        self._save()

    @classmethod
    def create(cls, case_id: str, command: str, *, output: Path | None = None,
               root: Path | None = None, requested: dict[str, Any] | None = None) -> "RunArtifacts":
        run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}-{command}-{uuid.uuid4().hex[:8]}"
        return cls(output if output is not None else (root if root is not None else default_output_root(command)) / _component(case_id) / run_id,
                   case_id=case_id, command=command, requested=requested)

    def _save(self) -> None:
        write_json(self.directory / "run.json", self.manifest)

    def stage(self, name: str) -> None:
        self.manifest["stage"] = name
        self._save()

    def finish(self, record: dict[str, Any], *, trace: list[dict[str, Any]] | None = None) -> None:
        # result.json remains directly readable by the existing aggregate scorer.
        result = {"schema_version": SCHEMA_VERSION,
                  **{key: record[key] for key in ("run", "ground_truth", "agent")}}
        write_json(self.directory / "result.json", result)
        write_json(self.evaluator / "evidence.json", record.get("evidence", {}))
        if trace is not None and not (self.agent / "tools.json").exists():
            write_json(self.agent / "tools.json", trace)
        if record["agent"] and not (self.agent / "metadata.json").exists():
            write_json(self.agent / "metadata.json", record["agent"])
        self.manifest.update(status="finished", stage="complete", finished_at=utc_now(),
                             case_status=record["run"]["status"], agent_status=record["run"]["agent_status"])
        self._index()

    def fail(self, error: BaseException) -> None:
        self.manifest.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                             finished_at=utc_now(), error=f"{type(error).__name__}: {error}")
        self._index()

    def finish_audit(self, report: dict[str, Any]) -> None:
        write_json(self.directory / "audit.json", report)
        self.manifest.update(status="finished", stage="complete", finished_at=utc_now(), passed=report["passed"])
        self._index()

    def _index(self) -> None:
        self.manifest["artifacts"] = artifact_index(self.directory)
        self._save()


def artifact_index(directory: Path) -> dict[str, Any]:
    return {
        path.relative_to(directory).as_posix(): {
            "bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path != directory / "run.json"
    }


def convert_run_trajectories(paths: Iterable[Path], *, refresh: bool = False) -> list[Path]:
    """Replace derived views only; archive old custom views and reindex the manifest."""
    from graynet.atif import Trajectory
    from graynet.trajectory import save_trajectory

    converted = []
    seen = set()
    for supplied in paths:
        if not supplied.is_dir():
            raise ValueError(f"expected a run directory or results tree: {supplied}")
        manifests = [supplied / "run.json"] if (supplied / "run.json").is_file() else sorted(supplied.rglob("run.json"))
        for manifest_path in manifests:
            directory = manifest_path.parent.resolve()
            if directory in seen:
                continue
            seen.add(directory)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("status") == "running":
                raise ValueError(f"refusing to postprocess an active or unfinished run: {directory}")
            agent = directory / "agent"
            if not agent.is_dir():
                continue
            trajectory_file = agent / "trajectory.json"
            existing = None
            if trajectory_file.is_file():
                existing = json.loads(trajectory_file.read_text(encoding="utf-8"))
                if existing.get("schema_version") == "ATIF-v1.7":
                    Trajectory.model_validate(existing)
                    if not refresh:
                        converted.append(trajectory_file)
                        continue
            # Check integrity before touching a recorded experiment. Re-indexing
            # must not silently bless unrelated modifications to its evidence.
            for relative, expected in manifest.get("artifacts", {}).items():
                path = directory / relative
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected["sha256"]:
                    raise ValueError(f"artifact no longer matches its manifest: {path}")
            preserved = []
            backup_category = "pre-atif"
            if existing and existing.get("schema_version") == "ATIF-v1.7":
                backup_category = "atif-" + hashlib.sha256(trajectory_file.read_bytes()).hexdigest()[:12]
            for name in ("trajectory.json", "trajectory.md"):
                previous = agent / name
                if previous.is_file():
                    backup = agent / "legacy" / backup_category / name
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    if backup.exists():
                        if backup.read_bytes() != previous.read_bytes():
                            raise FileExistsError(f"different backup already exists: {backup}")
                    else:
                        shutil.copyfile(previous, backup)
                    preserved.append(backup.relative_to(directory).as_posix())
            metadata_file = agent / "metadata.json"
            result_file = directory / "result.json"
            record = json.loads(result_file.read_text(encoding="utf-8")) if result_file.exists() else {}
            metadata = json.loads(metadata_file.read_text(encoding="utf-8")) if metadata_file.exists() else record.get("agent", {})
            if "status" not in metadata and record.get("run"):
                metadata = {**metadata, "status": record["run"]["agent_status"]}
            trace_file = agent / "tools.json"
            trace = json.loads(trace_file.read_text(encoding="utf-8")) if trace_file.exists() else []
            save_trajectory(agent, trace=trace, metadata=metadata)
            manifest.setdefault("postprocessing", []).append({
                "kind": "atif_conversion", "schema_version": "ATIF-v1.7", "converted_at": utc_now(), "preserved": preserved,
                "refresh": refresh,
            })
            manifest["artifacts"] = artifact_index(directory)
            write_json(manifest_path, manifest)
            converted.append(trajectory_file)
    if not converted:
        raise ValueError("no run directories with agent recordings found")
    return converted


# Explicit allowlist: do not copy credentials, sessions, or arbitrary adjacent files.
LEGACY_AGENT_FILES = {
    "prompt.txt": "input/prompt.txt", "config.toml": "input/config.toml",
    "diagnosis.schema.json": "input/diagnosis.schema.json",
    "events.jsonl": "logs/events.jsonl", "stderr.txt": "logs/stderr.txt",
    "egress.jsonl": "logs/egress.jsonl", "tools.json": "tools.json",
    "diagnosis.json": "diagnosis.json", "metadata.json": "metadata.json",
}


def _evaluation_record(value: Any, source: Path) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("run"), dict):
        raise ValueError(f"not an evaluation result: {source}")
    if not all(key in value["run"] for key in ("case_id", "status", "agent_status")):
        raise ValueError(f"incomplete evaluation record: {source}")
    if "schema_version" in value and value["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"unsupported result schema version: {source}")
    run = value["run"]
    if not isinstance(run["case_id"], str) or not run["case_id"] or run["status"] not in ("valid", "invalid", "error") or run["agent_status"] not in ("not_run", "completed", "error"):
        raise ValueError(f"invalid case identity or outcome: {source}")
    if not all(key in value for key in ("ground_truth", "agent")):
        # Early pilot records predate these fields. Unknown reference
        # stays null; do not backfill it from today's case definition.
        return {**value, "ground_truth": value.get("ground_truth"), "agent": value.get("agent", {})}
    return value


def import_legacy_run(source: Path, *, root: Path = Path("diagnostics/imported")) -> Path:
    """Copy a historical attempt, retaining original bytes, scores and provenance."""
    from graynet.trajectory import save_trajectory

    if source.is_symlink() or not source.is_file():
        raise ValueError("legacy source must be a regular JSON run file")
    raw = source.read_bytes()
    record = json.loads(raw)
    is_audit = isinstance(record, dict) and type(record.get("passed")) is bool and isinstance(record.get("checks"), dict)
    if not is_audit:
        record = _evaluation_record(record, source)
    if "schema_version" in record:
        raise ValueError("this run already uses the structured format")
    digest = hashlib.sha256(raw).hexdigest()
    case_id = "agent-isolation" if is_audit else record["run"]["case_id"]
    destination = root / _component(case_id) / f"{_component(source.stem)}-{digest[:12]}"
    origin = {"kind": "legacy_import", "source": str(source.resolve()), "source_sha256": digest,
              "original_run_time": None, "note": "Imported copy, not a new execution; original timestamps and scores are unchanged."}
    if destination.exists():
        manifest = json.loads((destination / "run.json").read_text(encoding="utf-8"))
        if manifest.get("origin") == origin and manifest.get("status") == "finished":
            return destination.resolve()
        raise FileExistsError(f"incomplete or different import already exists: {destination}")
    artifacts = RunArtifacts(destination, case_id=case_id, command="import", origin=origin)
    try:
        artifacts.stage("import")
        originals = artifacts.directory / "original"
        originals.mkdir()
        shutil.copyfile(source, originals / "result.json")
        if is_audit:
            artifacts.finish_audit(record)
            return artifacts.directory
        legacy_agent = source.with_name(source.stem + "-agent")
        if legacy_agent.is_symlink():
            raise ValueError("legacy agent directory must not be a symlink")
        for name, target in LEGACY_AGENT_FILES.items():
            path = legacy_agent / name
            if path.is_symlink():
                raise ValueError(f"refusing a symlinked agent artifact: {path}")
            if path.is_file():
                copied = artifacts.agent / target
                copied.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, copied)
        # Observations already embedded in old records survive even if -agent is absent.
        trace = record.get("diagnostic_trace", [])
        if (artifacts.agent / "tools.json").is_file():
            trace = json.loads((artifacts.agent / "tools.json").read_text(encoding="utf-8"))
        if record["agent"] or trace:
            save_trajectory(artifacts.agent, trace=trace,
                            metadata={"status": record["run"]["agent_status"], **record["agent"]})
        artifacts.finish(record, trace=trace if record["agent"] or trace else None)
    except BaseException as exc:
        artifacts.fail(exc)
        raise
    return artifacts.directory


def load_results(paths: Iterable[Path]) -> list[dict[str, Any]]:
    """Accept result files, one run directory, or a results tree; deduplicate overlaps."""
    records = []
    identities = set()
    for supplied in paths:
        if supplied.is_dir():
            if (supplied / "run.json").is_file():
                candidates = [supplied / "result.json"] if (supplied / "result.json").is_file() else []
            else:
                candidates = sorted(path for path in supplied.rglob("result.json") if (path.parent / "run.json").is_file())
        else:
            if not supplied.is_file():
                raise FileNotFoundError(supplied)
            candidates = [supplied]
        for path in candidates:
            record = _evaluation_record(json.loads(path.read_text(encoding="utf-8")), path)
            manifest_path = path.parent / "run.json"
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest["status"] != "finished":
                    continue
                for relative, expected in manifest.get("artifacts", {}).items():
                    artifact = path.parent / relative
                    if artifact.is_symlink() or not artifact.resolve().is_relative_to(path.parent.resolve()) or not artifact.is_file() or hashlib.sha256(artifact.read_bytes()).hexdigest() != expected["sha256"]:
                        raise ValueError(f"artifact no longer matches its manifest: {artifact}")
                identity = manifest.get("origin", {}).get("source_sha256") or str(path.resolve())
            else:
                identity = hashlib.sha256(path.read_bytes()).hexdigest()
            if identity not in identities:
                records.append(record)
                identities.add(identity)
    if not records:
        raise ValueError("no completed evaluation records found (preflight failures and unfinished runs have no result)")
    return records
