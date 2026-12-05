from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .chatgpt import ChatGPTPage, PageBinding, validate_page_role
from .chatgpt_errors import FreshPageLoginRequiredError, ProviderChallengeError

CLOUDFLARE_CHALLENGE_DOM = """() => Boolean(
    window._cf_chl_opt ||
    (document.querySelector('#challenge-form, #challenge-running, #challenge-stage') &&
     /verifying you are human|checking your browser|performing security verification/i
         .test(document.body?.innerText || ''))
)"""
# Mirrors ChatGPTPage's requires_login evidence; returns only a boolean, never page content.
LOGIN_REQUIRED_DOM = """() => {
    const visible = (selector) => Array.from(document.querySelectorAll(selector)).some((el) => {
        const rect = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
    });
    return visible('[data-testid="login-button"]') &&
        !visible('[contenteditable="true"][role="textbox"]');
}"""
FRESH_PAGE_READINESS_MS = 45_000
FRESH_PAGE_POLL_SECONDS = 0.5


async def _page_evidence(page: Any, script: str) -> bool:
    # Diagnostic failures and timeouts are not evidence.
    try:
        return (await asyncio.wait_for(page.evaluate(script), timeout=2)) is True
    except Exception:
        return False


def has_cloudflare_challenge_url(url: str) -> bool:
    try:
        query = urlsplit(url).query
    except ValueError:
        return False
    return any(parse_qs(query).get("__cf_chl_rt_tk", ()))


class WorkspaceBindingError(RuntimeError):
    pass


class FreshPageReadinessTimeout(TimeoutError):
    """A new page timed out before binding and was confirmed closed."""


class RouteValidationError(ValueError):
    pass


async def _open_direct_in_default_profile(context: Any, url: str, timeout_ms: int) -> Any | None:
    """Open at the destination and take only the Playwright page for our CDP target."""
    browser = getattr(context, "browser", None)
    if browser is None or browser.browser_type.name != "chromium":
        return None
    timeout = timeout_ms / 1000
    session = await asyncio.wait_for(browser.new_browser_cdp_session(), timeout)
    try:
        contexts = await asyncio.wait_for(session.send("Target.getBrowserContexts"), timeout)
        if contexts["browserContextIds"]:
            # A Playwright-managed isolated context must not open in the account's default profile.
            return None

        # On shared attached Chromium, the second navigation from about:blank can
        # stall before commit. Start navigation at creation, without borrowing a tab.
        pages: asyncio.Queue[Any] = asyncio.Queue()
        on_page = pages.put_nowait
        context.on("page", on_page)
        try:
            target = await asyncio.wait_for(
                session.send("Target.createTarget", {"url": url, "background": True}),
                timeout,
            )
            target_id = target["targetId"]
            try:
                async with asyncio.timeout(timeout):
                    while True:
                        page = await pages.get()
                        try:
                            child = await context.new_cdp_session(page)
                            try:
                                info = await child.send("Target.getTargetInfo")
                            finally:
                                await child.detach()
                        except PlaywrightError:
                            if page.is_closed():
                                continue
                            raise
                        if info["targetInfo"]["targetId"] == target_id:
                            return page
            except (Exception, asyncio.CancelledError) as exc:
                # Only a confirmed close permits the worker's bounded pre-Send retry.
                async with asyncio.timeout(timeout):
                    await session.send("Target.closeTarget", {"targetId": target_id})
                    while True:
                        try:
                            await session.send("Target.getTargetInfo", {"targetId": target_id})
                        except PlaywrightError as error:
                            if "No target with given id found" not in str(error):
                                raise
                            break
                        await asyncio.sleep(0.05)
                if isinstance(exc, (TimeoutError, PlaywrightTimeoutError)):
                    raise FreshPageReadinessTimeout(
                        "Fresh Chromium target did not attach to Playwright before the deadline"
                    ) from exc
                raise
        finally:
            context.remove_listener("page", on_page)
    finally:
        with suppress(PlaywrightError, TimeoutError):
            await asyncio.wait_for(session.detach(), timeout)


@dataclass(frozen=True)
class RoleBinding:
    role: str
    page_id: str
    url: str

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "page_id": self.page_id, "url": self.url}


class ChatGPTWorkspace:
    """Immutable logical-role to physical-tab registry."""

    def __init__(self) -> None:
        self._clients: dict[str, ChatGPTPage] = {}
        self._page_ids: dict[str, str] = {}

    @property
    def active_roles(self) -> tuple[str, ...]:
        return tuple(self._clients)

    def get(self, role: str) -> ChatGPTPage:
        role = validate_page_role(role)
        try:
            return self._clients[role]
        except KeyError as exc:
            raise WorkspaceBindingError(
                f"logical role {role!r} is not bound; active roles={list(self.active_roles)!r}"
            ) from exc

    async def bind(
        self,
        role: str,
        page: Any,
        *,
        timeout_ms: int = 15_000,
        allow_rebind: bool = False,
        force_new_page_id: bool = False,
    ) -> ChatGPTPage:
        role = validate_page_role(role)
        existing = self._clients.get(role)
        if existing is not None and existing.page is not page and not allow_rebind:
            raise WorkspaceBindingError(
                f"role {role!r} is already bound to another physical tab"
            )
        for bound_role, bound_client in self._clients.items():
            if bound_client.page is page and bound_role != role:
                raise WorkspaceBindingError(
                    f"physical tab is already bound to role {bound_role!r}"
                )

        client = existing if existing is not None and existing.page is page else ChatGPTPage(
            page, timeout_ms=timeout_ms
        )
        preflight = await client.snapshot()
        if preflight.page_id:
            other_role = self._page_ids.get(preflight.page_id)
            if other_role is not None:
                bound_client = self._clients[other_role]
                if bound_client.page is page and other_role != role:
                    raise WorkspaceBindingError(
                        f"physical page_id {preflight.page_id!r} is already bound to role {other_role!r}"
                    )
                if bound_client.page is not page:
                    # A duplicated browser tab can inherit sessionStorage. Give the
                    # new physical tab a new identity before registering it.
                    force_new_page_id = True
        assigned = await client.set_role(
            role,
            allow_rebind=allow_rebind,
            force_new_page_id=force_new_page_id,
        )
        page_id = assigned["page_id"]
        other_role = self._page_ids.get(page_id)
        if other_role is not None and other_role != role:
            raise WorkspaceBindingError(
                f"physical page_id {page_id!r} is already bound to role {other_role!r}"
            )

        if existing is not None and existing.page is not page and allow_rebind:
            assert existing.binding is not None
            self._page_ids.pop(existing.binding.page_id, None)
        self._clients[role] = client
        self._page_ids[page_id] = role
        return client

    async def open_role(
        self,
        browser_context: Any,
        role: str,
        *,
        url: str = "https://chatgpt.com/",
        timeout_ms: int = 15_000,
        force_new_page_id: bool = False,
    ) -> ChatGPTPage:
        if role in self._clients:
            raise WorkspaceBindingError(f"role {role!r} is already open")
        page = await _open_direct_in_default_profile(browser_context, url, timeout_ms)
        needs_navigation = page is None
        if needs_navigation:
            page = await browser_context.new_page()
        readiness_complete = False
        try:
            if needs_navigation:
                try:
                    await page.goto(url, wait_until="commit", timeout=timeout_ms)
                except PlaywrightError as exc:
                    if "net::ERR_ABORTED" not in str(exc) or page.url not in {"about:blank", url}:
                        raise
                    await page.wait_for_url(url, wait_until="commit", timeout=timeout_ms)
            # ChatGPT initial hydration can exceed the default 15-second workspace timeout.
            # This is readiness-only: no ownership or Send boundary is bypassed.
            composer = page.locator('[contenteditable="true"][role="textbox"]').first
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(timeout_ms, FRESH_PAGE_READINESS_MS) / 1000
            while True:
                remaining = deadline - loop.time()
                try:
                    await composer.wait_for(state="visible", timeout=max(1, min(500, remaining * 1000)))
                    break
                except (TimeoutError, PlaywrightTimeoutError):
                    if has_cloudflare_challenge_url(str(getattr(page, "url", ""))) or await _page_evidence(
                        page, CLOUDFLARE_CHALLENGE_DOM
                    ):
                        raise ProviderChallengeError(
                            "Cloudflare challenge blocked fresh ChatGPT page readiness"
                        )
                    try:
                        on_auth_host = urlsplit(str(getattr(page, "url", ""))).hostname == "auth.openai.com"
                    except ValueError:
                        on_auth_host = False
                    if on_auth_host or await _page_evidence(page, LOGIN_REQUIRED_DOM):
                        raise FreshPageLoginRequiredError(
                            "Fresh ChatGPT page requires sign-in; sign in on the assigned browser, then Resume"
                        )
                    if remaining <= FRESH_PAGE_POLL_SECONDS:
                        raise
                    await asyncio.sleep(FRESH_PAGE_POLL_SECONDS)
            readiness_complete = True
            return await self.bind(
                role,
                page,
                timeout_ms=timeout_ms,
                force_new_page_id=force_new_page_id,
            )
        except (ProviderChallengeError, FreshPageLoginRequiredError):
            await page.close()
            raise
        except Exception as exc:
            cloudflare_challenge = False
            if not readiness_complete:
                cloudflare_challenge = has_cloudflare_challenge_url(str(getattr(page, "url", "")))
                if not cloudflare_challenge:
                    try:
                        # Inspect only this new, unbound page. Return a boolean, never
                        # challenge tokens, scripts or private page content. A generic
                        # "Just a moment" title or blank page is not positive evidence.
                        cloudflare_challenge = (await asyncio.wait_for(
                            page.evaluate(CLOUDFLARE_CHALLENGE_DOM),
                            timeout=2,
                        )) is True
                    except Exception:
                        # Diagnostic failure must preserve the original readiness error.
                        pass
            await page.close()
            if cloudflare_challenge:
                raise ProviderChallengeError(
                    "Cloudflare challenge blocked fresh ChatGPT page readiness"
                ) from exc
            if not readiness_complete and isinstance(exc, (TimeoutError, PlaywrightTimeoutError)):
                raise FreshPageReadinessTimeout(str(exc)) from exc
            raise

    async def attach_existing(
        self,
        pages: Iterable[Any],
        *,
        allowed_roles: Iterable[str] | None = None,
        timeout_ms: int = 15_000,
    ) -> tuple[RoleBinding, ...]:
        allowed = (
            {validate_page_role(role) for role in allowed_roles}
            if allowed_roles is not None
            else None
        )
        attached: list[RoleBinding] = []
        for page in pages:
            client = ChatGPTPage(page, timeout_ms=timeout_ms)
            snapshot = await client.snapshot()
            if not snapshot.page_role or not snapshot.page_id:
                continue
            role = validate_page_role(snapshot.page_role)
            if allowed is not None and role not in allowed:
                continue
            if role in self._clients:
                raise WorkspaceBindingError(
                    f"duplicate existing logical role {role!r} across tabs"
                )
            if snapshot.page_id in self._page_ids:
                raise WorkspaceBindingError(
                    f"duplicate physical page_id {snapshot.page_id!r} across tabs"
                )
            client.binding = PageBinding(snapshot.page_id, role)
            await client.assert_ownership(snapshot)
            self._clients[role] = client
            self._page_ids[snapshot.page_id] = role
            attached.append(RoleBinding(role, snapshot.page_id, snapshot.url))
        return tuple(attached)

    async def bindings(self) -> tuple[RoleBinding, ...]:
        result: list[RoleBinding] = []
        for role, client in self._clients.items():
            snapshot = await client.assert_ownership()
            assert client.binding is not None
            result.append(RoleBinding(role, client.binding.page_id, snapshot.url))
        return tuple(result)


_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def _json_object_without_duplicate_keys(source: str) -> dict[str, Any]:
    def build(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise RouteValidationError(f"duplicate route target {key!r}")
            result[key] = value
        return result

    try:
        value = json.loads(source, object_pairs_hook=build)
    except json.JSONDecodeError as exc:
        raise RouteValidationError(f"invalid route JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise RouteValidationError("route JSON must be an object")
    return value


def parse_route_map(text: str, active_roles: Iterable[str]) -> dict[str, str]:
    """Parse an exact JSON role->prompt map and fail closed on unknown roles."""
    source = text.strip()
    matches = list(_JSON_FENCE.finditer(source))
    if matches:
        if len(matches) != 1:
            raise RouteValidationError("route response must contain exactly one JSON fence")
        match = matches[0]
        surrounding = (source[: match.start()] + source[match.end() :]).strip()
        if surrounding:
            raise RouteValidationError("route JSON fence must not have surrounding prose")
        source = match.group(1).strip()
    elif not (source.startswith("{") and source.endswith("}")):
        raise RouteValidationError("route response must be a JSON object or one JSON fence")

    value = _json_object_without_duplicate_keys(source)
    if not value:
        raise RouteValidationError("route JSON must be a non-empty object")

    allowed = {validate_page_role(role) for role in active_roles}
    if not allowed:
        raise RouteValidationError("no active roles are available for routing")
    result: dict[str, str] = {}
    for raw_role, raw_prompt in value.items():
        if not isinstance(raw_role, str):
            raise RouteValidationError("route keys must be strings")
        role = validate_page_role(raw_role)
        if role not in allowed:
            raise RouteValidationError(
                f"unknown route target {role!r}; active roles={sorted(allowed)!r}"
            )
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise RouteValidationError(f"route prompt for {role!r} must be non-empty text")
        result[role] = raw_prompt.strip()
    return result


RepairCallback = Callable[[str, str], str | Awaitable[str]]
