"""Run with python -I -B benchmarks/state_cost.py from a Core checkout."""

import argparse
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from math import ceil
import os
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from thaliris import core


def compare(samples, cases):
    """Rotate first position, exclude one warmup, report nearest-rank p95."""
    names = list(cases)
    times = {name: [] for name in names}
    for i in range(samples + 1):
        answers = []
        for name in names:
            start = perf_counter_ns()
            answer = cases[name]()
            elapsed = perf_counter_ns() - start
            if i:
                times[name].append(elapsed / 1e6)
            answers.append(answer)
        if any(value != answers[0] for value in answers[1:]):
            raise RuntimeError(f"unequal answers from {names}")
        names = names[1:] + names[:1]
    baseline = median(next(iter(times.values())))
    return {name: {"median_ms": round(median(values), 4),
                   "p95_ms": round(sorted(values)[ceil(samples * .95) - 1], 4),
                   "median_ratio": round(baseline / median(values), 2)}
            for name, values in times.items()}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=REPO)


def fixture(root, samples):
    # Use an existing index without refreshing it. No init, checkout or worktree registration.
    if any(os.getenv(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        raise RuntimeError("run outside a Git environment override")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    head = git("rev-parse", "HEAD").decode().strip()
    if git("diff", "--cached", "--name-only", head):
        raise RuntimeError("benchmark requires an index matching HEAD")
    with ZipFile(BytesIO(git("archive", "--format=zip", head))) as archive:
        archive.extractall(root)
    os.environ.update(GIT_DIR=git("rev-parse", "--absolute-git-dir").decode().strip(),
                      GIT_WORK_TREE=str(root), GIT_CONFIG_COUNT="2",
                      GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0="false",
                      GIT_CONFIG_KEY_1="core.untrackedCache", GIT_CONFIG_VALUE_1="false")
    state = core._blank_state(root, "isolated benchmark", None)
    baseline = state["task_surface_baseline"]
    if baseline == "UNAVAILABLE" or state["task_base_head"] != head:
        raise RuntimeError("could not establish archive surface")
    core.select_task(root, state["task_id"])
    path = core._state_path(root)
    core._atomic_write(path, core._state_payload(root, state))
    print(json.dumps(dict(head=head, core_sha256=sha256(Path(core.__file__).read_bytes()).hexdigest(),
                          samples=samples, python=sys.version.split()[0], git=git("--version").decode().strip(),
                          sqlite=sqlite3.sqlite_version, platform=sys.platform, baseline=len(baseline),
                          ledger_bytes=path.stat().st_size)))
    return path, state


def reads(root, path, state, samples):
    # The new ledger itself is normally untracked. Count only additional files in the label.
    initial = core.task_show(root)["task_surface_delta"]["paths"]
    if initial not in ([], [path.relative_to(root).as_posix()]):
        raise RuntimeError("unexpected initial Git delta")
    expected = set(initial)
    previous = 0
    base = state["task_surface_baseline"]
    available = core.SURFACE_MAX_TOTAL_FILE_BYTES - path.stat().st_size
    available -= sum((root / row["path"]).stat().st_size for row in base if row["state"] == "FILE")
    limit = min(core.SURFACE_MAX_ENTRIES - len(initial) - len(base), available // 32768)
    if limit <= 64:
        raise RuntimeError("archive leaves too little surface capacity")
    for count in (0, 64, limit):
        for index in range(previous, count):
            name = f"bench-{index:04d}.txt"
            (root / name).write_bytes(b"x" * 32768)
            expected.add(name)
        previous = count
        delta = core.task_show(root)["task_surface_delta"]
        if delta["status"] != "AVAILABLE" or sorted(expected) != delta["paths"]:
            raise RuntimeError("Git surface differs from fixture")
        with patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")):
            if core.task_state(root) != state:
                raise RuntimeError("ledger differs from fixture")
        result = compare(samples, {"show": lambda: core.task_show(root)["state"],
                                   "state": lambda: core.task_state(root)})
        print(json.dumps(dict(files=count, changed=len(expected), **result)), flush=True)


WORKER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from thaliris import core
root = Path(sys.argv[2])
core.select_task(root, sys.argv[3])
for request in sys.stdin.buffer:
    state = core.task_state(root)
    print(state["task_id"], state["revision"], flush=True)
"""


def processes(root, state, samples):
    command = [sys.executable, "-I", "-B", "-c", WORKER, str(REPO / "src"), str(root), state["task_id"]]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
        def request():
            worker.stdin.write(b"read\n")
            worker.stdin.flush()
            return worker.stdout.readline().strip()

        try:
            if request() != f"{state['task_id']} {state['revision']}".encode():
                raise RuntimeError("worker read the wrong state")
            result = compare(samples, {"fresh": lambda: subprocess.check_output(command, input=b"read\n").strip(),
                                       "reused": request})
        finally:
            worker.stdin.close()
    if worker.returncode:
        raise RuntimeError("worker failed to exit cleanly")
    return result


def storage(folder, payload, samples):
    # One writer. Same blob read, parse, revision change, serialization and write on each path.
    def advance(raw):
        state = json.loads(raw)
        state["revision"] += 1
        return core._serialize_state(state)

    file = folder / "ledger.json"
    core._atomic_write(file, payload)

    def replace():
        updated = advance(file.read_bytes())
        core._atomic_write(file, updated)
        return updated

    def connect(name):
        db = sqlite3.connect(folder / name)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def transaction(db):
        with db:
            db.execute("BEGIN IMMEDIATE")
            updated = advance(db.execute("SELECT payload FROM ledger").fetchone()[0])
            db.execute("UPDATE ledger SET payload=?", (updated,))
        return updated

    def reopen():
        with closing(connect("reopen.db")) as db:
            return transaction(db)

    for name in ("reopen.db", "reuse.db"):
        with closing(connect(name)) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise RuntimeError("WAL unavailable")
            db.execute("CREATE TABLE ledger(payload BLOB)")
            db.execute("INSERT INTO ledger VALUES (?)", (payload,))
            db.commit()
    with closing(connect("reuse.db")) as db:
        result = compare(samples, {"json": replace, "wal_reopen": reopen, "wal_reuse": lambda: transaction(db)})
    for name in ("reopen.db", "reuse.db"):
        with closing(connect(name)) as db:
            if db.execute("SELECT payload FROM ledger").fetchone()[0] != file.read_bytes():
                raise RuntimeError("stored payloads differ")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=31)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    with TemporaryDirectory() as tmp, patch.dict(os.environ):
        folder = Path(tmp).resolve()
        root = folder / "tree"
        root.mkdir()
        path, state = fixture(root, args.samples)
        reads(root, path, state, args.samples)
        print(json.dumps(processes(root, state, args.samples)))
        for records in (0, 16):
            target = folder / str(records)
            target.mkdir()
            data = dict(state, records=[dict(id=f"r{i}", kind="note", text="x" * 16384, revision=1,
                                             producer="bench", status="RECORDED", source_refs=[], supersedes=[])
                                        for i in range(records)])
            payload = core._state_payload(root, data)
            print(json.dumps(dict(blob_bytes=len(payload), **storage(target, payload, args.samples))))


if __name__ == "__main__":
    main()
