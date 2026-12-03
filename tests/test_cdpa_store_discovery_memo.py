"""TaskStore discovery reuses validated manifests by file identity and never serves stale content.

Memo design under test: the memo key is the resolved manifest path; the value is the parsed
content plus its context-free validation, valid only while (st_ino, st_size, st_mtime_ns,
st_ctime_ns) is unchanged. Catalog and sibling-uniqueness checks are context-dependent and are
re-run on every use, never memoized with the file content.
"""
import copy
import json
import os
from pathlib import Path

import pytest

from playwright_auto import cdpa_store
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_store import TaskStore, slugify

from test_cdpa_worker import write_config


def _store(tmp_path):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    return config, TaskStore(config)


def _create(store, index, hops=3):
    state = store.create_task(
        f"Implement exact production behavior {index}",
        requested_team=f"team{index}",
        task_id=f"task-{index}",
    )
    path = Path(state["manifest_path"])
    state = store.load(path)
    first = state["hops"][0]
    state["hops"] = []
    for hop_id in range(1, hops + 1):
        hop = copy.deepcopy(first)
        hop["hop_id"] = hop_id
        hop["request_id"] = f"{state['task_id']}-hop{hop_id}"
        state["hops"].append(hop)
    store.save(path, state)
    return path


def _by_id(tasks):
    return {task["task_id"]: task for task in tasks}


def _count_reads(monkeypatch):
    calls = []
    original = cdpa_store.read_shared_text

    def counting(path, *args, **kwargs):
        calls.append(str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(cdpa_store, "read_shared_text", counting)
    return calls


def test_unchanged_discovery_does_not_reread_manifests(tmp_path, monkeypatch):
    _config, store = _store(tmp_path)
    count = 30
    for index in range(count):
        _create(store, index)
    assert len(store.discover()) == count  # warm
    calls = _count_reads(monkeypatch)
    again = store.discover()
    print("manifest reads during second discover for", count, "tasks:", len(calls))
    assert len(again) == count
    assert len(calls) <= 3  # constant, independent of the number of manifests


def test_store_save_is_visible_to_next_discover(tmp_path):
    _config, store = _store(tmp_path)
    path = _create(store, 1)
    assert _by_id(store.discover())["task-1"]["status"] != "PAUSED"
    state = store.load(path)
    state["status"] = "PAUSED"
    store.save(path, state)
    assert _by_id(store.discover())["task-1"]["status"] == "PAUSED"


def test_external_rewrite_with_different_size_is_visible(tmp_path):
    _config, store = _store(tmp_path)
    path = _create(store, 1)
    store.discover()
    value = json.loads(path.read_text(encoding="utf-8"))
    value["status"] = "BLOCKED"
    value["task_goal_note"] = "x" * 50  # changes size too
    path.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    assert _by_id(store.discover())["task-1"]["status"] == "BLOCKED"


def test_external_same_size_rewrite_with_new_mtime_is_visible(tmp_path):
    _config, store = _store(tmp_path)
    path = _create(store, 1)
    value = json.loads(path.read_text(encoding="utf-8"))
    value["status"] = "RUNNING"
    path.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    assert _by_id(store.discover())["task-1"]["status"] == "RUNNING"
    before = path.stat()
    data = path.read_bytes()
    changed = data.replace(b'"status": "RUNNING"', b'"status": "BLOCKED"', 1)
    assert changed != data and len(changed) == len(data)
    path.write_bytes(changed)
    assert path.stat().st_size == before.st_size
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))
    assert _by_id(store.discover())["task-1"]["status"] == "BLOCKED"


def test_invalid_transition_removes_then_restores_manifest(tmp_path):
    _config, store = _store(tmp_path)
    path = _create(store, 1)
    good = path.read_text(encoding="utf-8")
    assert "task-1" in _by_id(store.discover())
    value = json.loads(good)
    value["team"] = "someone-else"
    path.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    assert "task-1" not in _by_id(store.discover())
    _tasks, errors = store.discover_with_errors()
    assert any(str(path) == error["manifest_path"] for error in errors)
    path.write_text(good, encoding="utf-8")
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 7_000_000_000))
    assert "task-1" in _by_id(store.discover())


def _write_valid_sibling(store, path):
    state = json.loads(path.read_text(encoding="utf-8"))
    state["task_text"] = "A different sibling manifest text"
    state["task_slug"] = slugify(state["task_text"])
    sibling = path.parent / f"{state['task_slug']}.json"
    state["manifest_path"] = str(sibling)
    sibling.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    assert store._manifest_value_error(sibling, state, require_unique=False) is None
    return sibling


def test_sibling_uniqueness_is_rechecked_when_only_the_sibling_changes(tmp_path):
    config, store = _store(tmp_path)
    path = _create(store, 1)
    other = _create(store, 2)
    assert set(_by_id(store.discover())) == {"task-1", "task-2"}  # warm memo for path
    sibling = _write_valid_sibling(store, path)

    ids = set(_by_id(store.discover()))
    oracle = set(_by_id(TaskStore(config).discover()))  # fresh store: empty memo
    assert ids == oracle == {"task-2"}  # both siblings rejected; unrelated task unaffected
    assert other.exists()

    sibling.unlink()
    assert set(_by_id(store.discover())) == {"task-1", "task-2"}


def test_catalog_mismatch_is_still_rejected_with_a_warm_memo(tmp_path):
    _config, store = _store(tmp_path)
    path = _create(store, 1)
    store.discover()  # warm: content-only validation is memoized
    key = store._catalog_key(path)
    entry = dict(store._load_catalog_unlocked(reconcile=False)["entries"][key])
    assert store._is_primary_manifest(path, catalog_key=key, catalog_entry=entry)
    stale = dict(entry, status="DONE")
    assert not store._is_primary_manifest(path, catalog_key=key, catalog_entry=stale)
    assert not store._is_primary_manifest(path, catalog_key="other/task-1/x.json", catalog_entry=entry)
    assert store._is_primary_manifest(path, catalog_key=key, catalog_entry=entry)


def test_discover_returns_isolated_copies(tmp_path):
    _config, store = _store(tmp_path)
    _create(store, 1)
    first = store.discover()
    first[0]["status"] = "MUTATED"
    first[0]["hops"][0]["state"] = "MUTATED"
    first[0]["hops"].clear()
    second = store.discover()
    assert second[0]["status"] != "MUTATED"
    assert len(second[0]["hops"]) == 3
    assert second[0]["hops"][0]["state"] != "MUTATED"
    assert second[0] is not first[0]


def test_discover_waits_for_a_writer_holding_the_manifest_lock(tmp_path):
    """An installed-but-rolled-back state must never be served while the writer holds the lock."""
    import threading

    from playwright_auto.file_lock import atomic_replace, exclusive_file_lock

    _config, store = _store(tmp_path)
    path = _create(store, 1)
    committed = path.read_text(encoding="utf-8")
    assert _by_id(store.discover())["task-1"]["status"] != "BLOCKED"  # warm memo
    uncommitted = json.loads(committed)
    uncommitted["status"] = "BLOCKED"
    installed = threading.Event()
    release = threading.Event()

    def writer():
        with exclusive_file_lock(store._lock_path(path)):
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(uncommitted, indent=2, sort_keys=True), encoding="utf-8")
            atomic_replace(temporary, path)
            installed.set()
            release.wait(10)
            temporary.write_text(committed, encoding="utf-8")
            atomic_replace(temporary, path)

    thread = threading.Thread(target=writer)
    thread.start()
    assert installed.wait(10)
    result = {}
    reader = threading.Thread(target=lambda: result.update(_by_id(store.discover())))
    reader.start()
    reader.join(0.5)  # the reader must still be waiting on the writer's lock
    release.set()
    reader.join(10)
    thread.join(10)
    assert result["task-1"]["status"] != "BLOCKED"
