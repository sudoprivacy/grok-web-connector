"""Live image submit regressions (real browser; opt in with --run-integration).

The generation test injects a sibling backdrop/dialog immediately before a
real submit, then downloads an output. The quota replay delivers an explicit
server error through Chrome's network stack without spending generation credits.
TEST_IMAGE_TRANSPORT=extension selects the user's extension bridge; the default
is a dedicated CDP profile. TEST_CHROME_PROXY may supply a local proxy URL.
"""

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from grok_web import GrokClient
from grok_web.exceptions import GrokQuotaExceededError

pytestmark = pytest.mark.integration


SIBLING_MODAL_JS = """(() => {
              const root = document.createElement('div'); root.id = 'connector-test-modal';
              const backdrop = document.createElement('div');
              backdrop.className = 'connector-test-backdrop';
              backdrop.style.cssText = 'position:fixed;inset:0;z-index:2147483646;background:#0006';
              const dialog = document.createElement('div'); dialog.setAttribute('role','dialog');
              dialog.style.cssText = 'position:fixed;top:10px;left:10px;z-index:2147483647;background:white';
              dialog.textContent = 'Connector test announcement';
              const close = document.createElement('button'); close.setAttribute('aria-label','Close');
              close.textContent = 'Close'; close.onclick = () => root.remove();
              dialog.append(close); root.append(backdrop, dialog); document.body.append(root);
            })()"""


@pytest.fixture
async def image_client():
    proxy = os.environ.get("TEST_CHROME_PROXY")
    async with GrokClient(
        transport=os.environ.get("TEST_IMAGE_TRANSPORT", "cdp"),
        extra_chrome_args=[f"--proxy-server={proxy}"] if proxy else None,
    ) as client:
        yield client


async def test_backdrop_dismiss_generate_download(image_client, monkeypatch, tmp_path):
    """Sticky Video mode -> Image -> close sibling modal -> generate -> download."""
    from grok_web.actions.imagine_input import get_current_mode, set_mode

    client = image_client
    original_mode = await get_current_mode(client._tab)
    await set_mode(client._tab, "video")
    assert await get_current_mode(client._tab) == "视频"
    original_submit = client._submit_hit_test
    probes = []

    async def submit_with_modal():
        assert await get_current_mode(client._tab) == "图片", "must select Image before submit"
        await client._tab.evaluate(SIBLING_MODAL_JS)
        probe = await original_submit()
        probes.append(probe)
        return probe

    monkeypatch.setattr(client, "_submit_hit_test", submit_with_modal)
    try:
        result = await client.create_image(
            {
                "prompt": "a cat sitting beside a blue ceramic cup",
                "quality": "speed",
                "max_scroll": 0,
            }
        )
    finally:
        if original_mode:
            await client._tab.get("https://grok.com/imagine")
            assert await client._wait_for_selector('[role="radio"]', timeout=30)
            await set_mode(client._tab, original_mode)
    assert probes and probes[0]["dismissed"] is True
    assert probes[0]["blocker"]["cls"] == "connector-test-backdrop"
    assert result.success_count >= 1, result.model_dump()
    output = tmp_path / "generated-image.jpg"
    assert await client._download_url_to_file(result.image_urls[0], output)
    assert output.stat().st_size > 1000
    assert output.read_bytes().startswith((b"\xff\xd8\xff", b"\x89PNG", b"RIFF"))
    print(
        f"live_generation: images={result.success_count}, downloaded_bytes={output.stat().st_size}"
    )


@pytest.fixture(params=["cdp", "extension"])
async def replay_client(request, tmp_path):
    """Real Chrome on both transports, with no Grok login or server requests."""
    from ai_dev_browser import browser_stop
    from ai_dev_browser.core.connection import connect_browser, connect_extension

    client = GrokClient.__new__(GrokClient)
    client._ui_delay = 1
    port = None
    if request.param == "extension":
        browser = await connect_extension()
    else:
        profile = tmp_path / "chrome"
        profile.mkdir()
        port, _ = client._launch_or_reuse_chrome(
            user_data_dir=profile,
            requested_port=None,
            headless=True,
            extra_args=["--disable-logging", "--log-file=NUL"],
            force_new=True,
            startup_timeout=30,
        )
        browser = await connect_browser(port=port)
    tab = await browser.get("about:blank")
    client._tab = tab
    try:
        yield client
    finally:
        await tab.close()
        await browser.close()
        if port is not None:
            browser_stop(port=port)


@pytest.fixture
def quota_page():
    """Serve the observed NDJSON error on loopback; never submit to Grok."""
    requests = []
    quota = "You've used up your media generation credits."

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"""<button type="submit" aria-label="Submit" style="width:80px;height:80px" onclick="fetch('/app-chat/conversations/new', {method:'POST'})"><svg width="60" height="60"><path d="M0 0H60V60H0Z"/></svg></button>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            requests.append(self.path)
            body = json.dumps({"result": {"response": {"error": {"message": quota}}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("with_modal", [False, True])
async def test_quota_replay_stops_submit_without_waiting_for_ws(
    replay_client, quota_page, with_modal
):
    """Real click -> loopback HTTP response -> terminal quota exception.

    This is a browser/network replay of the observed server shape, not proof
    that the connected account is currently out of credits.
    """
    from ai_dev_browser import cdp

    from grok_web.actions.extend_seed import enable_focus_emulation

    client = replay_client
    url, requests = quota_page
    await client._tab.send(cdp.page.navigate(url=url))
    assert await client._wait_for_selector('button[type="submit"]', timeout=10)
    await enable_focus_emulation(client._tab)
    assert (
        await client._tab.evaluate("""(() => {
        const r = document.querySelector('button').getBoundingClientRect();
        return document.elementFromPoint(r.x+r.width/2,r.y+r.height/2).tagName.toLowerCase();
    })()""")
        == "path"
    )
    if with_modal:
        await client._tab.evaluate(SIBLING_MODAL_JS)
    started = asyncio.get_running_loop().time()
    # Existing completed jobs must not mask a failed subsequent batch.
    with pytest.raises(GrokQuotaExceededError, match="media generation credits") as exc:
        await client._submit_image_and_wait({"jobs": {"previous-batch": {"progress": 100}}})
    assert not await client._tab.evaluate(
        "Boolean(document.getElementById('connector-test-modal'))"
    )
    elapsed = asyncio.get_running_loop().time() - started
    assert requests == ["/app-chat/conversations/new"]
    assert exc.value.retryable is False
    assert elapsed < 15, f"quota should fail before the 30s WS timeout: {elapsed:.1f}s"
    print(f"live_quota_replay: retryable=False, elapsed={elapsed:.2f}s")
