"""Offline regression tests: HTTP CDP readiness is not renderer readiness."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from playwright_auto.file_lock import exclusive_file_lock

spec = importlib.util.spec_from_file_location(
    "muse_browser_recovery_timeouts",
    Path(__file__).resolve().parents[1] / "workflows/job_search/muse_browser_recovery.py",
)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


def test_real_attach_has_renderer_budget_and_outer_bound(monkeypatch):
    def run(command, **kwargs):
        assert "connect_over_cdp" in command[2]
        assert "timeout=30000" in command[2]
        assert kwargs["timeout"] == 40
        assert kwargs["encoding"] == "utf-8"
        return SimpleNamespace(returncode=0, stdout="ATTACHED 1\n", stderr="")

    monkeypatch.setattr(recovery.subprocess, "run", run)
    assert recovery.playwright_probe(9202) == {
        "ok": True, "evidence": "ATTACHED 1\n"}


def test_attach_timeout_still_fails_closed(monkeypatch):
    def run(*args, **kwargs):
        raise recovery.subprocess.TimeoutExpired("python", 40)

    monkeypatch.setattr(recovery.subprocess, "run", run)
    monkeypatch.setattr(recovery, "probe", lambda *a, **kw: {
        "cdp": True, "state": "HEALTHY"})
    result = recovery.deep_probe(9212)
    assert result["state"] == "PLAYWRIGHT_ATTACH_FAILED"
    assert result["playwright"]["ok"] is False


def test_snapshot_allows_slow_renderer_without_mutation(monkeypatch, tmp_path):
    calls = []

    class FakeCDP:
        def __init__(self, url, timeout):
            assert timeout == 30

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            calls.append(method)
            assert method == "Runtime.evaluate"
            assert params["expression"] == recovery.DRAFT_JS
            return {"result": {"value": {
                "draft_fields": [{"tag": "TEXTAREA", "text": "unsent"}],
                "pending_uploads": 0, "temporary": False}}}

    monkeypatch.setattr(recovery, "CDP", FakeCDP)
    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(recovery, "http_json", lambda url:
        {} if url.endswith("version") else [{
            "type": "page", "url": "https://chatgpt.com/c/preserved",
            "title": "Preserved", "webSocketDebuggerUrl": "ws://127.0.0.1/tab"}])
    backup, saved = recovery.snapshot(9202, "offline-test")
    assert calls == ["Runtime.evaluate"]
    assert saved["tabs"][0]["draft_fields"][0]["text"] == "unsent"
    assert json.loads(backup.read_text(encoding="utf-8")) == saved


def test_restart_owner_guard_uses_projected_endpoint_ids(monkeypatch):
    endpoint = recovery.CONFIG[9202]["endpoint_id"]
    other = recovery.CONFIG[9212]["endpoint_id"]
    rows = [
        {"task_id": "running", "team": "a", "status": "RUNNING", "browser_endpoint_ids": [endpoint]},
        {"task_id": "blocked", "team": "b", "status": "BLOCKED", "browser_endpoint_ids": [endpoint]},
        {"task_id": "paused", "team": "c", "status": "PAUSED", "browser_endpoint_ids": [endpoint]},
        {"task_id": "queued", "team": "d", "status": "WAITING", "requested_browser_endpoint_id": endpoint},
        {"task_id": "other", "team": "e", "status": "RUNNING", "browser_endpoint_ids": [other]},
        {"task_id": "done", "team": "f", "status": "DONE", "browser_endpoint_ids": [endpoint]},
    ]
    monkeypatch.setattr(recovery, "http_json", lambda *a, **kw: {"catalog": {"complete": True}, "items": rows})

    assert [row["task_id"] for row in recovery.active_owners(9202)] == ["running", "blocked", "paused", "queued"]


def test_restart_holds_when_ownership_catalog_is_incomplete(monkeypatch, tmp_path):
    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(recovery, "http_json", lambda *a, **kw: {"catalog": {"complete": False}, "items": []})
    monkeypatch.setattr(recovery, "deep_probe", lambda *a, **kw: pytest.fail("diagnosed an unverified profile"))

    with pytest.raises(RuntimeError, match="ownership catalog"):
        recovery.restart(9202, "incomplete-owner", execute=True)


@pytest.mark.parametrize("record", [
    {"draft_fields": [{"tag": "TEXTAREA"}], "pending_uploads": 0, "temporary": False},
    {"draft_fields": [], "pending_uploads": 1, "temporary": False},
    {"draft_fields": [], "pending_uploads": 0, "temporary": True},
])
def test_restart_preserves_unreopenable_input_and_temporary_pages(monkeypatch, tmp_path, record):
    launcher = tmp_path / "fixture.bat"
    launcher.touch()
    monkeypatch.setitem(recovery.CONFIG[9202], "bat", str(launcher))
    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(recovery, "active_owners", lambda port: [])
    monkeypatch.setattr(recovery, "deep_probe", lambda port: {"state": "CHALLENGE_PRESENT", "http": True})
    monkeypatch.setattr(recovery, "exact_browser_process", lambda port: 42)
    monkeypatch.setattr(recovery, "snapshot", lambda port, incident: (tmp_path / "snapshot.json", {"tabs": [record]}))
    monkeypatch.setattr(recovery, "http_json", lambda *a, **kw: pytest.fail("reached browser shutdown"))

    with pytest.raises(RuntimeError, match="preserve"):
        recovery.restart(9202, "keep-user-input", execute=True)
    assert not list(tmp_path.glob("recovery-*.json"))


def test_snapshot_checks_external_editors(monkeypatch, tmp_path):
    urls = []

    class FakeCDP:
        def __init__(self, url, timeout):
            urls.append(url)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            assert method == "Runtime.evaluate"
            return {"result": {"value": {"draft_fields": [{"tag": "TEXTAREA"}],
                                       "pending_uploads": 0, "temporary": False}}}

    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(recovery, "CDP", FakeCDP)
    monkeypatch.setattr(recovery, "http_json", lambda url:
        {} if url.endswith("version") else [{"type": "page",
            "url": "https://www.freelancer.com/projects/example/proposals",
            "webSocketDebuggerUrl": "ws://127.0.0.1/external"}])

    _, data = recovery.snapshot(9202, "external-draft")
    assert urls == ["ws://127.0.0.1/external"]
    assert data["tabs"][0]["draft_fields"] == [{"tag": "TEXTAREA"}]


@pytest.mark.parametrize("value, expected", [("verify you are human", "HEALTHY"), (True, "CHALLENGE_PRESENT")])
def test_browser_probe_requires_positive_challenge_evidence(monkeypatch, value, expected):
    class FakeCDP:
        def __init__(self, url, timeout):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params=None):
            if method == "Runtime.evaluate":
                return {"result": {"value": value}}
            return {}

    monkeypatch.setattr(recovery, "CDP", FakeCDP)
    monkeypatch.setattr(recovery, "http_json", lambda url:
        {"webSocketDebuggerUrl": "ws://127.0.0.1/browser"} if url.endswith("version") else [{
            "type": "page", "url": "https://chatgpt.com/c/preserved",
            "webSocketDebuggerUrl": "ws://127.0.0.1/tab"}])
    attached = []
    monkeypatch.setattr(recovery, "playwright_probe", lambda port: attached.append(port) or {"ok": True})

    assert recovery.deep_probe(9202)["state"] == expected
    assert attached == ([9202] if expected == "HEALTHY" else [])


def test_draft_and_challenge_dom_evidence_in_isolated_browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.route("https://www.freelancer.com/fixture", lambda route: route.fulfill(
                content_type="text/html",
                body='<form><textarea>unsent private proposal</textarea><input type="file"></form>',
            ))
            page.goto("https://www.freelancer.com/fixture")
            page.locator('input[type="file"]').set_input_files(
                {"name": "private.txt", "mimeType": "text/plain", "buffer": b"private"},
            )
            evidence = page.evaluate(recovery.DRAFT_JS)
            assert evidence == {"draft_fields": [{"tag": "TEXTAREA"}], "pending_uploads": 1,
                                "inspection_incomplete": False, "temporary": False}

            page.route("https://chatgpt.com/c/**", lambda route: route.fulfill(
                content_type="text/html", body=(
                    '<form><div contenteditable="true"></div><button aria-label="Remove attachment file.txt">x</button></form>'
                    '<main>In this transcript, verify you are human and checking your browser are examples.</main>'
                ),
            ))
            page.goto("https://chatgpt.com/c/fixture?temporary-chat=true")
            evidence = page.evaluate(recovery.DRAFT_JS)
            assert evidence["temporary"] and evidence["pending_uploads"] == 1
            assert page.evaluate(recovery.CLOUDFLARE_CHALLENGE_DOM) is False
            page.set_content('<main id="challenge-running">Checking your browser</main>')
            assert page.evaluate(recovery.CLOUDFLARE_CHALLENGE_DOM) is True
        finally:
            browser.close()


@pytest.mark.parametrize("query,expected", [
    ("?__cf_chl_rt_tk=fixture-token", True),
    ("?__cf_chl_rt_tk=", False),
    ("?topic=__cf_chl_rt_tk%3Dexample", False),
])
def test_challenge_url_requires_exact_nonempty_token(query, expected):
    assert recovery.has_cloudflare_challenge_url("https://chatgpt.com/" + query) is expected


def test_restart_rechecks_for_owners_after_tab_snapshot(monkeypatch, tmp_path):
    launcher = tmp_path / "fixture.bat"
    launcher.touch()
    monkeypatch.setitem(recovery.CONFIG[9202], "bat", str(launcher))
    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    new_owner = {"task_id": "late-owner", "team": "muse", "status": "RUNNING"}
    owners = iter([[], [new_owner]])
    monkeypatch.setattr(recovery, "active_owners", lambda port: next(owners))
    monkeypatch.setattr(recovery, "deep_probe", lambda port: {"state": "CHALLENGE_PRESENT", "http": True})
    monkeypatch.setattr(recovery, "exact_browser_process", lambda port: 42)
    monkeypatch.setattr(recovery, "snapshot", lambda port, incident: (tmp_path / "snapshot.json", {"tabs": []}))

    assert recovery.restart(9202, "late-owner", execute=True) == {
        "state": "ACTIVE_OWNER_REQUIRES_RECONCILIATION", "owners": [new_owner],
    }
    assert not list(tmp_path.glob("recovery-*.json"))


def test_restart_with_another_incident_cannot_enter_the_same_port_recovery(monkeypatch, tmp_path):
    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(recovery, "active_owners", lambda port: pytest.fail("entered concurrent recovery"))

    with exclusive_file_lock(tmp_path / "restart-9202.lock"):
        assert recovery.restart(9202, "different-incident", execute=True) == {
            "state": "RECOVERY_IN_PROGRESS", "port": 9202,
        }
    assert not list(tmp_path.glob("recovery-*.json"))


def test_restart_refuses_a_replaced_listener_after_tab_snapshot(monkeypatch, tmp_path):
    launcher = tmp_path / "fixture.bat"
    launcher.touch()
    monkeypatch.setitem(recovery.CONFIG[9202], "bat", str(launcher))
    monkeypatch.setattr(recovery, "STATE_DIR", tmp_path)
    monkeypatch.setattr(recovery, "active_owners", lambda port: [])
    monkeypatch.setattr(recovery, "deep_probe", lambda port: {"state": "CHALLENGE_PRESENT", "http": True})
    processes = iter([42, 43])
    monkeypatch.setattr(recovery, "exact_browser_process", lambda port: next(processes))
    monkeypatch.setattr(recovery, "snapshot", lambda port, incident: (tmp_path / "snapshot.json", {"tabs": []}))
    monkeypatch.setattr(recovery, "http_json", lambda url: {"webSocketDebuggerUrl": "ws://127.0.0.1/replacement"})
    monkeypatch.setattr(recovery, "CDP", lambda *a, **kw: pytest.fail("reached replacement browser"))

    with pytest.raises(RuntimeError, match="listener PID changed"):
        recovery.restart(9202, "replaced-listener", execute=True)
    assert not list(tmp_path.glob("recovery-*.json"))
