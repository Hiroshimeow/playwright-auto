"""Offline Nghien resident regressions; no browser, board, or Send."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from playwright_auto.cdpa_identity import generate_idempotent_task_id

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workflows/job_search'))
import nghien_cycle as m


class BrowserReadsTest(unittest.TestCase):
    def setUp(self):
        self.page = MagicMock(url='about:blank')
        boundary = patch.object(m.TAB, 'page', return_value=self.page)
        self.addCleanup(boundary.stop)
        boundary.start()

    def test_scan_reloads_newest_in_place_without_clicking_sort_controls(self):
        self.page.url = m.NEWEST_URL
        self.page.locator.return_value.locator.return_value.evaluate_all.return_value = [
            {'url': 'old-pin', 'age': '8 ngày trước', 'pinned': True},
            {'url': 'new', 'age': 'Vừa đăng', 'pinned': False}]
        self.page.get_by_role.side_effect = AssertionError('background scan must not click')
        self.assertEqual([x['url'] for x in m.scan()], ['new', 'old-pin'])
        self.page.goto.assert_not_called()
        self.page.reload.assert_called_once_with(wait_until='domcontentloaded', timeout=16000)
        self.page.bring_to_front.assert_not_called()
        self.page.close.assert_not_called()

    def test_scan_from_plain_listing_and_details_navigate_same_tab(self):
        self.page.url = m.SOURCE
        self.page.goto.side_effect = lambda url, **_kwargs: setattr(self.page, 'url', url)
        self.page.get_by_role.side_effect = AssertionError('background scan must not click')
        links = self.page.locator.return_value.locator.return_value
        links.evaluate_all.return_value = []
        self.assertEqual(m.scan(), [])
        self.page.goto.assert_called_once_with(m.NEWEST_URL, wait_until='domcontentloaded', timeout=16000)
        self.page.reload.assert_not_called()
        url = 'https://nghien.ai/v/offline-test'
        self.page.locator.return_value.inner_text.return_value = 'Remote worldwide work.'
        self.assertEqual(m.fetch_detail_text(url), 'Remote worldwide work.')
        self.page.goto.assert_called_with(url, wait_until='domcontentloaded', timeout=16000)
        self.assertEqual(self.page.goto.call_count, 2)
        self.page.locator.return_value.inner_text.assert_called_once_with(timeout=8000)
        self.page.close.assert_not_called()

    def test_scan_does_not_count_listings_after_redirect_away_from_newest(self):
        self.page.url = m.NEWEST_URL
        self.page.reload.side_effect = lambda **_kwargs: setattr(self.page, 'url', m.SOURCE)
        with self.assertRaisesRegex(RuntimeError, 'did not load newest listings'):
            m.scan()
        self.page.locator.assert_not_called()

    def test_rank_preserves_feed_order_and_skips_stale_and_deduped(self):
        urls = ['https://nghien.ai/v/' + x for x in ('new', 'older', 'stale', 'attempted')]
        rows = [dict(url=u, title=title, age=age) for u, title, age in zip(urls,
                ('Remote Python', 'Remote freelance Mercor', 'Remote Python', 'Remote Mercor'),
                ('Vừa đăng', '3 giờ trước', '8 ngày trước', '1 giờ trước'))]
        self.assertEqual([x[1] for x in m.rank(rows, {urls[-1]})], urls[:2])

    def test_one_shots_cannot_run_while_resident_lock_is_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'nghien-cycle.json'
            with patch.object(m, 'STATE', state), patch.object(m, 'cycle') as cycle:
                with state.with_suffix('.owner.lock').open('a+b') as lock:
                    m.msvcrt.locking(lock.fileno(), m.msvcrt.LK_NBLCK, 1)
                    self.assertEqual(m.main(['--once']), 3)
                    self.assertEqual(m.main(['--dry-run']), 3)
                cycle.assert_not_called()


class ScanOnlyTest(unittest.TestCase):
    def test_persists_scan_and_never_dispatches_even_with_work_watch_and_eval_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'nghien-cycle.json'
            self.enterContext(patch.object(m, 'STATE', state))
            self.enterContext(patch.object(m, 'OUTCOMES', Path(tmp) / 'outcomes'))
            self.enterContext(patch.object(m, 'get_json', return_value={'worker_status': 'HEALTHY'}))
            self.enterContext(patch.object(m, 'task_inventory', return_value=[]))
            dispatch = self.enterContext(patch.object(m, 'create_task'))
            candidate = 'https://nghien.ai/v/new'
            self.enterContext(patch.object(m, 'scan', return_value=[dict(
                title='Remote Python', url=candidate, age='Vừa đăng')]))
            detail = self.enterContext(patch.object(m, 'fetch_detail_text', return_value='worldwide'))
            start = {'created': {
                m.SOURCE + '/work': {'stage': 'AWARDED', 'title': 'work'},
                m.SOURCE + '/watch': {'stage': 'APPLIED', 'title': 'watch'},
                m.SOURCE + '/blocked': {'stage': 'BLOCKED', 'team': 'nghien-job-parked'},
            }, 'last_scan': '2026-11-23T02:35:59+00:00'}
            m.save(start)
            log = self.enterContext(patch('builtins.print'))

            self.assertEqual(m.main(['--once', '--scan-only']), 0)

            end = m.load()
            self.assertGreater(m.datetime.fromisoformat(end['last_scan']),
                               m.datetime.fromisoformat(start['last_scan']))
            detail.assert_called_once_with(candidate)
            dispatch.assert_not_called()
            self.assertEqual([entry['stage'] for entry in end['created'].values()],
                             ['AWARDED', 'APPLIED', 'BLOCKED'])
            self.assertNotIn(candidate, end['created'])
            scans = [json.loads(call.args[1]) for call in log.call_args_list if call.args[0] == 'SCAN']
            self.assertEqual(scans, [dict(last_scan=end['last_scan'], listings=1, candidates=1)])


class WorkDispatchTest(unittest.TestCase):
    url = 'https://nghien.ai/v/offline-test'
    title = 'Remote Python'

    def setUp(self):
        runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(m, 'STATE', runtime / 'nghien-cycle.json'))
        self.enterContext(patch.object(m, 'OUTCOMES', runtime / 'outcomes'))
        self.inventory = self.enterContext(patch.object(m, 'task_inventory', return_value=[]))
        self.api = self.enterContext(patch.object(m, 'get_json', return_value={'worker_status': 'HEALTHY'}))
        self.dispatch = self.enterContext(patch.object(m, 'create_task'))
        self.enterContext(patch.object(m, 'scan', return_value=[]))
        m.save({'created': {self.url: {'stage': 'AWARDED', 'title': self.title}}})

    def entry(self):
        return m.load()['created'][self.url]

    def test_ambiguous_work_dispatch_reconciles_exact_completed_task_without_replay(self):
        team = m.work_team(self.url, 1)
        key = m.key_for(f'job-search:nghien-ai:work:{self.url}:1')
        task_id = generate_idempotent_task_id('Nghien WORK (awarded): ' + self.title, key)

        def lose_reply(*_args):
            reservation = self.entry()
            self.assertEqual((reservation['work_team'], reservation.get('work_key')), (team, key))
            self.assertEqual(reservation.get('work_task_id'), task_id)
            self.assertEqual(reservation['stage'], 'WORK_DISPATCH_PENDING')
            return 2, 'lost CLI reply'

        self.dispatch.side_effect = lose_reply
        self.assertEqual(m.cycle(), 2)
        self.assertEqual(self.entry()['stage'], 'WORK_DISPATCH_PENDING')
        # A retained task with the same team label cannot stand in for the reservation.
        self.inventory.return_value = [{'team': team, 'task_id': 'other-task', 'status': 'DONE'}]
        task_url = f'{m.API}/api/tasks/{task_id}'

        def lookup(url):
            if url.endswith('/health'):
                return {'worker_status': 'HEALTHY'}
            self.assertEqual(url, task_url)
            raise HTTPError(url, 404, 'projection not visible yet', {}, None)

        self.api.side_effect = lookup
        self.assertEqual(m.cycle(), 2)
        self.assertEqual(self.entry()['work_seq'], 1)
        self.dispatch.assert_called_once()

        m.OUTCOMES.mkdir()
        (m.OUTCOMES / (team + '.json')).write_text('{"stage": "done"}', encoding='utf-8')
        self.api.side_effect = lambda url: (
            {'team': team, 'task_id': task_id, 'status': 'DONE'} if url == task_url else {'worker_status': 'HEALTHY'}
        )
        self.assertEqual(m.cycle(), 0)
        self.assertEqual(self.entry()['stage'], 'COMPLETED')
        self.dispatch.assert_called_once()

    def test_legacy_awarded_reservation_adopts_done_instead_of_incrementing(self):
        team = m.work_team(self.url, 1)
        key = m.key_for(f'job-search:nghien-ai:work:{self.url}:1')
        task_id = generate_idempotent_task_id('Nghien WORK (awarded): ' + self.title, key)
        state = m.load()
        state['created'][self.url].update(work_team=team, work_seq=1)
        m.save(state)
        m.OUTCOMES.mkdir()
        (m.OUTCOMES / (team + '.json')).write_text('{"stage": "paid"}', encoding='utf-8')
        self.inventory.return_value = [{'team': team, 'task_id': task_id, 'status': 'DONE'}]

        self.assertEqual(m.cycle(), 0)

        self.assertEqual(self.entry()['stage'], 'COMPLETED')
        self.assertEqual(self.entry()['work_seq'], 1)
        self.dispatch.assert_not_called()

    def test_confirmed_partial_completion_reserves_next_sequence_once(self):
        self.dispatch.return_value = 0, 'accepted by CDPA'
        self.assertEqual(m.cycle(), 0)
        reservation = self.entry()
        team = reservation['work_team']
        m.OUTCOMES.mkdir()
        (m.OUTCOMES / (team + '.json')).write_text('{"stage": "working"}', encoding='utf-8')
        self.inventory.return_value = [{'team': team, 'task_id': reservation['work_task_id'], 'status': 'DONE'}]

        self.assertEqual(m.cycle(), 0)
        continuation = self.entry()
        self.assertEqual(continuation['work_seq'], 2)
        self.assertNotEqual(continuation['work_key'], reservation['work_key'])
        self.assertEqual(self.dispatch.call_count, 2)

        self.assertEqual(m.cycle(), 2)
        self.assertEqual(self.entry()['work_seq'], 2)
        self.assertEqual(self.dispatch.call_count, 2)


class LauncherTest(unittest.TestCase):
    def test_first_launch_creates_log_directory_before_running_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / 'workflows' / 'job_search'
            jobs.mkdir(parents=True)
            (jobs / 'nghien_cycle.py').write_text('print("Nghien launcher started")', encoding='utf-8')
            content = (ROOT / 'workflows/job_search/start_nghien_cycle.cmd').read_text(encoding='utf-8')
            content = content.replace(r'E:\git-project\cdpa', str(root))
            content = content.replace(r'%ROOT%\.venv\Scripts\python.exe', sys.executable)
            launcher = root / 'start_nghien_cycle.cmd'
            launcher.write_text(content, encoding='utf-8')

            result = subprocess.run(['cmd.exe', '/d', '/c', launcher.name], cwd=root, capture_output=True, timeout=15)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Nghien launcher started', (root / '.runtime/job-search/nghien-cycle.log').read_text())


if __name__ == '__main__':
    unittest.main()
