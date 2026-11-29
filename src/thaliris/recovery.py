"""Persistent receipts kept independently of the bounded task projection."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import uuid
from pathlib import Path

from . import core


DIRECTORY = "recovery"
TASK_EVIDENCE_DIRECTORY = "task-evidence"


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("expected a SHA-256 digest")
    return value


def _task_id(value: str) -> str:
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("expected an exact task id")
    return value


def _task_file(root: Path, task_id: str, name: str) -> Path:
    # The recovery root was ignored even in projects with a legacy state
    # singleton. Receipt identity stays stable when task state moves.
    return core._safe_without_final_symlink(root,
        f"{core._CONTEXT_DIR}/{DIRECTORY}/{TASK_EVIDENCE_DIRECTORY}/{_task_id(task_id)}/{name}")


def _store(root: Path, task_id: str, directory: str, body: dict) -> str:
    """Caller holds the project lock. Identical delivery has one immutable receipt."""
    raw = canonical_json(body)
    digest = hashlib.sha256(raw).hexdigest()
    path = _task_file(root, task_id, f"{directory}/{digest}.json")
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError("recovery receipt digest mismatch")
    else:
        core._atomic_write(path, raw)
    return digest


def _read(root: Path, task_id: str, directory: str, digest: str) -> dict:
    path = _task_file(root, task_id, f"{directory}/{_sha(digest)}.json")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("recovery receipt digest mismatch")
    return json.loads(raw)


def inbox_append(root: Path, task_id: str, kind: str, handoff_id: str | None, raw: object) -> str:
    """Capture already-bound evidence before attempting the hot-state write."""
    if kind not in {"handoff", "claims", "observation"}:
        raise ValueError("unknown Inbox receipt kind")
    if handoff_id is not None:
        core._bounded_label(handoff_id, "handoff id")
    return _store(root, task_id, "inbox", {"task_id": task_id, "kind": kind, "handoff_id": handoff_id, "raw": raw})


def inbox_get(root: Path, task_id: str, digest: str) -> dict:
    return _read(root, task_id, "inbox", digest)


def inbox_projected(root: Path, task_id: str, digest: str) -> None:
    """Append a projection receipt only after the state transaction commits."""
    path = _task_file(root, task_id, f"inbox-projections/{_sha(digest)}.json")
    body = canonical_json({"inbox_ref": digest})
    if path.exists():
        if path.read_bytes() != body:
            raise ValueError("invalid Inbox projection receipt")
    else:
        core._atomic_write(path, body)


def inbox_pending(root: Path, task_id: str) -> list[str]:
    directory = _task_file(root, task_id, "inbox")
    if not directory.exists():
        return []
    pending = []
    for path in directory.iterdir():
        if re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
            projected = _task_file(root, task_id, f"inbox-projections/{path.name}")
            if not projected.exists() or projected.read_bytes() != canonical_json({"inbox_ref": path.stem}):
                pending.append(path.stem)
    return sorted(pending)


def continuation_create(root: Path, selection: object, successor_id: str) -> dict:
    """Snapshot unresolved links against the explicitly selected predecessor bytes."""
    if not isinstance(selection, dict) or set(selection) != {"task_id", "revision", "state_sha256"}:
        raise ValueError("capacity continuation requires predecessor task_id, revision and state_sha256")
    task_id = _task_id(selection["task_id"])
    previous = core.selected_task(root)
    try:
        core.select_task(root, task_id)
        predecessor = core._load_state(root)
        predecessor_path = core._state_path(root)
        with predecessor_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    finally:
        core.select_task(root, previous)
    if digest != _sha(selection["state_sha256"]):
        raise ValueError("capacity continuation predecessor state hash changed")
    if type(selection["revision"]) is not int or selection["revision"] != predecessor["revision"]:
        raise ValueError("capacity continuation predecessor revision changed")
    observations, judgments, _ = grouped_evidence(predecessor)
    for observation in observations:
        del observation["excerpt"]
    body = {"predecessor": selection, "successor_task_id": _task_id(successor_id), "unresolved": {
        "observations": observations, "judgments": judgments, "inbox_refs": inbox_pending(root, task_id),
        "prior_continuation_refs": [item["locator"] for item in predecessor["evidence_refs"] if item["kind"] == "capacity-continuation"],
    }}
    digest = _store(root, task_id, "continuations", body)
    path = _task_file(root, task_id, f"continuations/{digest}.json")
    return {"task_id": task_id, "sha256": digest, "locator": path.relative_to(root).as_posix()}


def continuation_get(root: Path, task_id: str, digest: str) -> dict:
    return _read(root, task_id, "continuations", digest)


def continuation_link(root: Path, state: dict) -> dict | None:
    if "capacity-continuation" not in core._known_ids(state, "evidence_refs"):
        return None
    source = core.task_get(root, "capacity-continuation")["object"]
    if source["kind"] != "capacity-continuation":
        return None
    locator = Path(source["locator"])
    task_id = locator.parent.parent.name
    digest = locator.stem
    if _task_file(root, task_id, f"continuations/{_sha(digest)}.json").relative_to(root).as_posix() != source["locator"]:
        raise ValueError("invalid capacity continuation link")
    link = continuation_get(root, task_id, digest)
    if link["successor_task_id"] != state["task_id"] or link["predecessor"]["task_id"] != task_id:
        raise ValueError("capacity continuation link does not bind this successor")
    return link


def grouped_evidence(state: dict) -> tuple[list[dict], list[dict], list[dict]]:
    edges, judgments, latest = core._continuity_open(state)
    grouped: dict[str, dict] = {}
    for edge in edges:
        identifier = edge["observation_id"]
        entry = grouped.setdefault(identifier, {key: value for key, value in edge.items() if key != "requirement_ref"}
                                   | {"requirement_refs": []})
        if edge["requirement_ref"] is not None:
            entry["requirement_refs"].append(edge["requirement_ref"])
    observations = {item["id"]: item for item in state.get("evidence_continuity", {}).get("observations", [])}
    for group in grouped.values():
        observation = observations[group["observation_id"]]
        group["excerpt"] = observation["text"][:384]
        if isinstance(observation.get("claim"), dict):
            group["claim"] = observation["claim"]
        if not group["requirement_refs"]:
            group["classification"] = "unclassified"
            claimed = observation.get("claim", {}).get("requirement")
            if claimed is not None:
                group["submitted_requirement"] = claimed
    return list(grouped.values()), judgments, latest


def normalize_evidence_path(root: Path, locator: str, base_dir: str | None = None) -> str:
    """Normalize a selected locator, preserving line/column and explicit absolute paths."""
    if not isinstance(locator, str) or not locator.strip():
        raise ValueError("invalid evidence path")
    if base_dir is not None and (not isinstance(base_dir, str) or not base_dir.strip()):
        raise ValueError("invalid evidence base directory")
    path_text, suffix = locator, ""
    match = re.search(r"(?<=.):\d+(?::\d+)?$", locator)
    if match:
        path_text, suffix = locator[:match.start()], match.group()
    path = Path(path_text.replace("\\", os.sep))
    if path.is_absolute() or (ntpath.splitdrive(path_text)[0] and ntpath.isabs(path_text)):
        return locator
    if ntpath.splitdrive(path_text)[0]:
        raise ValueError("drive-relative evidence path needs an absolute locator or explicit base and relative filename")
    base = Path((base_dir or ".").replace("\\", os.sep))
    resolved = (root / base / path).resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix() + suffix
    except ValueError:
        return resolved.as_posix() + suffix


def normalize_sources(root: Path, body: dict, base_dir: str | None = None) -> dict:
    sources = body.get("sources")
    if not isinstance(sources, list):
        return body
    result = []
    for item in sources:
        if isinstance(item, dict) and item.get("kind") in {"local", "file", "check-file"}:
            item = dict(item)
            selected_base = item.pop("base_dir", base_dir)
            item["locator"] = normalize_evidence_path(root, item.get("locator"), selected_base)
        result.append(item)
    return {**body, "sources": result}


def normalize_observation(root: Path, original: dict, base_dir: str | None = None) -> dict:
    body = original.copy()
    base = body.pop("base_dir", base_dir)
    return normalize_sources(root, body, base)
