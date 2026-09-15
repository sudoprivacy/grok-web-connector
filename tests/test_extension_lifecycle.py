"""Extension-transport teardown (no creds/browser).

A second ``GrokClient(transport="extension")`` session in the same process
(e.g. the next integration test) used to fail with "Event loop is closed":
``__aexit__`` closed the automation tab but left the ai-dev-browser
``BrowserClient`` cached with a connection bound to the finished event loop.
Live guard: running tests/integration/test_workflows.py's extension tests in
one pytest session.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from grok_web import GrokClient


def _extension_client(browser) -> GrokClient:
    c = GrokClient.__new__(GrokClient)
    c._extension_mode = True
    c._browser = browser
    c._ext_tab_target_id = "tab-1"
    c._initialized = True
    return c


def _browser() -> MagicMock:
    browser = MagicMock()
    browser.connection.send = AsyncMock()
    browser.close = AsyncMock()
    return browser


class TestExtensionTeardown:
    def test_closes_tab_then_browser_client(self):
        browser = _browser()
        c = _extension_client(browser)
        asyncio.run(c.__aexit__(None, None, None))
        browser.connection.send.assert_awaited_once()  # Target.closeTarget for OUR tab
        browser.close.assert_awaited_once()  # releases the cached driver connection
        assert c._browser is None
        assert c._initialized is False

    def test_close_errors_do_not_mask_exit(self):
        browser = _browser()
        browser.connection.send.side_effect = RuntimeError("tab already gone")
        browser.close.side_effect = RuntimeError("bridge already down")
        c = _extension_client(browser)
        asyncio.run(c.__aexit__(None, None, None))  # must not raise
        assert c._browser is None
