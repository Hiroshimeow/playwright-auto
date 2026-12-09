from __future__ import annotations

import asyncio

import pytest
from playwright.async_api import async_playwright

import playwright_auto.chatgpt as chatgpt
from playwright_auto.chatgpt_errors import UnsafePageStateError


_DELIVERY_TIMEOUT = "Message delivery timed out. Please try again. Retry"


async def _open_page():
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(
        executable_path="/snap/bin/chromium" if __import__("pathlib").Path("/snap/bin/chromium").is_file() else None,
        headless=True,
    )
    page = await browser.new_page()
    url = "https://chatgpt.com/c/delivery-timeout-repair?temporary-chat=true"
    await page.route(
        "**/c/delivery-timeout-repair*",
        lambda route: route.fulfill(content_type="text/html", body="""
        <main>
          <div data-turn-key="accepted-turn">
            <div data-chatgpt-search-unit-key="pair:user" data-chatgpt-search-message-ids="user-1">
              <h4 data-conversation-role="user">You said:</h4>Original task
            </div>
            <div data-chatgpt-search-unit-key="pair:assistant" data-chatgpt-search-message-ids="assistant-1">
              <h4 data-conversation-role="assistant">ChatGPT said:</h4>Previous result
            </div>
          </div>
          <form>
            <div id="prompt-textarea" contenteditable="true" role="textbox"></div>
            <button type="button" data-testid="send-button">Send</button>
          </form>
        </main>
        <script>
          window.sendClicks = 0;
          document.querySelector('[data-testid="send-button"]').addEventListener('click', () => {
            window.sendClicks++;
            const user = document.createElement('div');
            user.setAttribute('data-message-author-role', 'user');
            user.setAttribute('data-message-id', 'user-new');
            user.setAttribute('data-turn-id', 'turn-new');
            user.textContent = 'route repair';
            document.querySelector('main').append(user);
            document.querySelector('[role="alert"]')?.remove();
          });
        </script>
        """),
    )
    await page.goto(url)
    client = chatgpt.ChatGPTPage(page)
    await client.set_role("repair-dev")
    await client.bind_task_identity("repair-task", "repair-team")
    return playwright, browser, page, client


def test_delivery_timeout_route_repair_can_fill_and_send_only_with_explicit_authority(monkeypatch):
    async def no_delay(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(chatgpt, "action_delay", no_delay)

    async def run():
        playwright, browser, page, client = await _open_page()
        try:
            await page.evaluate("""message => {
              const alert = document.createElement('aside');
              alert.setAttribute('role', 'alert');
              alert.textContent = message.replace(/ Retry$/, '');
              const retry = document.createElement('button');
              retry.textContent = 'Retry';
              alert.append(retry);
              document.body.append(alert);
            }""", _DELIVERY_TIMEOUT)

            snapshot = await client.snapshot()
            assert snapshot.state is chatgpt.ChatGPTState.ERROR
            assert snapshot.retry_visible is True
            assert chatgpt.ChatGPTPage.is_delivery_timeout_repair_snapshot(snapshot)
            assert snapshot.composer_text == ""
            assert snapshot.attachment_markers == ()
            assert snapshot.stop_visible is False

            with pytest.raises(UnsafePageStateError, match="page is in error state"):
                await client.set_text("route repair")

            await client.set_text(
                "route repair", allow_delivery_timeout_repair=True
            )
            assert (await client.snapshot()).composer_text == "route repair"

            with pytest.raises(UnsafePageStateError, match="error_state"):
                await chatgpt.click_send_button(
                    page,
                    expected_page_id=client.binding.page_id,
                    expected_role="repair-dev",
                    expected_task_id="repair-task",
                    expected_team="repair-team",
                    expected_prompt="route repair",
                )
            assert await page.evaluate("window.sendClicks") == 0

            prepare = client._prepare_prompt_locked

            async def fast_prepare(prompt, timeout_ms, **options):
                return await prepare(
                    prompt, timeout_ms, stable_seconds=0, **options
                )

            client._prepare_prompt_locked = fast_prepare
            receipt = await client.send(
                "route repair",
                wait_for_stop=False,
                timeout_ms=2_000,
                max_attempts=1,
                recovery_reload=False,
                expected_task_id="repair-task",
                expected_team="repair-team",
                allow_delivery_timeout_repair=True,
            )
            assert receipt.user_message_id == "user-new"
            assert await page.evaluate("window.sendClicks") == 1
        finally:
            await browser.close()
            await playwright.stop()

    asyncio.run(run())


def test_delivery_timeout_repair_flag_does_not_allow_other_error_alerts():
    async def run():
        playwright, browser, page, client = await _open_page()
        try:
            await page.evaluate("""() => {
              const alert = document.createElement('aside');
              alert.setAttribute('role', 'alert');
              alert.textContent = 'A different error occurred. Please try again.';
              const retry = document.createElement('button');
              retry.textContent = 'Retry';
              alert.append(retry);
              document.body.append(alert);
            }""")
            snapshot = await client.snapshot()
            assert snapshot.retry_visible is False
            with pytest.raises(UnsafePageStateError, match="page is in error state"):
                await client.set_text(
                    "route repair", allow_delivery_timeout_repair=True
                )
        finally:
            await browser.close()
            await playwright.stop()

    asyncio.run(run())
