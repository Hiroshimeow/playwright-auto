"""Manifest validation must not resolve the filesystem once per hop."""
import copy
import pathlib
import sys

import pytest

from test_cdpa_worker import setup_task


def _manifest_with_hops(tmp_path, count):
    _config, store, created, _worker = setup_task(tmp_path)
    path = created["manifest_path"]
    state = store.load(path)
    first = state["hops"][0]
    hops = []
    for hop_id in range(1, count + 1):
        hop = copy.deepcopy(first)
        hop["hop_id"] = hop_id
        hop["request_id"] = f"{state['task_id']}-hop{hop_id}"
        hops.append(hop)
    state["hops"] = hops
    return store, path, state


def _count_resolves(monkeypatch, store, path, state):
    calls = []
    original = pathlib.Path.resolve

    def counting(self, *args, **kwargs):
        calls.append(str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "resolve", counting)
    error = store._manifest_value_error(path, state)
    monkeypatch.setattr(pathlib.Path, "resolve", original)
    return error, len(calls)


def test_manifest_validation_resolve_count_is_independent_of_hop_count(tmp_path, monkeypatch):
    counts = {}
    for hops in (2, 200):
        (tmp_path / f"h{hops}").mkdir()
        store, path, state = _manifest_with_hops(tmp_path / f"h{hops}", hops)
        error, counts[hops] = _count_resolves(monkeypatch, store, path, state)
        assert error is None
    print("resolve counts", counts)
    assert counts[200] == counts[2]
    assert counts[200] <= 10


def test_hop_ledger_path_lexically_different_but_same_file_is_accepted(tmp_path):
    store, path, state = _manifest_with_hops(tmp_path, 3)
    ledger = state["hops"][1]["ledger_path"]
    variants = [ledger.replace("\\", "/")]
    if sys.platform == "win32":
        variants.append(ledger[0].swapcase() + ledger[1:])
        variants.append(ledger.upper())
    for variant in variants:
        mutated = copy.deepcopy(state)
        mutated["hops"][1]["ledger_path"] = variant
        assert store._manifest_value_error(path, mutated) is None, variant


def test_hop_ledger_path_to_a_different_file_is_rejected(tmp_path):
    store, path, state = _manifest_with_hops(tmp_path, 3)
    state["hops"][1]["ledger_path"] = str(tmp_path / "other" / "requests.json")
    assert store._manifest_value_error(path, state) == "hop 2 ledger_path is inconsistent"
    state["hops"][1]["ledger_path"] = ""
    assert store._manifest_value_error(path, state) == "hop 2 ledger_path is inconsistent"
