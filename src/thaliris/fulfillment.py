"""Thin index of Controller dispositions for specifically named one-time requests."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import core, recovery


DIRECTORY = "fulfillment"
_FIELDS = {"request_id", "case_id", "label", "criteria_version", "status", "asset_sha", "receipt_refs", "reopen_reason"}
_STATES = {"open", "partial", "satisfied", "reopened"}


def _path(root: Path, request_id: str, case_id: str) -> Path:
    pair = [core._bounded_label(request_id, "request id"), core._bounded_label(case_id, "case id")]
    key = hashlib.sha256(recovery.canonical_json(pair)).hexdigest()
    return core._safe_without_final_symlink(root, f"{core._CONTEXT_DIR}/{recovery.DIRECTORY}/{DIRECTORY}/{key}.json")


def _receipt_shape(ref: object) -> None:
    if not isinstance(ref, dict):
        raise ValueError("fulfillment receipt must be an object")
    if ref.get("kind") == "verification" and set(ref) == {"kind", "task_id", "object_id"}:
        recovery._task_id(ref["task_id"])
        core._bounded_label(ref["object_id"], "verification receipt id")
    elif ref.get("kind") in {"release", "adoption", "regression", "criteria"} and set(ref) == {"kind", "path", "sha256"}:
        if not core._relative_spelling(ref["path"]):
            raise ValueError("fulfillment receipt path must be repo-relative")
        recovery._sha(ref["sha256"])
    else:
        raise ValueError("invalid fulfillment receipt reference")


def _check_receipt(root: Path, ref: dict, *, regression: bool = False) -> None:
    if ref["kind"] == "verification":
        task = core.selected_task(root)
        try:
            core.select_task(root, ref["task_id"])
            found = core.task_get(root, ref["object_id"])
        finally:
            core.select_task(root, task)
        if found["object_type"] != "verification":
            raise ValueError("fulfillment receipt does not identify verification evidence")
        if regression and found["object"]["outcome"] != "FAIL":
            raise ValueError("a verification-based reopening requires a failed verification receipt")
    else:
        path = core._safe_without_final_symlink(root, ref["path"])
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != ref["sha256"]:
                raise ValueError("fulfillment receipt hash changed")


def _entry(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise ValueError("invalid fulfillment entry fields")
    for field in ("request_id", "case_id", "criteria_version"):
        core._bounded_label(value[field], field)
    if (not isinstance(value["label"], str) or not value["label"].strip() or len(value["label"]) > 200
            or value["label"].splitlines() != [value["label"]]):
        raise ValueError("fulfillment entry requires a single-line label")
    if value["status"] not in _STATES:
        raise ValueError("invalid fulfillment status")
    if value["asset_sha"] is not None:
        recovery._sha(value["asset_sha"])
    refs = value["receipt_refs"]
    if not isinstance(refs, list) or len(refs) > 16:
        raise ValueError("invalid fulfillment receipt list")
    for ref in refs:
        _receipt_shape(ref)
    if value["status"] == "satisfied" and (value["asset_sha"] is None or not any(ref["kind"] in {"verification", "release", "adoption"} for ref in refs)):
        raise ValueError("satisfied fulfillment requires an asset digest and verification, release or adoption receipt")
    reason = value["reopen_reason"]
    if reason is not None:
        if not isinstance(reason, dict) or set(reason) != {"kind", "summary", "evidence_ref"}:
            raise ValueError("reopen_reason requires kind, summary and evidence_ref")
        if reason["kind"] not in {"regression", "new_criteria"} or not isinstance(reason["summary"], str) or not reason["summary"].strip() or len(reason["summary"]) > 1024:
            raise ValueError("reopen_reason requires a specific regression or new criteria description")
        _receipt_shape(reason["evidence_ref"])
        allowed = {"criteria"} if reason["kind"] == "new_criteria" else {"regression", "verification"}
        if reason["evidence_ref"]["kind"] not in allowed:
            raise ValueError("reopen_reason evidence does not match its kind")
    if value["status"] == "reopened" and reason is None:
        raise ValueError("reopened fulfillment requires a substantive reason and evidence")
    return value


def _read(path: Path) -> dict:
    raw = path.read_bytes()
    entry = _entry(json.loads(raw))
    return {**entry, "entry_sha256": hashlib.sha256(raw).hexdigest()}


def get(root: Path, request_id: str, case_id: str) -> dict | None:
    path = _path(root, request_id, case_id)
    if not path.exists():
        return None
    result = _read(path)
    if (result["request_id"], result["case_id"]) != (request_id, case_id):
        raise ValueError("fulfillment identity mismatch")
    return result


def entries(root: Path) -> list[dict]:
    directory = core._safe_without_final_symlink(root, f"{core._CONTEXT_DIR}/{recovery.DIRECTORY}/{DIRECTORY}")
    if not directory.exists():
        return []
    output = []
    for path in directory.iterdir():
        if re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
            if path.is_symlink():
                raise ValueError("fulfillment entry is a symlink")
            row = _read(path)
            if path != _path(root, row["request_id"], row["case_id"]):
                raise ValueError("fulfillment identity mismatch")
            output.append(row)
    return sorted(output, key=lambda item: (item["request_id"], item["case_id"]))


def record(root: Path, value: dict, expected_sha256: str | None) -> dict:
    """Record one exact Controller disposition. Caller owns authority and lock."""
    item = _entry(value)
    request, case = item["request_id"], item["case_id"]
    prior = get(root, request, case)
    if (prior or {}).get("entry_sha256") != expected_sha256:
        raise ValueError("fulfillment entry changed; read the exact request and case before writing")
    previous = {key: prior[key] for key in _FIELDS} if prior else None
    if previous == item:
        return prior
    reason = item["reopen_reason"]
    if item["status"] == "reopened":
        if prior is None or prior["status"] != "satisfied":
            raise ValueError("only a satisfied entry can be reopened")
        changed_version = prior["criteria_version"] != item["criteria_version"]
        if changed_version != (reason["kind"] == "new_criteria") or item["asset_sha"] != prior["asset_sha"]:
            raise ValueError("reopening must preserve the fulfilled asset; only new criteria changes its criteria version")
        if reason == prior["reopen_reason"] or reason["evidence_ref"] in prior["receipt_refs"]:
            raise ValueError("reopening requires new evidence")
        _check_receipt(root, reason["evidence_ref"], regression=reason["kind"] == "regression")
    elif prior is None:
        if reason is not None:
            raise ValueError("an initial fulfillment entry cannot carry a reopen reason")
    else:
        permitted = {"open": {"open", "partial", "satisfied"}, "partial": {"partial", "satisfied"}, "reopened": {"partial", "satisfied"}}
        if (item["status"] not in permitted.get(prior["status"], set())
                or item["criteria_version"] != prior["criteria_version"] or reason != prior["reopen_reason"]):
            raise ValueError("fulfilled request is unchanged until an explicit, evidenced reopening")
    for ref in item["receipt_refs"]:
        if prior is None or ref not in prior["receipt_refs"]:
            _check_receipt(root, ref)
    raw = recovery.canonical_json(item)
    core._atomic_write(_path(root, request, case), raw)
    return {**item, "entry_sha256": hashlib.sha256(raw).hexdigest()}
