from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading

import pytest

from playwright_auto import cdpa_store
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_store import TaskStore

from test_cdpa_core import write_config


@pytest.fixture
def store(tmp_path):
    return TaskStore(load_cdpa_config(write_config(tmp_path), repository_root=tmp_path))


def test_fresh_admission_does_not_read_or_validate_loaded_manifests(store, monkeypatch):
    anchor = store.create_task("anchor", requested_team="history", task_id="seed-task")
    seed = json.dumps(anchor)
    catalog = store._load_catalog_unlocked(reconcile=False)
    for index in range(305):
        state = json.loads(seed.replace("seed-task", f"history-{index}"))
        path = Path(state["manifest_path"])
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(state), encoding="utf-8")
        catalog["entries"][store._catalog_key(path)] = store._catalog_entry(state)
    store._write_catalog_unlocked(catalog)
    loaded, errors = store.discover_with_errors()
    assert len(loaded) == 306 and not errors

    reads = []
    validations = []
    read = cdpa_store.read_shared_text
    validate = store._memoized_manifest_error

    def track_read(path, **kwargs):
        if Path(path).parent != store.root and Path(path).is_relative_to(store.root):
            reads.append(path)
        return read(path, **kwargs)

    def track_validation(path, *args, **kwargs):
        validations.append(path)
        return validate(path, *args, **kwargs)

    monkeypatch.setattr(cdpa_store, "read_shared_text", track_read)
    monkeypatch.setattr(store, "_memoized_manifest_error", track_validation)
    created = store.create_task("new request", task_id="new-request")

    assert created["status"] == "INBOX"
    assert reads == []
    assert validations == []


def test_fresh_admission_rejects_existing_preallocated_identity(store):
    store.create_task("first", requested_team="alpha", task_id="same-task")
    with pytest.raises(ValueError, match="task_id is already cataloged"):
        store.create_task("second", requested_team="beta", task_id="same-task")


@pytest.mark.parametrize("corrupt", [False, True])
def test_fresh_admission_rejects_missing_or_invalid_dependency(store, corrupt):
    if corrupt:
        parent = store.create_task("parent", requested_team="alpha", task_id="parent")
        Path(parent["manifest_path"]).write_text("{}", encoding="utf-8")
    else:
        store.create_task("unrelated", requested_team="alpha", task_id="unrelated")
    with pytest.raises(ValueError, match="missing dependency.*parent"):
        store.create_task("child", task_id="child", depends_on_task_ids=["parent"])
    assert store.load_task_id("child") is None


def test_fresh_admission_serializes_same_path_across_stores(store):
    second_store = TaskStore(store.config)
    def create(owner):
        return owner.create_task("same request", requested_team="alpha", task_id="same-task")

    start = threading.Barrier(2)

    def contender(owner):
        start.wait(5)
        return create(owner)

    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [threads.submit(contender, owner) for owner in (store, second_store)]
        failures = [future.exception(timeout=10) for future in futures]
    assert failures.count(None) == 1
    error = next(error for error in failures if error is not None)
    assert isinstance(error, ValueError) and "already cataloged" in str(error)
    assert len(store.discover()) == 1


@pytest.mark.parametrize("unknown", ["missing-catalog", "corrupt-record", "uncataloged"])
def test_fresh_admission_falls_back_to_discovery(store, monkeypatch, unknown):
    anchor = store.create_task("anchor", requested_team="alpha", task_id="anchor")
    catalog = store._load_catalog_unlocked(reconcile=False)
    if unknown == "missing-catalog":
        store.catalog_path.unlink()
    elif unknown == "corrupt-record":
        key = store._catalog_key(anchor["manifest_path"])
        catalog["entries"][key]["updated_at"] = None
        store._write_catalog_unlocked(catalog)
    else:
        state = json.loads(json.dumps(anchor).replace("anchor", "unregistered"))
        path = Path(state["manifest_path"])
        path.parent.mkdir()
        path.write_text(json.dumps(state), encoding="utf-8")

    discover = store._discover_with_catalog_unlocked
    calls = []

    def track_discovery(catalog):
        calls.append(True)
        return discover(catalog)

    monkeypatch.setattr(store, "_discover_with_catalog_unlocked", track_discovery)
    store.create_task("other", task_id="other")
    assert calls == [True]


@pytest.mark.parametrize(
    ("envelope", "error", "message"),
    [
        ("{", json.JSONDecodeError, "Expecting property name"),
        ('{"version":-1,"entries":{}}', ValueError, "unsupported CDPA catalog version"),
    ],
)
def test_fresh_admission_rejects_unreadable_catalog_envelope(store, envelope, error, message):
    anchor = store.create_task("anchor", requested_team="alpha", task_id="anchor")
    manifests, errors = store.discover_with_errors()
    assert [manifest["task_id"] for manifest in manifests] == [anchor["task_id"]]
    assert not errors

    store.catalog_path.write_text(envelope, encoding="utf-8")
    with pytest.raises(error, match=message):
        store.create_task("new request", requested_team="beta", task_id="new-task")

    assert not list(store.root.glob("*/new-task/*.json"))
    assert store.catalog_path.read_text(encoding="utf-8") == envelope
