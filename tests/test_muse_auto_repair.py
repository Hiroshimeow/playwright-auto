import json
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "workflows" / "job_search"))
import muse_auto_repair as repair
import muse_browser_recovery as browser

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ledger_path = Path(temporary.name) / "repairs.json"
        patcher = patch.object(repair, "LEDGER", self.ledger_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ports_have_isolated_profiles(self):
        self.assertNotEqual(browser.CONFIG[9202]["profile"], browser.CONFIG[9212]["profile"])
        self.assertTrue(browser.CONFIG[9202]["bat"].endswith("9202_PLUSHCU.bat"))
        self.assertTrue(browser.CONFIG[9212]["bat"].endswith("9212_SUSAN.bat"))

    def test_restart_with_active_owner_never_touches_browser(self):
        with patch.object(browser, "active_owners", return_value=[{"task_id":"owned"}]):
            with patch.object(browser, "probe") as probe:
                result = browser.restart(9202, "test-active-owner")
                self.assertEqual(result["state"], "ACTIVE_OWNER_REQUIRES_RECONCILIATION")
                probe.assert_not_called()

    def test_healthy_restart_no_action(self):
        with patch.object(browser, "active_owners", return_value=[]):
            with patch.object(browser, "deep_probe", return_value={"state":"HEALTHY"}) as probe:
                result = browser.restart(9202, "test-healthy")
                self.assertEqual(result["state"], "NO_RESTART_NEEDED")
                probe.assert_called_once_with(9202)

    def test_dry_run_not_destructive(self):
        with patch.object(browser, "active_owners", return_value=[]):
            with patch.object(browser, "deep_probe", return_value={"state":"PLAYWRIGHT_ATTACH_FAILED"}):
                with patch.object(browser, "snapshot") as snapshot:
                    result = browser.restart(9212, "test-dry-run")
                    self.assertEqual(result["state"], "DRY_RUN_RECOVERY")
                    snapshot.assert_not_called()

    def test_choose_browser_before_task(self):
        with patch.object(repair.manager, "status", return_value={"active_tasks":[],"blocked_jobs":[{"id":"one","reason":"unexpected_error"}]}):
            with patch.object(repair.browser, "deep_probe", return_value={"state":"PLAYWRIGHT_ATTACH_FAILED","http":True}) as probe:
                result = repair.choose()
                self.assertEqual(result["action"], "RECOVER_BROWSER")
                self.assertEqual(result["port"], 9202)
                self.assertEqual(probe.call_count, 1)

    def test_choose_existing_blocked_job(self):
        status={"active_tasks":[],"blocked_jobs":[{"id":"cdpa-idem-123","team":"job","reason":"unexpected_error"}]}
        with patch.object(repair.manager,"status",return_value=status):
            with patch.object(repair.browser,"deep_probe",return_value={"state":"HEALTHY"}):
                result=repair.choose()
        self.assertEqual(result["action"],"DISPATCH_SOLO_REPAIR")
        self.assertTrue(result["team"].startswith("muse-repair-"))

    def test_failed_restart_escalates_to_direct_md_hotfix(self):
        with patch.object(repair,"choose",return_value={"action":"RECOVER_BROWSER","port":9202,"evidence":{"state":"PLAYWRIGHT_ATTACH_FAILED"}}):
            with patch.object(repair.browser,"restart",side_effect=TimeoutError("draft capture failed")):
                result=repair.run(apply=True)
        self.assertEqual(result["action"],"MD_HOTFIX_REQUIRED")

    def test_offline_browser_can_be_diagnosed_without_reading_tab_list(self):
        def get(url):
            if url == repair.manager.API:
                return {"items": []}
            raise ConnectionError("port 9202 is offline")

        with patch.object(repair.manager, "get", side_effect=get) as read:
            with patch.object(browser, "deep_probe", return_value={"state": "OFFLINE"}):
                self.assertEqual(repair.choose()["action"], "RECOVER_BROWSER")
        read.assert_called_once_with(repair.manager.API)

    def test_missing_task_snapshot_cannot_authorize_browser_recovery(self):
        with patch.object(repair.manager, "get", return_value={"counts": {}}):
            with patch.object(browser, "deep_probe") as probe:
                with self.assertRaisesRegex(ValueError, "task snapshot"):
                    repair.choose()
        probe.assert_not_called()

    def test_reserved_parent_with_new_reason_does_not_starve_next_blocked_job(self):
        first = {"id": "one", "team": "job-one", "reason": "unexpected_error"}
        second = {"id": "two", "team": "job-two", "reason": "unexpected_error"}
        receipt = {"team": "muse-repair-legacy", "problem": {**first, "reason": "provider_challenge"}}
        self.ledger_path.write_text(json.dumps({"repairs": {receipt["team"]: receipt}}), encoding="utf-8")
        status = {"active_tasks": [], "blocked_jobs": [first, second]}
        with patch.object(repair.manager, "status", return_value=status):
            with patch.object(browser, "deep_probe", return_value={"state": "HEALTHY"}):
                self.assertEqual(repair.choose()["problem"], second)
                status["blocked_jobs"].pop()
                self.assertEqual(repair.choose(), {"action": "EXISTING_REPAIR_RECONCILE", "receipt": receipt})

    def test_dry_run_reports_dry_run_without_reserving_or_submitting(self):
        selection = {"action": "DISPATCH_SOLO_REPAIR", "team": "repair", "problem": {"id": "parent"}}
        with patch.object(repair, "choose", return_value=selection):
            with patch.object(repair.subprocess, "run") as submit:
                self.assertEqual(repair.run()["action"], "DRY_RUN_SOLO_REPAIR")
        submit.assert_not_called()
        self.assertFalse(self.ledger_path.exists())

    def test_apply_persists_exact_parent_and_api_key_before_solo_dispatch(self):
        selection = {"action": "DISPATCH_SOLO_REPAIR", "team": "repair", "problem": {
            "id": "parent", "team": "job-one", "reason": "unexpected_error",
        }}
        record_at_dispatch = []

        def submit(command, **_):
            record_at_dispatch.append(repair.ledger()["repairs"]["repair"])
            raise subprocess.TimeoutExpired(command, 1)

        with patch.object(repair, "choose", return_value=selection):
            with patch.object(repair.subprocess, "run", side_effect=submit) as run:
                self.assertEqual(repair.run(apply=True)["action"], "REPAIR_SEND_UNKNOWN_RECONCILE")
                self.assertEqual(repair.run(apply=True)["action"], "EXISTING_REPAIR_RECONCILE")
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[1:5], ["-m", "playwright_auto.cdpa_cli", "--solo", "DEV"])
        self.assertEqual(command[command.index("--parent-task-id") + 1], "parent")
        self.assertEqual(record_at_dispatch[0]["parent_task_id"], "parent")
        self.assertEqual(command[command.index("--idempotency-key") + 1],
                         record_at_dispatch[0]["idempotency_key"])

    def test_concurrent_reservations_cannot_both_dispatch_after_stale_reads(self):
        first_read = threading.Event()
        second_read = threading.Event()
        first_done = threading.Event()
        caller = threading.local()
        original_ledger = repair.ledger

        def read():
            data = original_ledger()
            if caller.name == "first":
                first_read.set()
                second_read.wait(0.5)
            else:
                second_read.set()
                self.assertTrue(first_done.wait(3))
            return data

        def reserve(name):
            caller.name = name
            try:
                return repair.reserve("same", {"parent_task_id": "parent", "caller": name})
            finally:
                if name == "first":
                    first_done.set()

        with patch.object(repair, "ledger", side_effect=read):
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(reserve, "first")
                self.assertTrue(first_read.wait(3))
                second = pool.submit(reserve, "second")
                self.assertEqual((first.result()[0], second.result()[0]), (True, False))
        self.assertEqual(original_ledger()["repairs"]["same"]["caller"], "first")

if __name__=="__main__":
    unittest.main()
