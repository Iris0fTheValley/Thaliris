"""Shared adapter transaction, checked ledger and evidence resolver contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
import json
import multiprocessing
from pathlib import Path
from threading import Event

import pytest

from thaliris import authority, core, errors


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    core.init(root)
    core.task_start(root, "Preserve evidence", None, None)
    store = authority.AuthorityStore(root, tmp_path / "anchors", protected_paths=(".context/config.json",))
    store.establish(core.task_state(root), {
        "execution_mode": "adaptive", "human_instruction": "Preserve evidence", "acceptance": "Exact bytes",
    }, adapter_fields={"native_digest": "ABSENT"})
    return store


def test_one_anchor_and_one_ledger_read_for_resolved_evidence(store, monkeypatch):
    state, anchor = core._state_path(store.root), store.path()
    native = store.root / "native"
    original = store.read()
    reads = {state: 0, anchor: 0}
    real_open = Path.open

    def counted(path, *args, **kwargs):
        if path in reads:
            reads[path] += 1
        return real_open(path, *args, **kwargs)

    def resolve(record):
        assert record == original
        record["contract"].clear()
        record.pop("native_digest")
        return {"native_digest": (native, "NATIVE_CHANGED")}

    monkeypatch.setattr(Path, "open", counted)
    with core.task_transaction(store.root):
        assert store.check_with_evidence(resolve) == original
        assert reads == {state: 1, anchor: 1}
        native.write_bytes(b"changed")
        with pytest.raises(ValueError, match="NATIVE_CHANGED"):
            store.check_with_evidence(resolve)


def test_resolver_only_runs_after_active_anchor_checks(store):
    path = core._state_path(store.root)
    raw = path.read_bytes()
    path.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="TASK_AUTHORITY_STATE_CHANGED"):
        store.check_with_evidence(lambda _: pytest.fail("tampered ledger"))
    path.write_bytes(raw)
    config = store.root / ".context/config.json"
    config.write_bytes(config.read_bytes() + b" ")
    with pytest.raises(ValueError, match="TASK_AUTHORITY_SECURITY_CHANGED"):
        store.check_with_evidence(lambda _: pytest.fail("tampered config"))
    path.unlink()
    store.checkpoint()
    assert store.check_with_evidence(lambda _: pytest.fail("retired authority")) is None
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="TASK_AUTHORITY_RETIRED_STATE_CHANGED"):
        store.check_with_evidence(lambda _: pytest.fail("retired authority"))


@pytest.mark.parametrize("name, error", [
    ("anchor", "TASK_AUTHORITY_CHANGED"),
    ("state", "TASK_AUTHORITY_STATE_CHANGED"),
    ("config", "TASK_AUTHORITY_SECURITY_CHANGED"),
])
def test_replacement_during_evidence_resolution_fails_closed(store, name, error):
    target = {"anchor": store.path(), "state": core._state_path(store.root),
              "config": store.root / ".context/config.json"}[name]
    replacement = target.read_bytes() + b" "

    def replace(_):
        core._atomic_write(target, replacement)
        return {}

    with core.task_transaction(store.root), pytest.raises(ValueError, match=error):
        store.check_with_evidence(replace)
    assert target.read_bytes() == replacement


def test_replacement_after_ledger_read_does_not_substitute_unchecked_bytes(store, monkeypatch):
    read = core.read_state_bytes
    path = core._state_path(store.root)
    replacement = path.read_bytes() + b" "

    def replace_after_read(target):
        raw = read(target)
        core._atomic_write(target, replacement)
        return raw

    monkeypatch.setattr(core, "read_state_bytes", replace_after_read)
    with pytest.raises(ValueError, match="TASK_AUTHORITY_STATE_CHANGED"):
        store.check()
    assert path.read_bytes() == replacement


def test_task_state_validates_without_git_and_never_caches(store, monkeypatch):
    path = core._state_path(store.root)
    original = core.task_show(store.root)["state"]
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **kw: pytest.fail("ran Git"))
    assert core.task_state(store.root) == original
    path.write_text(json.dumps({**original, "revision": 0}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid task state revision"):
        core.task_state(store.root)


def test_verification_uses_the_snapshot_that_passed_cas(store, monkeypatch):
    path = core._state_path(store.root)
    candidate = core.task_candidate_observation(store.root)
    reads = []
    real_open = Path.open

    def counted(target, *args, **kwargs):
        if target == path:
            reads.append(target)
        return real_open(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    core.task_record_verification(store.root, 1, "V1", "test", "PASS", "ok", observed_by="runner")
    assert reads == [path]
    stored = core.task_state(store.root)["verification_results"][0]
    assert stored["candidate_identity"] == candidate["candidate_identity"]
    assert stored["observed_at_revision"] == 1


def test_failed_or_unversioned_edit_cannot_publish(store, monkeypatch):
    root = store.root
    monkeypatch.setattr(core, "_write_state", lambda *args: pytest.fail("unexpected publication"))
    with core._edit_task(root, 1) as state:
        state["pending_results"].append("discarded")
    with pytest.raises(RuntimeError, match="interrupted"), core._edit_task(root, 1) as state:
        state["revision"] += 1
        raise RuntimeError("interrupted")
    with pytest.raises(ValueError, match="revision transition"), core._edit_task(root, 1) as state:
        state["revision"] += 2
    assert store.check() and core.task_state(root)["pending_results"] == []


def test_required_revision_cannot_be_omitted_by_continuity_callers(store):
    for operation in (core.task_evidence_register, core.task_judge):
        with pytest.raises(core.ThalirisError) as caught:
            operation(store.root, "controller", None, {})
        assert caught.value.code == errors.TASK_REVISION_CONFLICT
    assert store.check()


def test_nested_lock_is_root_specific_and_releases_on_failure(store, tmp_path, monkeypatch):
    real_lock = core._file_lock
    seen = []
    other = tmp_path / "other"
    other.mkdir()

    @contextmanager
    def traced(path):
        if path.name == "context.lock":
            seen.append(path.parents[1])
            assert seen == [store.root, other, store.root][:len(seen)]
        with real_lock(path):
            yield

    monkeypatch.setattr(core, "_file_lock", traced)
    with pytest.raises(RuntimeError):
        with core.task_transaction(store.root) as root:
            with core.task_transaction(root / ".." / root.name), core._lock(other):
                raise RuntimeError("adapter failed")
    with core._lock(store.root):
        assert seen == [store.root, other, store.root]


def test_other_thread_cannot_enter_between_write_and_checkpoint(store):
    attempting = Event()

    def contender():
        attempting.set()
        with core.task_transaction(store.root):
            assert store.check()
            return core.task_state(store.root)["revision"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        with core.task_transaction(store.root):
            assert store.check()
            core.task_update(store.root, "controller", 1, {"active_work": ["new"]})
            result = pool.submit(copy_context().run, contender)
            assert attempting.wait(10)
            with pytest.raises(TimeoutError):
                result.result(timeout=0.2)
            store.checkpoint()
        assert result.result(timeout=10) == 2


def _competing_process(root, pipe):
    pipe.send("ready")
    with core.task_transaction(root):
        pipe.send("entered")


@pytest.mark.parametrize("method", [m for m in ("spawn", "fork") if m in multiprocessing.get_all_start_methods()])
def test_process_cannot_inherit_transaction(tmp_path, method):
    ctx = multiprocessing.get_context(method)
    with core.task_transaction(tmp_path):
        receiver, sender = ctx.Pipe(duplex=False)
        child = ctx.Process(target=_competing_process, args=(tmp_path, sender))
        child.start()
        sender.close()
        assert receiver.poll(15) and receiver.recv() == "ready"
        assert not receiver.poll(0.2)
    child.join(15)
    assert child.exitcode == 0
    assert receiver.poll(1) and receiver.recv() == "entered"
    receiver.close()


def test_preparsed_inputs_keep_validation_and_revision_cas(store, monkeypatch):
    root = store.root
    registration = root / "register.json"
    registration.write_text(json.dumps({
        "requirements": [{"id": "R1", "workchain_ref": "chain"}],
        "handoffs": [{"id": "H1", "parent_handoff_id": None, "candidate": "C1",
                      "producer": "child", "requirement_refs": ["R1"]}],
    }), encoding="utf-8")
    with core.task_transaction(root):
        assert store.check()
        core.task_evidence_register(root, "controller", 1, str(registration))
        core.task_observe(root, "child", {
            "id": "O1", "candidate": "C1", "handoff_id": "H1", "requirement_refs": ["R1"],
            "text": "observation", "source_refs": ["S1"],
            "sources": [{"id": "S1", "kind": "test", "locator": "test.py", "summary": "read"}],
        })
        monkeypatch.setattr(core, "_read_input_text", lambda _: pytest.fail("read blocking input"))
        for revision, (command, payload) in enumerate([
            (core.task_update, {"active_work": ["review"]}),
            (core.task_judge, {"id": "J1", "candidate": "C1", "requirement_ref": "R1",
                               "observation_refs": ["O1"], "outcome": "unknown", "reasoning": "review pending"}),
            (core.task_promote, {"records": [{"id": "note", "path": ".agent-memory/example.md",
                                              "title": "Example", "text": "Example", "source_refs": []}]}),
        ], start=3):
            with pytest.raises(ValueError, match="control characters"):
                command(root, "controller", revision, {"field": "\x00"})
            with pytest.raises(core.ThalirisError) as exc:
                command(root, "controller", revision - 1, payload)
            assert exc.value.code == errors.TASK_REVISION_CONFLICT
            response = command(root, "controller", revision, payload)
            if command is core.task_promote:
                assert response["state_revision"] == core.task_state(root)["revision"] == revision
                assert (root / ".agent-memory/example.md").is_file()
            else:
                assert response["revision"] == core.task_state(root)["revision"] == revision + 1
        store.checkpoint()
        assert store.check()
