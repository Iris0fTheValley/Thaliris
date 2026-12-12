"""Routing prose overflows into retrievable records. Surface overflow yields no snapshot."""
from __future__ import annotations

import json
import subprocess

import pytest

from thaliris import core


def test_start_spills_only_the_largest_prose_and_preserves_reservation(tmp_path):
    reservation = " \t" + json.dumps({"child_id": "x" * 3500})
    proposal = json.dumps({"proposal_id": "p" * 1700})
    prose = '检查 "结果"\n\t' * 200
    payload = tmp_path / "start.json"
    payload.write_text(json.dumps({
        "active_work": [reservation],
        "pending_results": ["first", prose, proposal, "last"],
        "records": [{"id": "routing.r1.p1", "kind": "note", "text": "existing"}],
    }), encoding="utf-8")
    core.task_start(tmp_path, "overflow", None, str(payload), actor="controller")
    state = core._load_state(tmp_path)
    assert core._routing_size(state) <= 8192
    assert state["active_work"] == [reservation]
    reference = state["pending_results"][1]
    assert reference.startswith("record:") and reference != "record:routing.r1.p1"
    assert state["pending_results"] == ["first", reference, proposal, "last"]
    assert len(state["records"]) == 2
    saved = core.task_get(tmp_path, reference.removeprefix("record:"))["object"]
    assert saved["text"] == prose and saved["kind"] == "routing"
    assert saved["producer"] == "controller" and saved["revision"] == 1
    assert core.task_get(tmp_path, "routing.r1.p1")["object"]["text"] == "existing"


def test_update_preserves_unsupplied_fields_and_retrieves_max_record(tmp_path):
    core.task_start(tmp_path, "overflow", None, None)
    original = ["p" * 4096]
    core.task_update(tmp_path, "controller", 1, {"pending_results": original})
    prose = ["z" * 16384, "a" * 4080]
    ack = core.task_update(tmp_path, "controller", 2, {"active_work": prose})
    assert ack["revision"] == 3 and ack["changed"] == ["active_work", "records"]
    state = core._load_state(tmp_path)
    assert state["pending_results"] == original and core._routing_size(state) <= 8192
    refs = state["active_work"]
    assert len(refs) == 2 and all(value.startswith("record:") for value in refs)
    core.task_update(tmp_path, "controller", 3, {"active_work": []})
    assert [core.task_get(tmp_path, ref[7:])["object"]["text"] for ref in refs] == prose


def test_exact_routing_budget_needs_no_record_and_stored_overflow_is_never_repaired(tmp_path):
    core.task_start(tmp_path, "overflow", None, None)
    route = {"active_work": ["a" * 4096], "pending_results": [""]}
    route["pending_results"][0] = "b" * (8192 - core._routing_size(route))
    assert core._routing_size(route) == 8192
    core.task_update(tmp_path, "controller", 1, route)
    state = core._load_state(tmp_path)
    assert not state["records"]
    state["pending_results"][0] += "x"
    with pytest.raises(core.ThalirisError) as caught:
        core._validate_state(tmp_path, state)
    assert caught.value.details["count"] == 8193 and not state["records"]


def test_new_id_cannot_retarget_an_existing_reference_or_a_source(tmp_path):
    core.task_start(tmp_path, "overflow", None, None)
    explicit = "record:routing.r2.a1"
    source = {"id": "routing.r2.a1.2", "kind": "file", "locator": "note", "summary": "source"}
    core.task_update(tmp_path, "controller", 1, {
        "active_work": [explicit, "x" * 4097], "evidence_refs": [source]})
    state = core._load_state(tmp_path)
    first, second = state["active_work"]
    assert first == explicit and first != second
    assert core.task_get(tmp_path, second[7:])["object"]["text"] == "x" * 4097
    assert core.task_get(tmp_path, source["id"])["object"] == source


def test_irreducible_mixed_payload_and_failed_record_write_are_atomic(tmp_path):
    core.task_start(tmp_path, "overflow", None, None)
    path = core._state_path(tmp_path)
    before = path.read_bytes()
    items = ["Archived reservation: " + "r" * 3000, "Controller close decision: " + "d" * 3000,
             json.dumps({"proposal_id": "p" * 3000}), "some prose" * 300]
    with pytest.raises(core.ThalirisError) as caught:
        core.task_update(tmp_path, "controller", 1, {"pending_results": items})
    assert caught.value.details["field"] == "active_work+pending_results"
    assert path.read_bytes() == before
    full = [{"id": f"existing{i}", "kind": "note", "text": "z" * 16000} for i in range(32)]
    with pytest.raises(core.ThalirisError) as caught:
        core.task_update(tmp_path, "controller", 1, {"records": full, "active_work": ["a" * 16384]})
    assert caught.value.details["field"] == "state_file"
    assert path.read_bytes() == before


def test_surface_limits_precede_hashing_and_never_publish_a_prefix(tmp_path, monkeypatch):
    for name in ("first", "second"):
        (tmp_path / name).write_bytes(b"1234")
    raw = b"?? first\0?? second\0"
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, raw))
    monkeypatch.setattr(core, "_surface_file_digest", lambda *args: pytest.fail("unexpected prefix hash"))
    monkeypatch.setattr(core, "SURFACE_MAX_ENTRIES", 1)
    assert core._surface_snapshot(tmp_path) == "UNAVAILABLE"
    monkeypatch.setattr(core, "SURFACE_MAX_ENTRIES", 2)
    monkeypatch.setattr(core, "SURFACE_MAX_TOTAL_FILE_BYTES", 7)
    assert core._surface_delta(tmp_path, []) == {
        "status": "UNAVAILABLE", "before": [], "after": "UNAVAILABLE", "paths": None}


@pytest.mark.parametrize("raw", [b"?? first\0?? truncated", b"R  dest\0", b" C dest\0\0", b"?? first\0\0"])
def test_incomplete_porcelain_is_unavailable(tmp_path, monkeypatch, raw):
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, raw))
    assert core._surface_snapshot(tmp_path) == "UNAVAILABLE"


def test_rename_and_copy_each_count_once_at_the_surface_limit(tmp_path, monkeypatch):
    raw = b"R  dest\0src\0 C copy\0other\0"
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, raw))
    monkeypatch.setattr(core, "SURFACE_MAX_ENTRIES", 2)
    assert [item["path"] for item in core._surface_snapshot(tmp_path)] == ["copy", "dest"]
