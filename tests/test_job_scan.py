from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workflows/job_search'))
import job_scan as m
from job_scan import ScoutTab, fresh_candidates


@pytest.fixture
def scoped_attach(monkeypatch):
    endpoint = 'ws://127.0.0.1:9202/devtools/browser/test'
    monkeypatch.setattr(m, 'http_json', Mock(return_value={'webSocketDebuggerUrl': endpoint}))
    cdp = Mock()
    cdp.call.side_effect = [{'targetId': 'owned-1'}, {'success': True},
                            {'targetId': 'owned-2'}, {'success': True}]
    monkeypatch.setattr(m, 'CDP', Mock())
    m.CDP.return_value = Mock(__enter__=Mock(return_value=cdp), __exit__=Mock(return_value=False))
    with (patch('playwright._impl._driver.compute_driver_executable',
                return_value=('node', 'playwright/cli.js')),
          patch.object(m.subprocess, 'Popen') as popen,
          patch('playwright.sync_api.sync_playwright') as factory):
        bridge = popen.return_value.__enter__.return_value
        bridge.stdout.readline.return_value = '53901' + chr(10)
        attach = factory.return_value.__enter__.return_value.chromium.connect_over_cdp
        yield cdp, popen, bridge, attach, endpoint


def test_uses_only_own_background_target_and_closes_it_after_each_tick(scoped_attach):
    cdp, popen, bridge, attach, endpoint = scoped_attach
    tab = ScoutTab('http://127.0.0.1:9202')
    page = Mock(url='about:blank')
    attach.return_value.contexts = [Mock(pages=[page])]
    for i in (1, 2):
        with tab:
            assert cdp.call.call_count == 2 * (i - 1)  # lazy if task gate holds
            assert tab.page() is tab.page() is page
        assert popen.call_args.args[0][-2:] == [endpoint, f'owned-{i}']
        attach.assert_called_with('ws://127.0.0.1:53901', timeout=30000, no_defaults=True)
        assert cdp.call.call_args_list[-2].args == ('Target.createTarget', {'url': 'about:blank', 'background': True})
        assert cdp.call.call_args_list[-1].args == ('Target.closeTarget', {'targetId': f'owned-{i}'})
    assert attach.call_count == bridge.stdin.close.call_count == bridge.wait.call_count == 2
    attach.return_value.close.assert_not_called()
    page.close.assert_not_called()


def test_attach_timeout_stops_bridge_and_closes_only_new_target(scoped_attach):
    cdp, _, bridge, attach, _ = scoped_attach
    attach.side_effect = TimeoutError('renderer attach timeout')
    tab = ScoutTab('http://127.0.0.1:9202')
    with pytest.raises(TimeoutError, match='renderer attach timeout'), tab:
        tab.page()
    bridge.stdin.close.assert_called_once_with()
    bridge.wait.assert_called_once_with(timeout=5)
    assert cdp.call.call_args.args == ('Target.closeTarget', {'targetId': 'owned-1'})
    attach.side_effect = None
    page = Mock(url='about:blank')
    attach.return_value.contexts = [Mock(pages=[page])]
    with tab:
        assert tab.page() is page
    assert cdp.call.call_args.args == ('Target.closeTarget', {'targetId': 'owned-2'})


def test_unexpected_page_is_never_used_or_closed(scoped_attach):
    cdp, _, bridge, attach, _ = scoped_attach
    operator = Mock(url='https://example.net')
    attach.return_value.contexts = [Mock(pages=[operator])]
    with pytest.raises(RuntimeError, match='scout target'), ScoutTab('http://127.0.0.1:9202') as tab:
        tab.page()
    operator.close.assert_not_called()
    bridge.stdin.close.assert_called_once_with()
    assert cdp.call.call_args.args == ('Target.closeTarget', {'targetId': 'owned-1'})


def test_fresh_priority_and_expiry_do_not_reset_dedupe_or_first_seen():
    now = datetime(2026, 11, 21, tzinfo=timezone.utc)
    ttl = timedelta(hours=2)
    state = {'created': {'applied': {'stage': 'APPLIED'}}, 'skipped': {'locked': {}}}
    older, new = (80, 'old', 'old'), (8, 'new', 'new')
    assert fresh_candidates(state, [older, older], now, ttl) == [older]
    assert fresh_candidates(state, [older, new], now + timedelta(hours=1), ttl) == [new, older]
    assert fresh_candidates(state, [older, new], now + ttl, ttl) == [new]
    assert fresh_candidates(state, [older, new], now + ttl * 2, ttl) == []
    assert state['last_scan'] == (now + ttl * 2).isoformat()
    assert state['discovery_seen']['old']['at'] == now.isoformat()
    assert state['created'] == {'applied': {'stage': 'APPLIED'}}
    assert state['skipped'] == {'locked': {}}
