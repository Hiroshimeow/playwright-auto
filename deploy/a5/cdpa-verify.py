"""Passive CDPA browser verification for the a5 deployment.

Connects to each browser over CDP, reports page titles/URLs, checks for
Cloudflare interstitials, and saves screenshots under .runtime/evidence/.
Never mutates tabs, so it is safe to run while the worker is live.

Usage: .venv/bin/python deploy/a5/cdpa-verify.py [endpoint ...]
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

try:
    from playwright.async_api import async_playwright  # pyright: ignore[reportMissingImports]
except ImportError as exc:  # pragma: no cover - runtime env guard
    raise SystemExit(
        "playwright is required; run with /opt/cdpa/.venv/bin/python"
    ) from exc

DEFAULT_ENDPOINTS = ("http://127.0.0.1:9202", "http://127.0.0.1:9212")
CHALLENGE_PATTERNS = (
    "just a moment",
    "attention required",
    "verifying you are human",
    "challenge-platform",
    "challenges.cloudflare.com",
)
EVIDENCE_DIR = Path(__file__).resolve().parents[2] / ".runtime" / "evidence"


async def verify(pw, endpoint: str) -> int:
    browser = await pw.chromium.connect_over_cdp(endpoint, is_local=True, no_defaults=True, timeout=10_000)
    try:
        contexts = browser.contexts
        pages = [page for ctx in contexts for page in ctx.pages]
        if not pages:
            print(f"{endpoint}: NO PAGES")
            return 1
        challenged = False
        for index, page in enumerate(pages):
            title = await page.title()
            url = page.url
            low = f"{title} {url}".lower()
            hit = any(pattern in low for pattern in CHALLENGE_PATTERNS)
            challenged = challenged or hit
            print(f"{endpoint}: page[{index}] title={title!r} url={url} challenge={hit}")
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        shot = EVIDENCE_DIR / f"verify-{endpoint.rsplit(':', 1)[-1]}.png"
        await pages[0].screenshot(path=str(shot))
        print(f"{endpoint}: screenshot -> {shot}")
        return 2 if challenged else 0
    finally:
        await browser.close()


async def main() -> int:
    endpoints = tuple(sys.argv[1:]) or DEFAULT_ENDPOINTS
    async with async_playwright() as pw:
        results = []
        for endpoint in endpoints:
            try:
                results.append(await verify(pw, endpoint))
            except Exception as exc:  # noqa: BLE001 - report and continue
                print(f"{endpoint}: ERROR {exc}")
                results.append(1)
    return 0 if all(code == 0 for code in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
