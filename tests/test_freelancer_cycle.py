"""Nghien-v2-style isolated state/board/outcome tests; no browser or Send."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workflows/job_search'))
import freelancer_cycle as m

URL = 'https://www.freelancer.com/projects/python/Automation-tool'


class CycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for name, value in (('STATE', root / 'state.json'), ('OUTCOMES', root / 'outcomes'),
                            ('LOCK', root / 'owner.lock')):
            p = patch.object(m, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.state = {'created': {}, 'skipped': {}, 'last_scan': None}
        self.entry = {'title': 'Python automation', 'stage': 'TASKED',
                      'eval_team': m.eval_team(URL), 'eval_status': 'DONE',
                      'watch_count': 0, 'work_seq': 0}
        self.state['created'][URL] = self.entry

    def outcome(self, role, stage, **extra):
        team = self.entry[role + '_team']
        m.OUTCOMES.mkdir(exist_ok=True)
        data = dict(stage=stage, detail='verified', receipt='receipt://proof', updated_at=m.stamp())
        data.update(extra)
        (m.OUTCOMES / (team + '.json')).write_text(json.dumps(data), encoding='utf-8')

    def healthy(self):
        for name, value in (('get_json', {'worker_status': 'HEALTHY'}), ('task_inventory', []),
                            ('check_authenticated', None), ('endpoint_ids_9202', {'uuid-9202'})):
            p = patch.object(m, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_identity_and_url_dedupe(self):
        self.assertEqual(m.canonical_url(URL + '/details?x=1#bid'), URL)
        self.assertEqual(m.canonical_url(URL.replace('www.', '') + '/proposals/'), URL)
        for bad in ('https://evil.com/projects/python/a', 'https://freelancer.com.evil.com/projects/a/b',
                    'https://www.freelancer.com/projects/', 'http://www.freelancer.com/projects/a/b'):
            self.assertIsNone(m.canonical_url(bad))
        self.assertEqual(m.eval_team(URL), m.eval_team(URL))
        self.assertNotEqual(m.eval_team(URL), m.watch_team(URL, 1))
        self.assertNotEqual(m.watch_team(URL, 1), m.watch_team(URL, 2))

    def test_rank_profile_and_unique_urls(self):
        rows = [{'url': URL, 'title': 'Python automation'},
                {'url': URL + '/details?x=1', 'title': 'Python automation'},
                {'url': URL + '-vn', 'title': 'Vietnamese transcription'},
                {'url': URL + '-chat', 'title': 'Chat support'},
                {'url': URL + '-admin', 'title': 'Virtual assistant'},
                {'url': URL + '-data', 'title': 'AI training data annotation'},
                {'url': URL + '-bad', 'title': 'Logo designer'}]
        ranked = m.rank(rows, set())
        self.assertEqual(len(ranked), 5)
        self.assertEqual(ranked[0][1], URL)  # preserve newest-first feed order
        self.assertNotIn(URL, [x[1] for x in m.rank(rows, {URL})])

    def test_location_restrictions_override_worldwide(self):
        for text in ('Worldwide company. Applicants must be based in India.',
                     'Only freelancers from Vietnam.', 'US residents only.',
                     'Looking for developers based in the United States.',
                     'You must currently live in Canada.', 'Limited to applicants from Germany.',
                     'On-site work in London, United Kingdom.', 'In-person in Paris.',
                     'Relocation to Singapore required.'):
            with self.subTest(text=text):
                verdict, evidence = m.classify_location('Python', text)
                self.assertEqual(verdict, 'LOCKED_OTHER')
                self.assertTrue(evidence)

    def test_languages_client_country_and_target_market_not_locks(self):
        for text in ('Vietnamese speakers needed.', 'Seeking Vietnamese translators.',
                     'Build an email tool for companies in Bahrain.',
                     'Analyze data from India for a client in the United Kingdom.',
                     'No on-site work required; work from anywhere.', 'On-site in Tokyo, Japan.'):
            with self.subTest(text=text):
                self.assertNotEqual(m.classify_location('Vietnamese language work', text)[0], 'LOCKED_OTHER')

    def test_readiness_accepts_signed_in_dashboard_without_feed_handle_match(self):
        page = MagicMock(url=m.DASHBOARD)
        page.locator.return_value.count.return_value = 1
        m._verify_page(page)
        page.locator.assert_called_once_with(
            'app-logged-in-shell app-navigation fl-button[fltrackinglabel="UserSettings"] button')
        page.locator.return_value.all_text_contents.assert_not_called()

    def detail_page(self, text):
        page = MagicMock()
        page.locator.return_value.inner_text.return_value = text
        boundary = patch.object(m.TAB, 'page', return_value=page)
        self.addCleanup(boundary.stop)
        boundary.start()
        verify = patch.object(m, '_verify_page')
        self.addCleanup(verify.stop)
        return page, verify.start()

    def test_detail_ready_without_project_id_and_trims_untrusted_sections(self):
        detail = 'Project Details\n' + 'Remote Python automation scope. ' * 8
        for suffix in ('Clarification Board\nOnly applicants from India.',
                       'About the Client\nOnly applicants from India.'):
            with self.subTest(suffix=suffix):
                page, verify = self.detail_page(detail + suffix)
                self.assertEqual(m.fetch_detail_text(URL), detail)
                page.goto.assert_called_once_with(URL + '/details',
                    wait_until='domcontentloaded', timeout=30000)
                verify.assert_called_once_with(page)
                page.locator.assert_any_call('main')
                main = page.locator.return_value
                main.locator.assert_called_once_with('.ProjectDescription fl-interactive-text')
                main.locator.return_value.wait_for.assert_called_once_with(timeout=20000)
                page.get_by_text.assert_not_called()

    def test_detail_reads_mobile_layout_with_hidden_heading(self):
        detail = 'Details\nProposals\n' + 'Remote Python automation scope. ' * 8
        page, _ = self.detail_page(detail + 'About the Client\nOnly applicants from India.')
        main = page.locator.return_value
        heading = main.get_by_text.return_value.first
        heading.wait_for.side_effect = TimeoutError('Project Details div is hidden')

        self.assertEqual(m.fetch_detail_text(URL), detail)
        heading.wait_for.assert_not_called()

    def test_detail_rejects_noncanonical_before_opening_browser(self):
        with patch.object(m.TAB, 'page') as boundary:
            for url in (URL + '/details', URL + '?x=1', 'https://evil.com/projects/a/b'):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    m.fetch_detail_text(url)
            boundary.assert_not_called()

    def test_detail_authentication_failure_stops_read(self):
        page, verify = self.detail_page('Project Details\n' + 'scope ' * 30)
        verify.side_effect = RuntimeError('wrong session')
        with self.assertRaisesRegex(RuntimeError, 'wrong session'):
            m.fetch_detail_text(URL)
        page.locator.assert_not_called()

    def test_detail_readiness_timeout_fails_closed(self):
        page, _ = self.detail_page('Project Details\n' + 'scope ' * 30)
        description = page.locator.return_value.locator.return_value
        description.wait_for.side_effect = TimeoutError('not ready')
        with self.assertRaises(TimeoutError):
            m.fetch_detail_text(URL)
        page.locator.return_value.inner_text.assert_not_called()

    def test_detail_preserves_minimum_length_after_split(self):
        for text in ('Project Details', 'Details\nClarification Board\n' + 'scope ' * 30):
            with self.subTest(text=text):
                self.detail_page(text)
                with self.assertRaisesRegex(RuntimeError, 'project detail not readable'):
                    m.fetch_detail_text(URL)

    def test_verify_page_waits_for_late_account_hydration(self):
        page = MagicMock(url=URL)
        page.locator.return_value.count.side_effect = [0, 0, 1]
        with (patch.object(m.time, 'monotonic', side_effect=[0, 7, 18]),
              patch.object(m.time, 'sleep') as sleep):
            m._verify_page(page)
        self.assertEqual(page.locator.return_value.count.call_count, 3)
        self.assertEqual(sleep.call_args_list, [unittest.mock.call(0.2)] * 2)

    def test_verify_page_without_signed_in_navigation_fails_closed(self):
        page = MagicMock(url=URL)
        page.locator.return_value.count.return_value = 0
        with (patch.object(m.time, 'monotonic', side_effect=[0, 30]),
              patch.object(m.time, 'sleep') as sleep,
              self.assertRaisesRegex(RuntimeError, 'signed-in navigation not ready')):
            m._verify_page(page)
        sleep.assert_not_called()

    def test_verify_page_rejects_login_even_if_navigation_is_stale(self):
        page = MagicMock(url='https://www.freelancer.com/login?next=/dashboard')
        with self.assertRaisesRegex(RuntimeError, 'logged out'):
            m._verify_page(page)
        page.locator.assert_not_called()

    def test_verify_page_keeps_host_guard_before_and_after_readiness(self):
        for url in ('https://evil.com/projects/a/b',
                    'https://freelancer.com.evil.com/dashboard'):
            page = MagicMock(url=url)
            with self.subTest(url=url), self.assertRaisesRegex(RuntimeError, 'left authorized host'):
                m._verify_page(page)
            page.locator.assert_not_called()
        page = MagicMock(url=URL)
        def redirected():
            page.url = 'https://evil.com/login'
            return 1
        page.locator.return_value.count.side_effect = redirected
        with self.assertRaisesRegex(RuntimeError, 'left authorized host'):
            m._verify_page(page)

    def test_verify_page_browser_failure_propagates(self):
        page = MagicMock(url=URL)
        page.locator.return_value.count.side_effect = RuntimeError('disconnected')
        with self.assertRaisesRegex(RuntimeError, 'disconnected'):
            m._verify_page(page)

    def test_search_ready_uses_host_polling_not_renderer_wait(self):
        page = MagicMock(url=m.SOURCE + '?q=Vietnamese')
        # A delayed empty search is valid, but the shell alone is not ready.
        page.evaluate.side_effect = [False, False, True]
        page.wait_for_function.side_effect = TimeoutError('renderer polling stalled')
        with (patch.object(m.time, 'monotonic', side_effect=[0, 7, 21]),
              patch.object(m.time, 'sleep') as sleep):
            m._wait_for_search_results(page)
        self.assertEqual(page.evaluate.call_count, 3)
        self.assertEqual(sleep.call_args_list, [unittest.mock.call(0.2)] * 2)
        page.wait_for_function.assert_not_called()
        predicate = page.evaluate.call_args.args[0]
        self.assertEqual(page.evaluate.call_args.args[1], m.RESULT_LINK)
        self.assertIn('no results matched your search', predicate)

    def test_search_ready_missing_results_still_fails_closed(self):
        page = MagicMock(url=m.SOURCE + '?q=Vietnamese')
        page.evaluate.return_value = False
        with (patch.object(m.time, 'monotonic', side_effect=[0, 30]),
              patch.object(m.time, 'sleep') as sleep,
              self.assertRaisesRegex(RuntimeError, 'search results not ready within 30s.*Vietnamese')):
            m._wait_for_search_results(page)
        sleep.assert_not_called()

    def test_search_ready_host_guard_before_and_after(self):
        page = MagicMock(url='https://evil.com/login')
        with self.assertRaisesRegex(RuntimeError, 'left authorized host'):
            m._wait_for_search_results(page)
        page.evaluate.assert_not_called()
        page.url = m.SOURCE
        def redirected(*_args):
            page.url = 'https://freelancer.com.evil.com/search/projects'
            return True
        page.evaluate.side_effect = redirected
        with self.assertRaisesRegex(RuntimeError, 'left authorized host'):
            m._wait_for_search_results(page)

    def test_search_ready_browser_error_propagates(self):
        page = MagicMock(url=m.SOURCE)
        page.evaluate.side_effect = RuntimeError('disconnected')
        with self.assertRaisesRegex(RuntimeError, 'disconnected'):
            m._wait_for_search_results(page)

    def test_scan_sorts_across_queries_and_covers_new_classes(self):
        go = {'url': URL.replace('/python/', '/golang/'), 'title': 'Go backend', 'posted_at': 20, 'position': 0}
        java = {'url': URL.replace('/python/', '/java/'), 'title': 'Spring Boot', 'posted_at': 30, 'position': 1}
        with patch.object(m, '_search_query', side_effect=lambda q: {'Golang': [go], 'Java': [java]}.get(q, [])):
            self.assertEqual(m.scan(), [java, go])
        js = {'url': URL.replace('/python/', '/javascript/'), 'title': 'JavaScript'}
        java_text = {'url': URL + '-jvm', 'title': 'Java service'}
        self.assertEqual(m.rank([js, java_text], set())[0][1], java_text['url'])
        self.assertEqual([x[1] for x in m.rank([java | {'posted_at': 0}, go | {'posted_at': 0}, js], set())],
                         [java['url'], go['url']])

    def test_query_uses_latest_and_reads_matching_ui_timestamp(self):
        page = MagicMock(url=m.SOURCE)
        response = MagicMock(url='https://www.freelancer.com/api/projects/0.1/projects/active?query=Java', ok=True)
        response.json.return_value = {'result': {'projects': [
            {'seo_url': 'python/Automation-tool', 'time_submitted': 1234}]}}
        page.goto.side_effect = lambda *args, **kw: page.on.call_args.args[1](response)
        page.locator.return_value.evaluate_all.return_value = [{'url': URL, 'title': 'Python and Java'}]
        with (patch.object(m.TAB, 'page', return_value=page),
              patch.object(m, '_verify_page'), patch.object(m, '_wait_for_search_results')):
            self.assertEqual(m._search_query('Java')[0]['posted_at'], 1234)
        page.goto.assert_called_once_with(m.SOURCE + '?q=Java&projectSort=latest&projectSkills=7',
                                          wait_until='domcontentloaded', timeout=30000)
        page.remove_listener.assert_called_once_with('response', page.on.call_args.args[1])
        page.close.assert_not_called()

    def test_query_keeps_timestamp_when_response_body_expires_on_hydration_reload(self):
        from playwright.sync_api import Error

        page = MagicMock(url=m.SOURCE)
        response = MagicMock(url='https://www.freelancer.com/api/projects/0.1/projects/active?query=Java', ok=True)
        response.json.return_value = {'result': {'projects': [
            {'seo_url': 'python/Automation-tool', 'time_submitted': 1234}]}}
        page.goto.side_effect = lambda *args, **kwargs: page.on.call_args.args[1](response)
        page.locator.return_value.evaluate_all.return_value = [{'url': URL, 'title': 'Java backend'}]

        def reload(*_args, **_kwargs):
            response.json.side_effect = Error(
                'Response.json: Protocol error (Network.getResponseBody): No resource with given identifier found'
            )

        page.reload.side_effect = reload
        with (patch.object(m.TAB, 'page', return_value=page),
              patch.object(m, '_verify_page'),
              patch.object(m, '_wait_for_search_results', side_effect=[
                  m.FreelancerReadinessTimeout('search shell'), None])):
            self.assertEqual(m._search_query('Java')[0]['posted_at'], 1234)
        response.json.assert_called_once()
        page.reload.assert_called_once()
        page.close.assert_not_called()

    def test_search_same_query_clicks_and_refreshes_without_navigation(self):
        page = MagicMock(url=m.SOURCE + '?q=Golang&projectSort=latest&projectSkills=248&projectLanguages=en')
        page.locator.return_value.evaluate_all.return_value = []
        with (patch.object(m.TAB, 'page', return_value=page),
              patch.object(m, '_verify_page'), patch.object(m, '_wait_for_search_results')):
            self.assertEqual(m._search_query('Golang'), [])
        page.goto.assert_not_called()
        page.get_by_text.assert_called_once_with('Latest', exact=True)
        page.get_by_text.return_value.last.dispatch_event.assert_called_once_with('click', timeout=10000)
        page.reload.assert_called_once_with(wait_until='domcontentloaded', timeout=30000)

    def test_search_hydration_retries_on_same_tab(self):
        page = MagicMock(url='about:blank')
        with (patch.object(m.TAB, 'page', return_value=page),
              patch.object(m, '_verify_page') as verify,
              patch.object(m, '_wait_for_search_results', side_effect=[
                  m.FreelancerReadinessTimeout('search shell'), None])):
            with m._ready_freelancer_page(m.SOURCE, search=True) as ready:
                self.assertIs(ready, page)
        page.goto.assert_called_once_with(m.SOURCE, wait_until='domcontentloaded', timeout=30000)
        page.reload.assert_called_once_with(wait_until='domcontentloaded', timeout=30000)
        page.close.assert_not_called()
        self.assertEqual(verify.call_args_list, [unittest.mock.call(page)] * 2)

    def test_account_proof_uses_self_profile_redirect_not_public_profile(self):
        page = MagicMock(url=m.DASHBOARD)
        def redirect(url, **kwargs):
            self.assertEqual(url, 'https://www.freelancer.com/me')
            page.url = 'https://www.freelancer.com/u/duonghcu'
        page.goto.side_effect = redirect
        with patch.object(m.TAB, 'page', return_value=page), patch.object(m, '_verify_page') as verify:
            m.check_authenticated()
        verify.assert_called_once_with(page)
        page.close.assert_not_called()

    def test_account_proof_rejects_other_accounts(self):
        page = MagicMock(url=m.DASHBOARD)
        def redirect(*args, **kwargs):
            page.url = 'https://www.freelancer.com/u/someone-else'
        page.goto.side_effect = redirect
        with (patch.object(m.TAB, 'page', return_value=page),
              patch.object(m, '_verify_page'),
              self.assertRaisesRegex(RuntimeError, 'expected account @duonghcu')):
            m.check_authenticated()
        page.close.assert_not_called()

    def test_second_readiness_timeout_holds_without_a_third_attempt_or_result_read(self):
        self.healthy()
        page = MagicMock(url=m.SOURCE)
        with (patch.object(m.TAB, 'page', return_value=page),
              patch.object(m, '_verify_page'),
              patch.object(m, '_wait_for_search_results', side_effect=[
                  m.FreelancerReadinessTimeout('first shell'),
                  m.FreelancerReadinessTimeout('second shell')]) as results,
              patch.object(m, 'create_task') as create):
            self.assertEqual(m.cycle(scan_only=True), 2)
        self.assertEqual(results.call_count, 2)
        page.reload.assert_called_once()
        page.locator.assert_not_called()
        create.assert_not_called()
        self.assertIsNone(m.load()['last_scan'])

    def test_dashboard_does_not_retry_uncertain_navigation(self):
        for error in (RuntimeError('left authorized host'), TimeoutError('navigation did not settle')):
            page = MagicMock(url='about:blank')
            page.goto.side_effect = error
            with (self.subTest(error=error), patch.object(m.TAB, 'page', return_value=page),
                  self.assertRaisesRegex(type(error), str(error))):
                m.check_authenticated()
            page.goto.assert_called_once()
            page.reload.assert_not_called()
            page.close.assert_not_called()

    def test_scan_readiness_failure_never_marks_scan_complete(self):
        self.healthy()
        self.entry.update(stage='BLOCKED', eval_status=None, watch_status=None, work_status=None)
        m.save(self.state)
        with (patch.object(m, 'scan', side_effect=RuntimeError('search not ready')),
              patch.object(m, 'create_task') as create):
            self.assertEqual(m.cycle(scan_only=True), 2)
        create.assert_not_called()
        self.assertIsNone(m.load()['last_scan'])
        self.assertEqual(m.load()['created'], self.state['created'])

    def test_busy_endpoint_blocks_dispatch_not_read_only_discovery(self):
        self.healthy()
        with (patch.object(m, 'task_inventory', return_value=[{
                  'team': 'other', 'status': 'WAITING', 'browser_endpoint_id': 'ep-9202'}]),
              patch.object(m, 'endpoint_ids_9202', return_value={'ep-9202'}),
              patch.object(m, 'scan', return_value=[{'url': URL, 'title': 'Python'}]),
              patch.object(m, 'rank', return_value=[(10, URL, 'Python')]),
              patch.object(m, 'next_action') as next_action,
              patch.object(m, 'guarded_dispatch') as dispatch,
              patch.object(m, 'fetch_detail_text', return_value='Remote worldwide.')):
            self.assertEqual(m.cycle(), 0)
        next_action.assert_not_called()
        dispatch.assert_not_called()
        state = m.load()
        self.assertIsNotNone(state['last_scan'])
        self.assertEqual(state['last_scan_result']['listings'], 1)
        self.assertNotIn(URL, state['created'])

    def test_scan_only_remembers_screened_url_without_consuming_dispatch(self):
        self.healthy()
        with (patch.object(m, 'scan', return_value=[{'url': URL, 'title': 'Python'}]),
              patch.object(m, 'fetch_detail_text', return_value='Worldwide remote.') as detail,
              patch.object(m, 'create_task') as create):
            self.assertEqual(m.cycle(scan_only=True), 0)
            self.assertEqual(m.cycle(scan_only=True), 0)
            detail.assert_called_once_with(URL)
            create.assert_not_called()
            self.assertNotIn(URL, m.load()['created'])
            self.assertTrue(m.load()['discovery_seen'][URL]['screened'])

    def test_scan_only_environment_blocks_dispatch_before_intent(self):
        with (patch.dict(m.os.environ, {'FREELANCER_SCAN_ONLY': '1'}),
              patch.object(m, 'create_task') as create, patch.object(m, 'save') as save):
            self.assertEqual(m.guarded_dispatch(self.state, URL, self.entry, 'eval'), 0)
            create.assert_not_called()
            save.assert_not_called()

    def test_scan_only_environment_keeps_daemon_read_only(self):
        with (patch.dict(m.os.environ, {'FREELANCER_SCAN_ONLY': '1'}),
              patch.object(m, 'owner_lock'), patch.object(m, 'TAB'),
              patch.object(m, 'cycle', return_value=0) as cycle,
              patch.object(m.time, 'sleep', side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                m.main(['--interval-min', '30'])
            cycle.assert_called_once_with(scan_only=True)

    def test_outcome_contract(self):
        self.outcome('eval', 'awarded', receipt='')
        self.assertIsNone(m.parse_outcome(self.entry['eval_team']))
        self.outcome('eval', 'awarded')
        self.assertEqual(m.parse_outcome(self.entry['eval_team'])['stage'], 'awarded')
        self.assertIsNone(m.parse_outcome('../bad'))
        self.outcome('eval', 'invented')
        self.assertIsNone(m.parse_outcome(self.entry['eval_team']))

    def test_tasked_applied_watch_awarded_work_completed(self):
        self.outcome('eval', 'applied')
        m.advance_stages(self.state)
        self.assertEqual(self.entry['stage'], 'APPLIED')
        self.assertIsNone(m.next_action(self.state))
        self.entry['next_watch_at'] = '2000-01-01T00:00:00+00:00'
        self.assertEqual(m.next_action(self.state)[2], 'watch')
        self.entry.update(watch_team=m.watch_team(URL, 1), watch_status='DONE', watch_count=1)
        self.outcome('watch', 'awarded')
        m.advance_stages(self.state)
        self.assertEqual(self.entry['stage'], 'AWARDED')
        self.assertEqual(m.next_action(self.state)[2], 'work')
        self.entry.update(stage='WORKING', work_team=m.work_team(URL, 1), work_status='DONE', work_seq=1)
        self.outcome('work', 'working')
        m.advance_stages(self.state)
        self.assertEqual(self.entry['stage'], 'WORKING')
        self.assertEqual(m.next_action(self.state)[2], 'work')
        self.entry.update(work_team=m.work_team(URL, 2), work_status='DONE', work_seq=2)
        self.outcome('work', 'paid')
        m.advance_stages(self.state)
        self.assertEqual(self.entry['stage'], 'COMPLETED')
        self.assertIsNone(m.next_action(self.state))

    def test_watch_outcome_consumed_once(self):
        self.entry.update(stage='APPLIED', eval_consumed=self.entry['eval_team'],
                          watch_team=m.watch_team(URL, 1), watch_status='DONE')
        self.outcome('watch', 'applied')
        m.advance_stages(self.state)
        timestamp = self.entry['next_watch_at']
        self.assertEqual(m.advance_stages(self.state), [])
        self.assertEqual(self.entry['next_watch_at'], timestamp)

    def test_blocked_absorbing_all_roles_board_and_file(self):
        for role, stage in (('eval', 'TASKED'), ('watch', 'APPLIED'), ('work', 'WORKING')):
            for source in ('board', 'outcome'):
                with self.subTest(role=role, source=source):
                    self.entry.clear()
                    self.entry.update(stage=stage)
                    self.entry[role + '_team'] = {'eval': m.eval_team(URL), 'watch': m.watch_team(URL, 1),
                                                  'work': m.work_team(URL, 1)}[role]
                    self.entry[role + '_status'] = 'BLOCKED' if source == 'board' else 'DONE'
                    self.outcome(role, 'blocked')
                    m.advance_stages(self.state)
                    self.assertEqual(self.entry['stage'], 'BLOCKED')
                    snapshot = copy.deepcopy(self.entry)
                    m.advance_stages(self.state)
                    self.assertIsNone(m.next_action(self.state))
                    self.assertEqual(self.entry, snapshot)

    def test_unknown_outcome_fail_closed(self):
        m.advance_stages(self.state)
        self.assertEqual(self.entry['stage'], 'BLOCKED')
        self.assertIsNone(m.next_action(self.state))

    def test_closed_outcomes(self):
        for token in ('not_submitted', 'rejected'):
            self.entry.update(stage='TASKED', eval_consumed=None)
            self.outcome('eval', token)
            m.advance_stages(self.state)
            self.assertEqual(self.entry['stage'], 'CLOSED')

    def test_reserved_missing_watch_never_replayed(self):
        self.entry.update(stage='APPLIED', eval_consumed=self.entry['eval_team'],
                          watch_team=m.watch_team(URL, 1), watch_status=None,
                          next_watch_at='2000-01-01T00:00:00+00:00')
        self.assertIsNone(m.next_action(self.state))
        self.assertEqual(self.entry['stage'], 'BLOCKED')

    def test_watch_budget_and_work_budget(self):
        self.entry.update(stage='APPLIED', eval_consumed=self.entry['eval_team'], watch_count=m.WATCH_MAX)
        self.assertIsNone(m.next_action(self.state))
        self.assertEqual(self.entry['stage'], 'CLOSED')
        self.entry.update(stage='WORKING', work_team=m.work_team(URL, 3), work_status='DONE', work_seq=3)
        self.outcome('work', 'working')
        m.advance_stages(self.state)
        self.assertEqual(self.entry['stage'], 'BLOCKED')

    def test_active_own_and_endpoint_uuid(self):
        for status in m.ACTIVE:
            self.assertIsNotNone(m.active_task([{'team': m.watch_team(URL, 4), 'status': status}], self.state))
        self.assertIsNotNone(m.active_task([{'team': 'other', 'status': 'RUNNING',
                                            'browser_endpoint_ids': ['uuid-9202']}], self.state, {'uuid-9202'}))
        self.assertIsNone(m.active_task([{'team': 'jobs-cash-20261030-jst', 'status': 'PAUSED',
                                         'required_browser_endpoint_id': 'uuid-9212'}], self.state, {'uuid-9202'}))

    def test_unhealthy_and_unauthenticated_never_create(self):
        self.healthy()
        with patch.object(m, 'create_task') as create, patch.object(m, 'get_json', return_value={'worker_status': 'STALE'}):
            self.assertEqual(m.cycle(), 2)
            create.assert_not_called()
        with patch.object(m, 'create_task') as create, patch.object(m, 'check_authenticated', side_effect=RuntimeError('logged out')):
            self.assertEqual(m.cycle(), 2)
            create.assert_not_called()

    def test_own_active_no_scan_no_task(self):
        self.healthy()
        with patch.object(m, 'task_inventory', return_value=[{'team': m.eval_team(URL), 'status': 'RUNNING'}]), \
                patch.object(m, 'scan') as scan, patch.object(m, 'create_task') as create:
            self.assertEqual(m.cycle(), 0)
            scan.assert_not_called()
            create.assert_not_called()

    def test_paused_task_on_9202_does_not_wait_in_normal_cycle(self):
        self.healthy()
        paused = {'team': 'unrelated-paused-task', 'status': 'PAUSED',
                  'browser_endpoint_ids': ['uuid-9202'], 'requested_browser_endpoint_id': 'uuid-9202'}
        with (patch.object(m, 'task_inventory', return_value=[paused]),
              patch.object(m, 'scan', return_value=[]) as scan,
              patch.object(m, 'create_task') as create,
              patch('builtins.print') as output):
            self.assertEqual(m.cycle(), 0)
        scan.assert_called_once_with()
        self.assertIsNotNone(m.load()['last_scan'])
        self.assertFalse(any(call.args[0].startswith('WAIT') for call in output.call_args_list))
        create.assert_not_called()

    def test_due_paused_watch_is_preserved_without_blocking_scan(self):
        self.healthy()
        self.entry.update(stage='APPLIED', eval_consumed=self.entry['eval_team'],
                          watch_team=m.watch_team(URL, 1), watch_count=1,
                          next_watch_at='2000-01-01T00:00:00+00:00')
        m.save(self.state)
        paused = {'team': self.entry['watch_team'], 'status': 'PAUSED'}
        with (patch.object(m, 'task_inventory', return_value=[paused]),
              patch.object(m, 'scan', return_value=[]) as scan,
              patch.object(m, 'create_task') as create):
            self.assertEqual(m.cycle(), 0)
        scan.assert_called_once_with()
        create.assert_not_called()
        entry = m.load()['created'][URL]
        self.assertEqual((entry['stage'], entry['watch_team'], entry['watch_count'], entry['watch_status']),
                         ('APPLIED', self.entry['watch_team'], 1, 'PAUSED'))

    def test_scan_skips_with_evidence_before_task_creation(self):
        self.healthy()
        rows = [{'url': URL, 'title': 'Python automation'}]
        with patch.object(m, 'scan', return_value=rows), \
                patch.object(m, 'fetch_detail_text', return_value='Only applicants from India.'), \
                patch.object(m, 'create_task') as create:
            self.assertEqual(m.cycle(), 0)
            state = m.load()
            self.assertIn('india', state['skipped'][URL]['evidence'])
            self.assertEqual(state['created'], {})
            create.assert_not_called()

    def test_unread_detail_never_tasked(self):
        self.healthy()
        with patch.object(m, 'scan', return_value=[{'url': URL, 'title': 'Python'}]), \
                patch.object(m, 'fetch_detail_text', side_effect=RuntimeError('timeout')), \
                patch.object(m, 'create_task') as create:
            m.cycle()
            create.assert_not_called()
            self.assertEqual(m.load()['created'], {})

    def test_intent_saved_before_create_and_no_duplicate(self):
        self.healthy()
        def create(team, title, goal, key):
            e = m.load()['created'][URL]
            self.assertEqual(e['eval_intent'], 'PENDING')
            self.assertEqual(e['eval_team'], team)
            self.assertIn('USD 55/hour', goal)
            self.assertIn('USD 50–65/hour', goal)
            self.assertIn('job_search_tracker.csv', goal)
            return 0, 'accepted'
        with patch.object(m, 'scan', return_value=[{'url': URL, 'title': 'Python automation'}]), \
                patch.object(m, 'fetch_detail_text', return_value='Remote worldwide work.'), \
                patch.object(m, 'create_task', side_effect=create) as create_mock:
            self.assertEqual(m.cycle(), 0)
            self.assertEqual(m.cycle(), 0)
            create_mock.assert_called_once()
            self.assertEqual(m.load()['created'][URL]['stage'], 'BLOCKED')

    def test_dispatch_failure_no_replay(self):
        self.healthy()
        for role in ('eval', 'watch', 'work'):
            with self.subTest(role=role), patch.object(m, 'create_task', side_effect=TimeoutError('ambiguous')) as create:
                m.dispatch(self.state, URL, self.entry, role)
                self.assertEqual(self.entry['stage'], 'BLOCKED')
                self.assertIsNone(m.next_action(self.state))
                create.assert_called_once()

    def test_dispatch_boundary_rechecks_ownership(self):
        self.healthy()
        with patch.object(m, 'create_task') as create, \
                patch.object(m, 'task_inventory', return_value=[{'team': 'other', 'status': 'WAITING',
                                                               'browser_endpoint_ids': ['uuid-9202']}]):
            self.assertEqual(m.guarded_dispatch(self.state, URL, self.entry, 'eval'), 0)
            create.assert_not_called()

    def test_scan_only_and_dry_run_no_send(self):
        self.healthy()
        for flags in ({'scan_only': True}, {'dry_run': True}):
            with self.subTest(flags=flags), patch.object(m, 'scan', return_value=[{'url': URL, 'title': 'Python'}]), \
                    patch.object(m, 'fetch_detail_text', return_value='Worldwide remote.'), \
                    patch.object(m, 'create_task') as create:
                before = m.STATE.read_bytes() if m.STATE.exists() else None
                self.assertEqual(m.cycle(**flags), 0)
                create.assert_not_called()
                if flags.get('dry_run'):
                    self.assertEqual(m.STATE.read_bytes(), before)

    def test_all_modes_share_owner_lock(self):
        with m.owner_lock():
            for args in (['--once'], ['--dry-run'], ['--scan-only']):
                with patch.object(m, 'cycle') as cycle:
                    self.assertEqual(m.main(args), 3)
                    cycle.assert_not_called()
        with m.owner_lock():
            pass

    def test_goals_safe_role_contract(self):
        for role, fn in (('eval', m.eval_goal), ('watch', m.watch_goal), ('work', m.work_goal)):
            goal = fn(URL, 'Python automation', m.eval_team(URL))
            for text in ('9202', 'operator/authority.md', 'pipeline/TASK_CONTRACT.md',
                         'job_search_tracker.csv', 'outcomes', 'jobs-cash-20261030', 'accepted submission'):
                self.assertIn(text, goal)
            if role == 'watch':
                self.assertIn('Do NOT submit', goal)
            if role == 'eval':
                for text in ('written-only', 'no voice, calls or onsite', 'About the Client',
                             'same-day accounts', 'bid pacing', '65 percent', 'If already bid'):
                    self.assertIn(text, goal)


if __name__ == '__main__':
    unittest.main()
