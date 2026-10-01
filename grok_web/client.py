"""
Grok Web Connector - GrokClient

Browser automation client using Chrome DevTools Protocol (via ai-dev-browser/CDP).
Handles all Grok API operations: reads, writes, video/image generation, and UI automation.

Public API:
    Use get_client() from grok_web package — returns GrokClient.
"""

import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ai_dev_browser.core.config import DEFAULT_DEBUG_HOST

from ._internal import (
    MEDIA_POST_CREATE_ENDPOINT,
    MEDIA_POST_GET_ENDPOINT,
    MEDIA_POST_LIKE_ENDPOINT,
    MEDIA_POST_LIST_ENDPOINT,
    MEDIA_POST_UNLIKE_ENDPOINT,
    MEDIA_REFERENCE_CREATE_ENDPOINT,
    MEDIA_REFERENCE_DELETE_ENDPOINT,
    MEDIA_REFERENCE_LIST_ENDPOINT,
    MEDIA_SEGMENT_ENDPOINT,
    ResponseParser,
    parse_video_ndjson_response,
)
from .auth import DEFAULT_CONFIG_PATH, load_config, save_cookies
from .exceptions import GrokAPIError, GrokAuthError, GrokConfigError, GrokNotFoundError
from .models import (
    MODE_TXT2VID,
    GenerationMedia,
    GrokCookies,
    ImageEditResult,
    ImageGenerationResult,
    ImageVideoMapping,
    PostDetails,
    PostSummary,
    VideoExtendResult,
    VideoGenerationResult,
    VideoMatchResult,
)

# =============================================================================
# Logging
# =============================================================================

logger = logging.getLogger(__name__)

# =============================================================================
# Constants
# =============================================================================

# Named profile for grok Chrome (persistent across runs)
GROK_CHROME_PROFILE = "grok-chrome"

# Grok returns this fixed thumbnail image UUID when a post is moderated
# (hidden-from-view, shown in UI as a slashed-eye icon). Observed directly
# via /rest/media/post/get on moderated videos, both for immediate and
# post-render moderation.
MODERATED_THUMBNAIL_UUID = "21d8b635-e385-4cff-8faf-6716975dbd2a"

# x-statsig-id is required for Grok API requests
# This is a Statsig SDK client ID, reusable across requests
DEFAULT_STATSIG_ID = (
    "W6IFgVSv2YSVxFj5Yt971KvAL1ldD75XJoGIR285iLdGPIiPNM7S1C9An8vmKsYbR9N5sF963w2iXoRhwSHYizPczaEUWA"
)

# References (2026-08). category <-> Grok's MEDIA_REFERENCE_KIND_* enum.
_REFERENCE_KIND = {
    "character": "MEDIA_REFERENCE_KIND_CHARACTER",
    "outfit": "MEDIA_REFERENCE_KIND_OUTFIT",
    "product": "MEDIA_REFERENCE_KIND_PRODUCT",
    "scene": "MEDIA_REFERENCE_KIND_SCENE",
}
_REFERENCE_CATEGORY = {v: k for k, v in _REFERENCE_KIND.items()}
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


# edit_image / edit_current completion. Grok's image-edit stream returned
# 2 side-by-side candidates pre-2026-07 and a single edited image as of
# 2026-07. The old hardcoded ``len(completed) >= 2`` gate therefore never
# fired once Grok dropped to 1 image, so every edit waited the full
# ``timeout`` (default 180s) even though the image was ready in ~30-40s.
# We now return as soon as every image that has streamed has reached
# progress=100 AND the stream has stayed quiet for this settle window —
# adaptive to whether Grok sends 1 or 2 images.
_EDIT_STREAM_SETTLE_S = 4.0


def _is_edit_stream_url(url: str) -> bool:
    """True for the endpoints that stream image-edit results.

    2026-07: the post-page inline edit composer submits to
    ``POST /rest/app-chat/conversations/{conversation_id}/responses``
    (appending a response to the source's existing conversation) instead
    of the old ``POST /rest/app-chat/conversations/new``. The direct-REST
    primary path still targets ``/new`` (Grok's backend keeps accepting
    it), so both must be recognized.
    """
    if "/app-chat/conversations/new" in url:
        return True
    return url.rstrip("/").endswith("/responses")


def _region_to_norm_box(region: object) -> tuple[float, float, float, float]:
    """Resolve a precise_edit ``region`` to a normalized box (x1,y1,x2,y2) in 0-1.

    Accepts a get_segments segment dict (uses its pixel ``box`` + ``mask_rle``
    size to normalize) or an already-normalized ``[x1,y1,x2,y2]`` list.
    """
    if isinstance(region, dict) and region.get("box") and region.get("mask_rle"):
        box = region["box"]
        size = (region.get("mask_rle") or {}).get("size") or []
        if len(box) == 4 and len(size) == 2 and size[0] and size[1]:
            h, w = float(size[0]), float(size[1])
            return (box[0] / w, box[1] / h, box[2] / w, box[3] / h)
        raise GrokAPIError("precise_edit: segment region missing usable box / mask_rle.size.")
    if (
        isinstance(region, (list, tuple))
        and len(region) == 4
        and all(isinstance(v, (int, float)) for v in region)
    ):
        if all(0 <= v <= 1 for v in region):
            return (float(region[0]), float(region[1]), float(region[2]), float(region[3]))
        raise GrokAPIError(
            "precise_edit: a raw box must be NORMALIZED (0-1). Pass a "
            "get_segments segment (which carries its dimensions) or normalize "
            "the box by the image's width/height yourself."
        )
    raise GrokAPIError(
        "precise_edit: 'region' must be a get_segments segment dict or a "
        "normalized [x1, y1, x2, y2] box (values 0-1)."
    )


def _ingest_edit_image_line(data: dict, images: dict) -> None:
    """Populate ``images`` from one parsed NDJSON line of an edit stream.

    Handles both Grok payload shapes seen in the wild:

    * ``/conversations/new`` (REST):
      ``result.response.streamingImageGenerationResponse``
    * ``/conversations/{id}/responses`` (UI, 2026-07): the field is hoisted
      directly onto ``result.streamingImageGenerationResponse``.

    ``post_id`` is an alias for ``image_id`` — each edit output IS a Grok
    post with the same UUID, so callers can feed results straight into
    ``create_video({"images": ["post:<id>"]})``.
    """
    result = data.get("result")
    if not isinstance(result, dict):
        return
    resp = result.get("response")
    if isinstance(resp, dict) and "streamingImageGenerationResponse" in resp:
        img_resp = resp["streamingImageGenerationResponse"]
    else:
        img_resp = result.get("streamingImageGenerationResponse")
    if not isinstance(img_resp, dict):
        return
    image_id = img_resp.get("imageId")
    if not image_id:
        return
    # Later lines carry the final status (progress=100, moderated) — overwrite.
    images[image_id] = {
        "image_id": image_id,
        "post_id": image_id,
        "image_url": img_resp.get("imageUrl", ""),
        "moderated": img_resp.get("moderated", False),
        "progress": img_resp.get("progress", 0),
    }


# =============================================================================
# ai-dev-browser launch_chrome stderr patch
# =============================================================================
# ai-dev-browser's launch_chrome calls subprocess.Popen with stderr=PIPE on
# Windows but never drains the pipe. Chrome's stderr (GPU process logs,
# Crashpad/Breakpad chatter, V8 errors, CSP violations, sandbox warnings —
# subsystems NOT covered by --disable-logging / --log-file=NUL) fills the
# kernel pipe buffer (~4-8KB) within a few minutes of CDP-heavy activity →
# Chrome's stderr write blocks → process hangs / aborts. v0.19.13 cut most
# of stderr via Chrome flags (3x lifespan improvement reported in the wild)
# but didn't fully close the gap — the only definitive fix is to redirect
# stderr to DEVNULL at the OS level so Chrome's writes go to the bit bucket
# regardless of which subsystem emits them.
#
# Approach: monkey-patch subprocess.Popen as seen from ai_dev_browser's
# chrome.py module so that any kwargs with stderr=PIPE get rewritten to
# stderr=DEVNULL. Other Popen calls in the process are unaffected (we patch
# the binding inside chrome.py's namespace, not the global subprocess module).
# Idempotent — installed once per process.

_AI_DEV_BROWSER_STDERR_PATCHED = False


def _patch_ai_dev_browser_chrome_stderr() -> None:
    global _AI_DEV_BROWSER_STDERR_PATCHED
    if _AI_DEV_BROWSER_STDERR_PATCHED:
        return
    try:
        import subprocess as _sp

        from ai_dev_browser.core import chrome as _chrome_mod
    except Exception:
        # ai-dev-browser layout changed — bail; v0.19.13 flag-based cut
        # is still in effect via extra_args, so we degrade gracefully.
        return

    _OriginalPopen = _chrome_mod.subprocess.Popen

    class _StderrDevnullPopen(_OriginalPopen):
        def __init__(self, *args, **kwargs):
            if kwargs.get("stderr") is _sp.PIPE:
                kwargs["stderr"] = _sp.DEVNULL
            super().__init__(*args, **kwargs)

    # Replace subprocess.Popen as seen from chrome.py only. The launch_chrome
    # function does ``subprocess.Popen(args, **popen_kwargs)`` against this
    # name, so reassigning here intercepts that call without globally
    # affecting the user's other subprocess.Popen usage.
    class _SubprocessShim:
        def __getattr__(self, name):
            if name == "Popen":
                return _StderrDevnullPopen
            return getattr(_sp, name)

    _chrome_mod.subprocess = _SubprocessShim()  # type: ignore[assignment]
    _AI_DEV_BROWSER_STDERR_PATCHED = True
    logger.debug(
        "[chrome-stderr-patch] subprocess.Popen wrapped to force stderr=DEVNULL on Chrome launch"
    )


# =============================================================================
# GrokClient - Browser automation via ai-dev-browser/CDP
# =============================================================================


class GrokClient(ResponseParser):
    """
    Grok Imagine browser automation client.

    Uses Chrome DevTools Protocol (via ai-dev-browser) for all
    Grok API operations. Automatically handles cookie loading, interactive
    login setup, Chrome lifecycle, and Cloudflare Turnstile.

    Usage:
        >>> async with GrokClient() as client:
        ...     posts = await client.list_posts(limit=10)
        ...     result = await client.create_video({"images": ["post:" + post_id]})

        >>> # Or use get_client() factory
        >>> from grok_web import get_client
        >>> async with get_client() as client:
        ...     posts = await client.list_posts()

    Performance:
        - First run: ~5s (launches Chrome, handles Cloudflare)
        - Subsequent runs: instant (reuses browser session)
        - Chrome stays open between script runs for fast batch processing
    """

    BASE_URL = "https://grok.com"

    def __init__(
        self,
        cookies: GrokCookies | None = None,
        config_path: Path | str | None = None,
        headless: bool = False,
        host: str | None = None,
        port: int | None = None,
        auto_launch: bool = True,
        ui_delay: float = 1.0,
        force_new_chrome: bool = False,
        profile: str | None = None,
        startup_timeout: float = 30.0,
        extra_chrome_args: list[str] | None = None,
        user_data_dir: str | Path | None = None,
        close_chrome: bool = True,
        transport: str = "cdp",
    ):
        """
        Initialize GrokClient.

        Args:
            cookies: GrokCookies instance. If None, loads from config (with
                    interactive setup if config is missing).
            config_path: Path to config file. Defaults to ~/.grok-config.json
            headless: Run browser in headless mode (default: False for debugging)
            host: Remote debugging host. Defaults to "127.0.0.1".
            port: Remote debugging port. None = auto-assigned by ai-dev-browser.
            auto_launch: If True (default), automatically launch Chrome if not running.
                        Set to False to only connect to existing Chrome.
            ui_delay: Multiplier for UI operation delays (default: 1.0).
                     Increase for slower connections, decrease for faster ones.
            force_new_chrome: If True, always launch new Chrome (skip reuse logic).
                     Use this in BrowserWorkerPool to avoid race conditions.
            profile: Chrome profile name for start_browser (default: "grok-chrome").
                     Worker pool uses per-worker profiles like "grok-chrome-w0".
            startup_timeout: Seconds to wait for Chrome to bind the debug port
                     on auto-launch (default: 30.0). Raise on slow/crowded
                     Windows machines or first-time profile init.
            extra_chrome_args: Additional Chrome command-line flags appended
                     to ai-dev-browser's defaults + the connector's
                     ``--disable-logging`` / ``--log-file=NUL`` defaults
                     (which silence Chrome's stderr to prevent the
                     long-running pipe-buffer-fill hang on Windows). Use
                     this only if you need Chrome flags beyond what
                     ai-dev-browser and connector already supply.

                     **Proxy users (China / restricted networks)**: Chrome
                     launched by ai-dev-browser passes ``--enable-automation``
                     which suppresses Chrome's auto-inheritance of the
                     Windows system proxy registry settings. If grok.com
                     gets ``ERR_CONNECTION_CLOSED`` even though
                     ``curl https://grok.com`` works (because Clash / V2Ray /
                     Surge is bound to a local HTTP proxy port), pass
                     the proxy via this kwarg::

                         get_client(extra_chrome_args=[
                             "--proxy-server=http://127.0.0.1:7897",
                         ])

                     Replace ``7897`` with your proxy's actual port.
            user_data_dir: Absolute path for Chrome's ``--user-data-dir``.
                     Default: ``~/.grok-web-connector/profiles/<profile>/``
                     — DELIBERATELY OUTSIDE ai-dev-browser's managed namespace
                     (``~/.ai-dev-browser/profiles/...``) so other agents'
                     ``browser_cleanup()`` calls cannot classify our Chrome
                     as an "orphan" and kill it. Persistent across runs by
                     profile name; safe under multi-agent concurrent use.
                     Pass an explicit path only if you want a specific
                     location for backups / inspection.
        """
        # Store for deferred loading in __aenter__
        self._provided_cookies = cookies
        self._config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH

        self.cookies: GrokCookies | None = None
        self._headless = headless
        self._browser = None
        self._tab = None
        self._initialized = False
        self._chrome_process = None  # Track Chrome process we launched
        self._reused_chrome = False  # True if we attached to an existing Chrome
        self._ui_delay = ui_delay
        # One-shot flag so create_image's "you're not persisting" nudge
        # fires at most once per client — avoids log spam on batch runs
        # where the caller has made an informed opt-out choice.
        self._persistence_hinted = False
        # Same for create_video / extend_video's "Grok auto-favorited
        # the source" nudge.
        self._favorite_pollution_hinted = False
        # 2026-05: Grok's frontend now clears the create_image gallery
        # state immediately after the last image lands (previously the
        # gallery stayed visible for hours of user browsing). Hint once
        # per client when create_image finishes without auto_favorite,
        # so callers who relied on manual browse + heart-button workflow
        # know to switch to auto_favorite=N.
        self._gallery_ephemeral_hinted = False

        # Snitch for x-statsig-id (populated passively from any grok.com request
        # seen on this tab). Used by direct REST submit to pass anti-bot check.
        self._statsig_snitch = None

        # Browser connection settings
        self._remote_host = host or DEFAULT_DEBUG_HOST
        self._remote_port = port  # None = let start_browser auto-assign
        self._auto_launch = auto_launch
        self._force_new_chrome = force_new_chrome
        # Close the Chrome WE launched on __aexit__ (default True) so sessions
        # don't orphan chrome.exe holding the profile lock. Set False to keep
        # it alive for cross-session reuse (batch); a reused/attached Chrome is
        # never closed regardless of this flag.
        self._close_chrome = close_chrome
        # transport="cdp" (default): launch/attach a managed automation Chrome.
        # transport="extension": drive the user's REAL Chrome via the
        # ai-dev-browser bridge extension (their profile/session/device-trust —
        # the high-trust path that avoids the automation-profile anti-bot
        # flagging behind BR#2). Single real browser: no BrowserWorkerPool
        # parallelism, a dedicated (AI-badged) automation tab, no cookie
        # injection (the real Chrome already carries the session).
        self._transport = str(transport or "cdp").lower()
        self._extension_mode = self._transport == "extension"
        self._ext_tab_target_id = None
        self._profile = profile
        self._startup_timeout = startup_timeout
        self._extra_chrome_args = list(extra_chrome_args) if extra_chrome_args else None
        # Resolved later in __aenter__ when profile_name is finalized; storing
        # the user's literal value (or None for "auto") here.
        self._user_data_dir = Path(user_data_dir).resolve() if user_data_dir else None

    async def _load_or_setup_cookies(self) -> GrokCookies:
        """Load cookies from config, or trigger interactive setup if missing."""
        from .exceptions import GrokConfigError

        try:
            config = load_config(self._config_path)
            return config["cookies"]
        except GrokConfigError:
            print("No valid Grok cookies found. Starting interactive login...")
            from .auth_manager import AuthManager

            auth = AuthManager(config_path=self._config_path)
            success = await auth.setup_auth(timeout_minutes=5, headless=False)

            if not success:
                raise GrokConfigError(
                    "Authentication setup failed.\n"
                    "Please run: python -m grok_web.auth_manager setup"
                ) from None

            config = load_config(self._config_path)
            return config["cookies"]

    @staticmethod
    def _reap_profile_chrome(user_data_dir: Path) -> int:
        """Namespace-scoped reap of stale chrome.exe holding OUR profile dir.

        Kills only Chrome processes whose command line references
        ``user_data_dir`` (never a blanket ``taskkill /IM chrome.exe`` — that
        would kill the user's real browser), then removes the profile's
        ``Singleton*`` lockfiles so a fresh launch can bind. Returns the number
        of processes killed. Best-effort — swallows all errors.
        """
        import contextlib
        import platform
        import subprocess

        udir = str(Path(user_data_dir))
        killed = 0
        try:
            if platform.system() == "Windows":
                # Match CommandLine containing our --user-data-dir path
                # (case-insensitive). Embed the path directly — `-args` after
                # `-Command` does NOT populate $args (that's `-File` only), so
                # a $args-based match silently ran against an empty path.
                esc = udir.replace("'", "''")
                ps = (
                    "$d='" + esc + "'.ToLower(); Get-CimInstance Win32_Process "
                    "-Filter \"name='chrome.exe'\" | Where-Object { $_.CommandLine "
                    "-and $_.CommandLine.ToLower().Contains($d) } | ForEach-Object "
                    "{ $_.ProcessId }"
                )
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                for line in out.stdout.splitlines():
                    pid = line.strip()
                    if pid.isdigit():
                        with contextlib.suppress(Exception):
                            subprocess.run(
                                ["taskkill", "/F", "/T", "/PID", pid],
                                capture_output=True,
                                timeout=10,
                            )
                            killed += 1
            else:
                import os
                import signal

                out = subprocess.run(
                    ["pgrep", "-f", udir], capture_output=True, text=True, timeout=10
                )
                for line in out.stdout.splitlines():
                    pid = line.strip()
                    if pid.isdigit():
                        with contextlib.suppress(Exception):
                            os.kill(int(pid), signal.SIGKILL)
                            killed += 1
        except Exception:
            pass
        # Remove the profile lockfiles that block a fresh launch.
        for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            with contextlib.suppress(Exception):
                (Path(user_data_dir) / lock).unlink()
        return killed

    def _launch_or_reuse_chrome(
        self,
        *,
        user_data_dir: Path,
        requested_port: int | None,
        headless: bool,
        extra_args: list[str],
        force_new: bool,
        startup_timeout: float,
    ) -> tuple[int, bool]:
        """Launch a Chrome with explicit user_data_dir, or reuse one already
        listening on requested_port.

        Replaces ai-dev-browser's `browser_start` so we can control
        ``--user-data-dir`` (which browser_start hardcodes inside its managed
        namespace). Returns ``(port, reused_bool)``.

        Reuse rule: only reuse when caller explicitly pinned a port AND that
        port is already accepting CDP connections AND we're not in
        force_new mode. We don't try to verify the listening Chrome's
        user_data_dir — if you point us at a port, we trust the port.
        """
        import time as _time

        from ai_dev_browser import (
            get_available_port,
            is_port_in_use,
            launch_chrome,
        )

        if requested_port is not None and is_port_in_use(port=requested_port) and not force_new:
            return requested_port, True

        port = requested_port if requested_port is not None else get_available_port(reuse=False)

        # If the requested port is taken by something we don't recognize and
        # caller asked for force_new, that's a hard error — don't silently
        # pick a different port.
        if requested_port is not None and is_port_in_use(port=requested_port):
            raise RuntimeError(
                f"Port {requested_port} is already in use. Cannot launch a "
                f"new Chrome on that port (force_new_chrome=True). Either "
                f"choose a different port or call browser_stop(port="
                f"{requested_port}) on whatever owns it."
            )

        import contextlib

        def _launch_and_wait(bind_port: int):
            """Launch Chrome and poll until its debug port binds. Returns the
            process on success; returns None if the process exited before
            binding (profile-lock symptom — caller may reap + retry)."""
            proc = launch_chrome(
                port=bind_port,
                headless=headless,
                user_data_dir=str(user_data_dir),
                extra_args=extra_args,
            )
            deadline = _time.time() + startup_timeout
            while _time.time() < deadline:
                if is_port_in_use(port=bind_port):
                    return proc
                if proc.poll() is not None:
                    return None  # exited before binding — likely profile lock
                _time.sleep(0.2)
            # Timed out — kill so its profile lockfile releases.
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()
            raise RuntimeError(
                f"Chrome started (PID {proc.pid}) but port {bind_port} not "
                f"listening after {startup_timeout}s — process killed to "
                f"release profile lockfile. Retry with startup_timeout=<larger> "
                f"if your environment is slow (Windows + main Chrome running, "
                f"first-time profile init, AV scanning, etc.)."
            )

        process = _launch_and_wait(port)
        if process is None:
            # The launched Chrome exited before binding — almost always a
            # stale same-profile chrome.exe (orphaned by a prior session that
            # didn't close it) holding the profile lock. Reap it (namespace-
            # scoped — only OUR profile dir, never a blanket kill) and retry
            # once. This is the auto-recovery for accumulated orphans.
            reaped = self._reap_profile_chrome(user_data_dir)
            logger.warning(
                "Chrome exited before binding port %d — reaped %d stale "
                "same-profile chrome.exe holding %s, retrying launch once.",
                port,
                reaped,
                user_data_dir,
            )
            _time.sleep(0.5)
            process = _launch_and_wait(port)
        if process is None:
            raise RuntimeError(
                f"Chrome exited before binding port {port} even after reaping "
                f"stale same-profile processes. Likely causes: insufficient "
                f"permissions on {user_data_dir}, or Chrome rejected a launch "
                f"flag. (Not orphan accumulation — that was auto-recovered.)"
            )
        self._chrome_process = process
        return port, False

    async def __aenter__(self):
        import asyncio

        from ai_dev_browser import cdp
        from ai_dev_browser.core.connection import connect_browser

        # Ensure Chrome's stderr is redirected to DEVNULL (not PIPE).
        # Idempotent — installs once per process.
        _patch_ai_dev_browser_chrome_stderr()

        # transport="extension": attach to the user's REAL Chrome via the
        # ai-dev-browser bridge extension instead of launching a managed one.
        if self._extension_mode:
            return await self._aenter_extension()

        # Load cookies (deferred from __init__)
        if self._provided_cookies is not None:
            self.cookies = self._provided_cookies
        else:
            self.cookies = await self._load_or_setup_cookies()

        # Ensure Chrome is running (auto-launch if needed).
        #
        # We BYPASS ai-dev-browser's `browser_start` here. browser_start places
        # Chrome under `~/.ai-dev-browser/profiles/...` (the "managed
        # namespace"); any other agent in the same OS account that calls
        # `browser_cleanup()` will scan that namespace, probe each Chrome's
        # debug port, and `_kill_process_tree` anything whose probe fails to
        # come back alive. Our long-running Chrome under fanout load can
        # easily miss a single probe — friendly fire kills it. Reproduced by
        # an expert workflow on 2026-05.
        #
        # Workaround: launch Chrome ourselves with `--user-data-dir` pointing
        # OUTSIDE the managed namespace (default: ~/.grok-web-connector/
        # profiles/<profile>). `_is_managed_profile()` returns False for our
        # path → `browser_cleanup()` skips us → cross-agent safe by default.
        # Caller doesn't need to change anything.
        actual_port = self._remote_port  # Default to requested port
        if self._auto_launch:
            try:
                profile_name = self._profile or GROK_CHROME_PROFILE
                user_data_dir = self._user_data_dir or (
                    Path.home() / ".grok-web-connector" / "profiles" / profile_name
                )
                user_data_dir.mkdir(parents=True, exist_ok=True)

                actual_port, reused = self._launch_or_reuse_chrome(
                    user_data_dir=user_data_dir,
                    requested_port=self._remote_port,
                    headless=self._headless,
                    extra_args=[
                        "--disable-logging",
                        "--log-file=NUL",
                        *(self._extra_chrome_args or []),
                    ],
                    force_new=self._force_new_chrome,
                    startup_timeout=self._startup_timeout,
                )
                self._reused_chrome = reused
                if reused:
                    logger.info(
                        f"Reusing Chrome on port {actual_port} "
                        f"(profile: {profile_name}, dir: {user_data_dir})"
                    )
                else:
                    logger.info(
                        f"Started new Chrome on port {actual_port} "
                        f"(profile: {profile_name}, dir: {user_data_dir})"
                    )
            except FileNotFoundError as e:
                raise GrokAPIError(str(e)) from e
            except (TimeoutError, RuntimeError) as e:
                # Chrome-start timeout remedies, ordered most-to-least
                # recoverable. Our floor is ai-dev-browser>=0.9.0 so
                # `startup_timeout` is always available to raise.
                raise GrokAPIError(
                    f"Chrome failed to start: {e}\n\n"
                    "Remedies (try in order):\n"
                    f"  1. Raise the port-bind timeout — current was "
                    f"{self._startup_timeout:.0f}s. Pass "
                    "startup_timeout=60 (or more) to GrokClient / "
                    "get_client(). Useful on slow/antivirus-heavy machines "
                    "or first-time profile init.\n"
                    "  2. Orphan chrome.exe processes may be locking the "
                    "profile dir. If Task Manager shows many chrome.exe "
                    "but netstat finds nothing on the debug port:\n"
                    "       taskkill /F /IM chrome.exe   (Windows)\n"
                    "       pkill -f chrome              (macOS/Linux)\n"
                    "     (ai-dev-browser 0.9.1+ will ship browser_cleanup() "
                    "as a safer, namespace-scoped alternative.)\n"
                    "  3. Reboot — reliably clears (1) and (2).\n"
                    "  4. If you repeatedly hit this on long-running "
                    "workers, pass close_chrome=True between sessions to "
                    "avoid orphan accumulation."
                ) from e

        # Store actual port (may differ from requested if auto-assigned)
        self._remote_port = actual_port

        # Connect to Chrome via ai-dev-browser (connects to existing instance)
        try:
            self._browser = await connect_browser(
                host=self._remote_host,
                port=actual_port,
            )
        except Exception as e:
            raise GrokAPIError(
                f"Failed to connect to Chrome at {self._remote_host}:{actual_port}: {e}"
            ) from e

        # Try to reuse existing grok.com tab, or use first available page tab
        self._tab = None
        try:
            targets = getattr(self._browser, "targets", None) or []
            # Filter for page targets only (not iframes, background_pages, etc.)
            page_targets = [t for t in targets if getattr(t, "type_", "") == "page"]
            for target in page_targets:
                url = getattr(target, "url", "") or ""
                if "grok.com" in url:
                    self._tab = target
                    break
            if self._tab is None and page_targets:
                self._tab = page_targets[0]
        except Exception:
            pass  # Fall through to create new tab

        if self._tab is None:
            self._tab = await self._browser.get("about:blank")

        # Inject a banner-killer that fires on every new document. Grok
        # serves a OneTrust cookie banner (id=onetrust-consent-sdk) as a
        # high-z-index bottom-right overlay; its hit-box covers the
        # 提交 submit button coords on typical desktop widths. CDP
        # Input.dispatchMouseEvent only sees hit-test results, not our
        # intended target, so the click is silently absorbed by the
        # banner — ProseMirror fills fine (DOM API, no coords) but
        # submit never triggers and create_image hangs to timeout.
        #
        # Kill the banner via Page.addScriptToEvaluateOnNewDocument so
        # it runs before React hydrates on every nav/reload, and via a
        # MutationObserver as a safety net if the banner remounts
        # asynchronously. Also run it once immediately in case we
        # reused a tab that already has the banner up.
        _banner_killer = r"""
        (() => {
            const MOD_TEXT_RE = /(moderat|inappropriate|policy|违反|违规|不当|审核|敏感)/i;
            const kill = () => {
                // OneTrust cookie banner — high-z overlay covering 提交 coords
                const ot = document.getElementById('onetrust-consent-sdk');
                if (ot) ot.remove();
                // Cookie/consent dialogs by text match
                document.querySelectorAll('[role="dialog"]').forEach(d => {
                    const t = (d.innerText || '');
                    if (t.includes('Cookie') || t.includes('隐私') || t.includes('同意')) {
                        d.remove();
                    }
                });
                // Moderation alerts/toasts. These persist across SPA
                // navigations after a moderated generation and can
                // overlap the 制作视频 / 提交 buttons on the next attempt,
                // causing create_video / create_image to silently fail
                // to find their click target on 4+ consecutive moderations.
                document.querySelectorAll('[role="alert"], [role="status"]').forEach(a => {
                    const t = (a.innerText || '');
                    if (MOD_TEXT_RE.test(t)) {
                        a.remove();
                    }
                });
            };
            kill();
            const start = () => {
                try {
                    const obs = new MutationObserver(kill);
                    obs.observe(document.body, {childList: true, subtree: true});
                } catch (e) { /* body not ready yet */ }
            };
            if (document.body) start();
            else document.addEventListener('DOMContentLoaded', start);
        })();
        """
        try:
            await self._tab.send(
                cdp.page.add_script_to_evaluate_on_new_document(source=_banner_killer)
            )
        except Exception as _e:
            logger.debug(f"banner-killer inject skipped (non-fatal): {_e}")
        # Also run on the current document in case we reused a tab.
        import contextlib

        with contextlib.suppress(Exception):
            await self._tab.evaluate(_banner_killer)

        # Set cookies via CDP before navigating to grok.com
        cookie_dict = self.cookies.to_dict()
        for name, value in cookie_dict.items():
            await self._tab.send(
                cdp.network.set_cookie(
                    name=name,
                    value=value,
                    domain=".grok.com",
                    path="/",
                    secure=True,
                    http_only=(name != "x-userid"),
                )
            )

        # Now navigate to grok.com with cookies already set
        await self._tab.get(f"{self.BASE_URL}/imagine")
        await asyncio.sleep(2)

        # Handle Cloudflare challenge if present.
        #
        # ai-dev-browser removed its built-in cloudflare_verify helper in
        # v0.8.0 (philosophy shift: "multimodal LLM + click primitive"
        # instead of heuristic wrappers). If the helper still exists
        # (<= 0.7.x), use it — most callers never see a CF challenge so
        # this is the smooth path. If the helper is gone, don't crash:
        # check for the challenge frame ourselves and surface it to the
        # caller so they can pass it manually and retry. Hard-failing the
        # entire get_client() on missing helper would break every caller
        # just because they upgraded ai-dev-browser.
        try:
            from ai_dev_browser.core.cloudflare import cloudflare_verify
        except ImportError:
            cloudflare_verify = None  # type: ignore[assignment]

        if cloudflare_verify is not None:
            result = await cloudflare_verify(self._tab, max_retries=15)
            if not result.get("verified"):
                raise GrokAuthError("Failed to bypass Cloudflare challenge")
        else:
            # Minimal detection: CF's Turnstile widget lives in an
            # iframe whose src contains "challenges.cloudflare.com".
            # If we find one, tell the caller — don't silently proceed,
            # downstream requests would just hang.
            cf_present = await self._tab.evaluate(
                r"""
                (() => {
                    const frames = document.querySelectorAll('iframe');
                    for (const f of frames) {
                        const src = f.getAttribute('src') || '';
                        if (src.includes('challenges.cloudflare.com')
                            || src.includes('/cdn-cgi/challenge-platform/')) {
                            return true;
                        }
                    }
                    // Heuristic text match for the full-page block page
                    const t = document.body ? document.body.innerText : '';
                    return /Verifying you are human|Cloudflare/i.test(t)
                        && /Checking your browser|需要验证|正在验证/.test(t);
                })()
                """
            )
            if cf_present:
                raise GrokAuthError(
                    "Cloudflare challenge detected on grok.com. The automation "
                    "Chrome can pass CF but Turnstile can take multiple tries "
                    "(CF scoring varies by IP / session freshness / load).\n\n"
                    "Remedies, in order:\n"
                    "  1. Click the Turnstile widget manually in the Chrome "
                    "window and give it 30-60s. If it keeps retrying, try a "
                    "different network or wait a few minutes — this is usually "
                    "transient.\n"
                    "  2. If (1) doesn't clear it (or you want to bypass the "
                    "widget entirely), paste a fresh cf_clearance from your "
                    "regular browser:\n"
                    "     a. Open grok.com in your normal Chrome/Firefox.\n"
                    "     b. DevTools → Application → Cookies → https://grok.com.\n"
                    "     c. Copy the cf_clearance Value column.\n"
                    "     d. Run:\n"
                    "          python -m grok_web.auth_manager refresh-cookies \\\n"
                    "              --cf-clearance '<paste_value>'\n"
                    "     e. Retry get_client(). sso / sso-rw / x-userid are kept.\n\n"
                    "  If sso / sso-rw also expired (check `python -m grok_web."
                    "auth_manager status`), run refresh-cookies without flags "
                    "for an interactive prompt to paste all four."
                )

        # Install passive x-statsig-id snitch. The frontend rotates this
        # header on every outbound API call; we cache the latest for
        # direct REST submits (e.g. create_video with file: references).
        from .actions.direct_rest import StatsigSnitch

        self._statsig_snitch = StatsigSnitch(self._tab)
        await self._statsig_snitch.install()

        self._initialized = True
        return self

    async def _aenter_extension(self):
        """Attach to the user's REAL Chrome via the ai-dev-browser bridge extension.

        High-trust path (transport="extension"): drives the user's own
        profile/session/device-trust — the antidote to the automation-profile
        anti-bot flagging behind BR#2. Opens a DEDICATED, "AI"-badged automation
        tab (the user's own tabs are never touched) and does NOT inject cookies
        (the real Chrome already carries the session). Single real browser, so
        no BrowserWorkerPool parallelism.
        """
        import asyncio
        import contextlib

        try:
            from ai_dev_browser.core.connection import connect_extension
        except ImportError as e:
            raise GrokAPIError(
                "transport='extension' needs ai-dev-browser >= 0.34 (the bridge "
                "extension transport). Upgrade: pip install -U "
                "'ai-dev-browser[cleanup]'. The default transport='cdp' works on "
                f"older versions. ({e})"
            ) from e

        try:
            self._browser = await connect_extension()
        except Exception as e:
            raise GrokAPIError(
                "transport='extension' could not attach to your real Chrome via "
                "the ai-dev-browser bridge extension. Make sure Chrome is running "
                "and the extension is loaded + enabled (chrome://extensions → "
                "Developer mode → Load unpacked → the ai-dev-browser extension "
                f"folder), then retry. Underlying error: {e}"
            ) from e

        # Never kill the user's real browser on exit; only close OUR tab.
        self._reused_chrome = True
        # Dedicated automation tab (extension "AI" badge) — browser.get() opens a
        # NEW tab, so the user's active tab is untouched.
        self._tab = await self._browser.get(f"{self.BASE_URL}/imagine")
        self._ext_tab_target_id = getattr(getattr(self._tab, "_target", None), "target_id", None)

        # Statsig snitch (needed for direct REST submits), same as the CDP path.
        from .actions.direct_rest import StatsigSnitch

        self._statsig_snitch = StatsigSnitch(self._tab)
        with contextlib.suppress(Exception):
            await self._statsig_snitch.install()

        await asyncio.sleep(2 * self._ui_delay)  # let /imagine hydrate
        self._initialized = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # Extension transport: close OUR automation tab (NEVER the user's real
        # browser or their tabs), then skip all the managed-Chrome teardown.
        # getattr guard: tests build clients via __new__ without __init__.
        if getattr(self, "_extension_mode", False):
            import contextlib

            from ai_dev_browser import cdp

            if self._browser is not None and getattr(self, "_ext_tab_target_id", None):
                with contextlib.suppress(Exception):
                    await self._browser.connection.send(
                        cdp.target.close_target(target_id=self._ext_tab_target_id)
                    )
            # Drop OUR driver connections to the local bridge (never the user's
            # Chrome). ai-dev-browser caches BrowserClient per host:port and
            # reuses it while `connection.closed` is False — a connection left
            # open here stays "not closed" after its event loop ends, so the next
            # asyncio.run() session reused it and failed "Event loop is closed".
            if self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close()
                self._browser = None
            self._initialized = False
            return
        # Auto-save cookies on successful exit (no exception)
        # Use timeout to avoid hanging if Chrome was already killed
        if exc_type is None and self._initialized and self._browser:
            try:
                import asyncio

                await asyncio.wait_for(self._auto_save_cookies(), timeout=5.0)
            except Exception:
                pass  # Ignore errors (Chrome may already be dead)

        # Disconnect from tab to release attached state.
        if self._tab:
            try:
                import asyncio

                await asyncio.wait_for(self._tab.disconnect(), timeout=5.0)
            except Exception:
                pass  # Ignore disconnect errors (including timeout)

        # Close the Chrome WE launched (default) so it doesn't orphan and hold
        # the profile lock — the accumulation bug. Skipped when close_chrome
        # is False (batch keep-alive) or when we ATTACHED to an existing Chrome
        # (never kill someone else's browser). A /T tree-kill on Windows also
        # takes the renderer children; POSIX terminate() lets them reap with
        # the parent.
        if self._close_chrome and self._chrome_process is not None and not self._reused_chrome:
            import contextlib
            import platform
            import subprocess

            proc = self._chrome_process
            with contextlib.suppress(Exception):
                if platform.system() == "Windows":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=10,
                    )
                else:
                    proc.terminate()
                proc.wait(timeout=5)
            self._chrome_process = None

    async def _auto_save_cookies(self) -> None:
        """Extract cookies from browser and save to config file."""
        try:
            all_cookies = await self._browser.cookies.get_all()

            # Extract the cookies we need
            cookie_dict = {}
            required = {"sso", "sso-rw", "x-userid", "cf_clearance"}

            for cookie in all_cookies:
                domain = getattr(cookie, "domain", "")
                name = getattr(cookie, "name", "")
                value = getattr(cookie, "value", "")

                if ("grok.com" in domain or "x.ai" in domain) and name in required:
                    cookie_dict[name] = value

            # Only save if we got all required cookies
            if all(cookie_dict.get(name) for name in required):
                fresh_cookies = GrokCookies(**cookie_dict)
                save_cookies(fresh_cookies, self._config_path)
                logging.debug(f"Auto-saved cookies to {self._config_path}")

        except Exception as e:
            # Don't fail the operation if cookie save fails
            logging.debug(f"Failed to auto-save cookies: {e}")

    async def _evaluate_with_recovery(self, js_code: str, **kwargs) -> str:
        """Evaluate JS with auto-recovery on ExceptionDetails.

        When Chrome returns ExceptionDetails (execution context destroyed),
        reloads the page and retries once.
        """
        import asyncio

        result = await self._tab.evaluate(js_code, **kwargs)
        if isinstance(result, str):
            return result

        # ExceptionDetails - execution context is dead, recover
        logger.warning(
            f"ExceptionDetails from tab.evaluate(), recovering browser state "
            f"(got {type(result).__name__})"
        )
        await self._tab.get(f"{self.BASE_URL}/imagine")
        await asyncio.sleep(2)

        result = await self._tab.evaluate(js_code, **kwargs)
        if not isinstance(result, str):
            raise GrokAPIError(
                f"Browser evaluation failed after recovery. Received: {type(result).__name__}."
            )
        return result

    # ai-dev-browser's extension bridge (ext_bridge.py, <= v0.38.1) serves its
    # WebSocket at the websockets default max_size of 1 MiB: an evaluate result
    # bigger than that — a 100-post /rest/media/post/list page is ~1.2 MB —
    # closes the socket ("extension disconnected"). Slices of this many UTF-16
    # units stay well under the cap even after JSON escaping / multi-byte UTF-8.
    _EXTENSION_EVAL_CHUNK_CHARS = 150_000

    async def _evaluate_large_result(self, js_code: str) -> str:
        """Evaluate a ``Promise<string>`` expression and pull the string back in
        slices — the extension-transport counterpart of
        :meth:`_evaluate_with_recovery` for responses that can exceed the
        bridge's message cap. Drop once the bridge lifts its cap.
        """
        import contextlib
        import json as json_module
        import uuid

        key = json_module.dumps(f"__gwc_result_{uuid.uuid4().hex}")
        length_str = await self._evaluate_with_recovery(
            f"(async () => {{ const s = await {js_code.strip()}; "
            f"window[{key}] = s; return String(s.length); }})()",
            await_promise=True,
            return_by_value=True,
        )
        total = int(length_str)
        parts: list[str] = []
        pos = 0
        try:
            while pos < total:
                # "<end>:<slice>" — JS picks the end index so a slice never
                # splits a UTF-16 surrogate pair (emoji in prompts).
                raw = await self._tab.evaluate(
                    "((k, a, n) => { const s = window[k]; let e = Math.min(a + n, s.length);"
                    " const c = s.charCodeAt(e - 1);"
                    " if (e < s.length && c >= 0xD800 && c <= 0xDBFF) e -= 1;"
                    " return e + ':' + s.slice(a, e); })"
                    f"({key}, {pos}, {self._EXTENSION_EVAL_CHUNK_CHARS})",
                    return_by_value=True,
                )
                if not isinstance(raw, str) or ":" not in raw:
                    raise GrokAPIError(
                        "Browser evaluation lost the stashed response mid-read "
                        f"(extension transport; got {type(raw).__name__}).",
                        retryable=True,
                    )
                end_str, chunk = raw.split(":", 1)
                parts.append(chunk)
                pos = int(end_str)
        finally:
            with contextlib.suppress(Exception):
                await self._tab.evaluate(f"delete window[{key}]")
        return "".join(parts)

    async def _evaluate_string(self, js_code: str) -> str:
        """Evaluate a ``Promise<string>`` expression, transport-aware.

        ONE place decides how a page-context result comes back: the extension
        bridge drops any message over ~1 MiB (a REST list page, a downloaded
        video's base64), so extension transport pulls the string in slices
        while CDP keeps the one-shot evaluate.
        """
        if getattr(self, "_extension_mode", False):
            return await self._evaluate_large_result(js_code)
        return await self._evaluate_with_recovery(js_code, await_promise=True, return_by_value=True)

    async def _wait_for_selector(
        self,
        selector: str,
        timeout: float = 30.0,
        interval: float = 0.25,
    ) -> bool:
        """Poll for a CSS selector to match a DOM element.

        Grok's Imagine panel hydrates on a lazy path — a fixed
        ``sleep(N)`` after navigation races the mount and intermittently
        returns null from ``querySelector``. Poll until the element
        appears or the timeout elapses. Returns ``True`` if found.
        """
        import asyncio

        escaped = selector.replace("\\", "\\\\").replace("'", "\\'")
        js = f"!!document.querySelector('{escaped}')"
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                found = await self._tab.evaluate(js)
            except Exception:
                found = False
            if found:
                return True
            await asyncio.sleep(interval)
        return False

    async def _api_request(
        self,
        method: str,
        endpoint: str,
        json_data: dict | None = None,
    ) -> dict[str, Any]:
        """Make authenticated request via browser fetch.

        Includes required headers that Grok expects:
        - x-xai-request-id: UUID for request tracking
        - x-statsig-id: for feature flags (from localStorage)
        """
        import json as json_module
        import uuid

        url = f"{self.BASE_URL}{endpoint}"
        payload_str = json_module.dumps(json_data) if json_data else "null"

        # Generate request ID like the browser does
        request_id = str(uuid.uuid4())

        # Get statsig ID from localStorage, fallback to default
        statsig_id = await self._tab.evaluate("""
            (() => {
                var keys = ['STATSIG_LOCAL_STORAGE_STABLE_ID', 'statsig_stable_id'];
                for (var key of keys) {
                    var val = localStorage.getItem(key);
                    if (val) return val;
                }
                return '';
            })()
        """)
        if not statsig_id:
            statsig_id = DEFAULT_STATSIG_ID

        # Escape the payload for embedding in JS string
        payload_escaped = payload_str.replace("\\", "\\\\").replace("'", "\\'")

        # Build headers matching browser behavior
        headers_js = f"""{{
            "Content-Type": "application/json",
            "x-xai-request-id": "{request_id}",
            "x-statsig-id": "{statsig_id}"
        }}"""

        # GET/HEAD requests must NOT carry a body (fetch throws otherwise).
        body_line = "" if method.upper() in ("GET", "HEAD") else f"body: '{payload_escaped}',"
        js_code = f"""
        (async () => {{
            const resp = await fetch("{url}", {{
                method: "{method.upper()}",
                headers: {headers_js},
                {body_line}
                credentials: "include"
            }});
            const text = await resp.text();
            return JSON.stringify({{status: resp.status, body: text}});
        }})()
        """

        result_str = await self._evaluate_string(js_code)

        result = json_module.loads(result_str)

        if result["status"] in (401, 403):
            if "Just a moment" in result["body"]:
                raise GrokAuthError("Cloudflare challenge detected in API response")
            raise GrokAuthError(f"Request blocked ({result['status']})")

        if result["status"] == 404:
            raise GrokNotFoundError("Resource not found")

        if result["status"] >= 400:
            raise GrokAPIError(f"API error: {result['status']}")

        try:
            return json_module.loads(result["body"])
        except ValueError:
            return {}

    async def _fetch_video_duration(self, video_id: str) -> tuple[int | None, float | None]:
        """Look up (duration_s, cumulative_duration_s) from Grok REST.

        Runs after create_video / extend_video returns so callers see
        authoritative length fields on the result objects without doing
        an extra GET themselves. Non-fatal on any lookup error —
        returns (None, None), caller treats that as "unknown".

        Cumulative = ``videoExtensionStartTime + videoDuration`` on the
        new video's post metadata. For a fresh create_video (no parent
        chain), videoExtensionStartTime is null and cumulative == duration.
        """
        try:
            d = await self.get_post_details(video_id)
        except Exception:
            return None, None
        rd = (d.raw_data or {}).get("post", d.raw_data or {})
        dur = rd.get("videoDuration")
        if dur is None:
            return None, None
        try:
            dur_int = int(dur)
        except (TypeError, ValueError):
            return None, None
        start = rd.get("videoExtensionStartTime")
        cumulative: float = float(start) + dur_int if start is not None else float(dur_int)
        return dur_int, cumulative

    async def _asset_request_head(self, asset_url: str) -> int:
        """Return Content-Length for an asset URL via a page-initiated
        HEAD request.

        Implementation: ``tab.evaluate("fetch(url, {method: 'HEAD'})")``
        inside the active grok.com tab. Grok serves video assets from
        two different hosts with different auth policies:

        * ``imagine-public.x.ai/imagine-public/share-videos/...`` —
          public CDN, returns ``Access-Control-Allow-Origin: *``,
          works with any credential mode.
        * ``assets.grok.com/users/<uid>/generated/...`` — authenticated
          signed URL, returns 403 unless the request includes the
          grok.com session cookie. Since it's a cross-origin fetch
          from the grok.com tab, the browser needs an explicit
          ``credentials: 'include'`` to attach cookies.

        We try the public-friendly mode first (cheap), fall back to
        ``include`` for signed URLs. Matches the same-pattern retry
        already used by ``_download_video_by_url`` in v0.13.7.

        Why this matters vs. the old CDP ``Network.loadNetworkResource``
        implementation:

        1. **No resource leak under batch load.**
           ``loadNetworkResource`` downloads the *full body* (several
           MB for a .mp4), holds a CDP network slot for the duration,
           and — critically — cannot be cancelled if the Python side
           times out. Accumulate ~200 such calls in a long-lived client
           and Chrome refuses new CDP WebSocket upgrades with HTTP 500.
           Page-context HEAD returns headers only and cleans up
           trivially via standard browser fetch lifecycle.
        2. **No Cloudflare fingerprint escalation.**
           CDP-injected fetches don't share the page's TLS fingerprint;
           repeated calls look bot-like and CF ramps challenge severity
           to the point that fresh-Chrome launches start failing. A
           page-initiated fetch on the real user origin is
           indistinguishable from a ``<video>`` tag's natural prefetch.
        3. **Works with ai-dev-browser >= 0.8.**
           The old path uses ``cdp.network.load_network_resource``;
           the new path uses only ``tab.evaluate``, so it has no
           dependency on CDP command surface stability.

        Callers that hit rate limits / slow CDN edges should see a
        clean ``GrokAPIError`` with elapsed time; HEAD requests don't
        hang Chrome even on a dead URL because fetch respects the
        ``AbortSignal.timeout`` we pass in.
        """
        import asyncio
        import json as _json

        PER_CALL_TIMEOUT_MS = 15000  # 15s per call; fetch aborts cleanly

        async def _try_head(credentials: str) -> dict:
            """Run one HEAD with the given credentials mode. Returns
            ``{ok, status, length, type}`` on a network-level success
            (including 4xx/5xx) or ``{ok: False, error}`` on fetch
            abort / DOMException.
            """
            js = r"""
                (async () => {
                    try {
                        const r = await fetch(__URL__, {
                            method: 'HEAD',
                            credentials: __CREDS__,
                            signal: AbortSignal.timeout(__TIMEOUT__),
                        });
                        return JSON.stringify({
                            ok: true,
                            status: r.status,
                            length: r.headers.get('content-length'),
                            type: r.headers.get('content-type'),
                        });
                    } catch (e) {
                        return JSON.stringify({
                            ok: false,
                            error: (e && e.name) ? e.name + ': ' + e.message : String(e),
                        });
                    }
                })()
            """
            js = (
                js.replace("__URL__", _json.dumps(asset_url))
                .replace("__CREDS__", _json.dumps(credentials))
                .replace("__TIMEOUT__", str(PER_CALL_TIMEOUT_MS))
            )
            raw = await self._tab.evaluate(js, await_promise=True)
            return _json.loads(raw) if isinstance(raw, str) else (raw or {})

        t0 = asyncio.get_event_loop().time()
        try:
            # Strategy 1: default-ish credentials (omit). Fast path for
            # imagine-public.x.ai which returns ACAO:* and doesn't
            # care about cookies.
            data = await _try_head("omit")

            # Strategy 2: if the CDN said 403/401, retry with
            # credentials:'include' so cookies flow cross-origin. This
            # is the path assets.grok.com's signed URLs need.
            if isinstance(data, dict) and data.get("ok") and data.get("status") in (401, 403):
                logger.debug(
                    "[asset_head] %s returned %s under omit; retrying with credentials=include",
                    asset_url[:80],
                    data.get("status"),
                )
                data2 = await _try_head("include")
                if isinstance(data2, dict) and data2.get("ok"):
                    data = data2

            if not data or not data.get("ok"):
                err = (data or {}).get("error", "unknown") if isinstance(data, dict) else "unknown"
                elapsed = asyncio.get_event_loop().time() - t0
                raise GrokAPIError(
                    f"Page-context HEAD failed after {elapsed:.1f}s. URL: {asset_url}, Error: {err}"
                )

            status = data.get("status")
            if status == 403:
                raise GrokAuthError(
                    f"Asset access denied (403) after trying both omit + "
                    f"include credential modes. URL: {asset_url}. If this "
                    f"just started happening, your grok.com session cookies "
                    f"may have expired — sign out and back in on the web UI, "
                    f"then retry."
                )
            if status and status >= 400:
                raise GrokAPIError(f"Asset request failed: HTTP {status}")

            length = data.get("length")
            if length is None:
                raise GrokAPIError(f"No Content-Length header in HEAD response for {asset_url}")
            try:
                return int(length)
            except (TypeError, ValueError) as e:
                raise GrokAPIError(f"Non-integer Content-Length {length!r} for {asset_url}") from e
        except (GrokAPIError, GrokAuthError):
            raise
        except Exception as e:  # noqa: BLE001
            elapsed = asyncio.get_event_loop().time() - t0
            raise GrokAPIError(
                f"Page-context HEAD failed after {elapsed:.1f}s. URL: {asset_url}, Error: {e}"
            ) from e

    # =========================================================================
    # API Methods (business logic using the I/O primitives above)
    # =========================================================================

    async def list_posts(
        self,
        limit: int | None = 40,
        source: str | None = "favorites",
        include_raw_data: bool = False,
        safe_for_work: bool = True,
        media_type: str | None = None,
    ) -> list[PostSummary]:
        """Use when: enumerating LIKED / favorited posts with per-post metadata.

        Each PostSummary already carries ``is_root_user_uploaded`` — filter an
        img2vid batch on it here (one call, zero generations) instead of a
        generation or a :meth:`get_post_details` per source. Scope limits:
        ``limit`` defaults to 40 — pass ``limit=None`` to walk every page; your
        own 2026 Imagine creations are NOT listed here (see
        :meth:`list_generations`, whose items don't carry the flag).

        Args:
            limit: Maximum number of posts to return, or None for all.
                Pagination is handled automatically via cursor. With
                ``media_type`` set this is the count of MATCHING posts.
            source: Filter by source type:
                - "favorites": Your saved/favorited posts (default)
                - a raw Grok enum, e.g. "MEDIA_POST_SOURCE_LIKED" (passed through)
                - None: All public posts
            include_raw_data: Include raw API response in each PostSummary
            media_type: Keep only image or video posts — ``"image"`` /
                ``"video"`` (or the raw ``"MEDIA_POST_TYPE_IMAGE"`` /
                ``"MEDIA_POST_TYPE_VIDEO"``); None = both. Filtered
                CLIENT-SIDE — Grok's list endpoint ignores a server-side
                media-type filter (verified), so pages are fetched in full
                and filtered here.
            safe_for_work: When False, sets Grok's ``safeForWork: false``
                filter parameter to match what the Grok web UI sends by
                default. Empirically this does NOT broaden the result
                set vs ``safe_for_work=True`` for the
                ``source="favorites"`` filter — both return identical
                lists. Exposed so the connector matches UI request
                shape, and in case future Grok-side filter behavior
                differentiates them. Don't rely on this to unlock
                enumeration of NSFW user-generated content — that
                channel hasn't been found.

        Failure:
            * Session blocked (401/403, Cloudflare challenge) →
              :class:`GrokAuthError` (retryable=False — re-authenticate first).
        """
        # Map user-friendly source names to API values
        api_source = source
        if source == "favorites":
            api_source = "MEDIA_POST_SOURCE_LIKED"

        # Map user-friendly media_type to Grok's enum (client-side filter).
        want_type: str | None = None
        if media_type:
            mt = str(media_type).lower()
            want_type = {
                "image": "MEDIA_POST_TYPE_IMAGE",
                "video": "MEDIA_POST_TYPE_VIDEO",
                "media_post_type_image": "MEDIA_POST_TYPE_IMAGE",
                "media_post_type_video": "MEDIA_POST_TYPE_VIDEO",
            }.get(mt, media_type)

        filter_data: dict[str, Any] = {}
        if api_source:
            filter_data["source"] = api_source
        if not safe_for_work:
            # Match the UI's default for non-SFW environments. Grok's
            # bulk listing filters NSFW out unless this is explicitly
            # false. Without it, user-generated NSFW content is invisible
            # via this enumeration even if it's the user's own posts.
            filter_data["safeForWork"] = False

        posts: list[PostSummary] = []
        cursor: str | None = None

        while True:
            # When filtering client-side (media_type), fetch full pages —
            # len(posts) counts only MATCHING posts, so limit-based page sizing
            # would under-fetch.
            if limit is None or want_type:
                page_limit = 2000
            else:
                page_limit = min(limit - len(posts), 2000)
            json_data: dict[str, Any] = {"limit": page_limit, "filter": filter_data}
            if cursor:
                json_data["cursor"] = cursor

            data = await self._api_request("POST", MEDIA_POST_LIST_ENDPOINT, json_data)

            page_posts = data.get("posts", [])
            if not page_posts:
                break

            for item in page_posts:
                try:
                    summary = self._parse_post_summary(item, include_raw_data=include_raw_data)
                except Exception:
                    continue
                if want_type and summary.media_type != want_type:
                    continue
                posts.append(summary)

            if limit is not None and len(posts) >= limit:
                break

            cursor = data.get("nextCursor", "")
            if not cursor:
                break

        return posts if limit is None else posts[:limit]

    async def list_generations(
        self,
        limit: int | None = 100,
        media_type: str | None = None,
        max_conversations: int = 300,
    ) -> list["GenerationMedia"]:
        """Use when: enumerating the user's OWN generated media (images/videos).

        ``list_posts`` reads the LEGACY ``/rest/media/post/list`` surface, which
        holds only LIKED posts — a user's own 2026 Imagine creations are
        INVISIBLE to it. Those live under the 2026 canvas/conversation model:
        this walks ``GET /rest/app-chat/conversations`` -> per-conversation
        ``.../{id}/responses`` and deep-scans each response for Grok-hosted
        media URLs (classified image/video/audio by extension, so a video is
        caught whichever field carries it). Returns newest-first.

        Args:
            limit: Max media items to return (None = all found). Newest first.
            media_type: Keep only ``'image'`` / ``'video'`` / ``'audio'``;
                None = all.
            max_conversations: Safety cap on how many conversations to scan
                (each is one extra REST call).

        Returns:
            list[GenerationMedia] — each has ``url``, ``media_type``,
            ``asset_id`` (the download-filename id, for resolving a downloaded
            file back to its source — see :meth:`find_generation_by_id`),
            ``conversation_id``, ``response_id``, ``created_at``.

        Failure:
            * A single conversation's ``/responses`` failing is skipped (best
              effort) rather than aborting the whole enumeration.
            * IMPORTANT — ``GET /rest/app-chat/conversations`` is WINDOWED to the
              most recent page (~12 on the dev account) with NO cursor exposed as
              of 2026-08, so this enumeration only sees recent conversations. To
              resolve a SPECIFIC older generation (e.g. a downloaded
              ``grok-video-<id>.mp4``), do NOT rely on this — fetch it directly by
              its conversationId via :meth:`get_conversation_media` /
              :meth:`find_generation_by_id`, which have no such window.
        """
        from ._internal import (
            APP_CHAT_CONVERSATIONS_ENDPOINT,
            extract_generation_media,
        )

        want = str(media_type).lower() if media_type else None

        convo_data = await self._api_request(
            "GET", f"{APP_CHAT_CONVERSATIONS_ENDPOINT}?pageSize={max_conversations}"
        )
        conversations = convo_data.get("conversations", []) if isinstance(convo_data, dict) else []

        items: list[dict] = []
        for convo in conversations[:max_conversations]:
            conv_id = convo.get("conversationId") or convo.get("id")
            if not conv_id:
                continue
            try:
                resp_data = await self._api_request(
                    "GET", f"{APP_CHAT_CONVERSATIONS_ENDPOINT}/{conv_id}/responses"
                )
            except GrokAPIError:
                continue
            items.extend(extract_generation_media(resp_data, conv_id))

        if want:
            items = [it for it in items if it["media_type"] == want]

        # Newest first (createTime is ISO-8601, so lexical sort == chronological).
        items.sort(key=lambda it: it.get("created_at") or "", reverse=True)
        if limit is not None:
            items = items[:limit]
        return [GenerationMedia(**it) for it in items]

    async def get_conversation_media(
        self, conversation_id: str, media_type: str | None = None
    ) -> list["GenerationMedia"]:
        """Use when: you have a conversationId and want all media generated in it.

        The id in a downloaded ``grok-video-<id>.mp4`` filename is a
        **conversationId** — NOT a post id (``/rest/media/post/get`` 404s it) and
        NOT a single asset id. This fetches ``GET /rest/app-chat/conversations/
        {id}/responses`` DIRECTLY by id and extracts every Grok-hosted media
        asset. Crucially this works even for conversations that are NOT in the
        windowed ``/conversations`` list (:meth:`list_generations` only sees the
        most recent page; a by-id fetch has no such limit — verified live 2026-08
        resolving downloads whose conversations were months old).

        A conversation usually holds MANY generations (seen: 2–37 videos), so to
        pick the exact video a specific file came from, size-match the local file
        against the returned items (or use :meth:`find_generation_by_id` with
        ``size=``).

        Args:
            conversation_id: A conversationId, or anything it can be extracted
                from — a ``grok-video-<id>.mp4`` filename, a bare id, or a URL.
            media_type: Keep only ``'image'`` / ``'video'`` / ``'audio'``; None = all.

        Returns:
            list[GenerationMedia] (newest-first) with ``url``, ``media_type``,
            ``asset_id``, ``conversation_id``, ``response_id``, ``created_at``,
            and — from Grok's rich asset metadata — ``size`` (byte size, so you
            can size-match WITHOUT a HEAD request) and ``hd_url`` (the 1080p HD
            re-encode for videos that have one; HEAD it to size-match an
            ``{id}_1080_hd.mp4`` download).

        Failure:
            * Unknown / inaccessible conversationId -> GrokNotFoundError (404).
        """
        from ._internal import (
            APP_CHAT_CONVERSATIONS_ENDPOINT,
            extract_generation_media,
            normalize_asset_id,
        )

        cid = normalize_asset_id(conversation_id)
        resp = await self._api_request("GET", f"{APP_CHAT_CONVERSATIONS_ENDPOINT}/{cid}/responses")
        items = extract_generation_media(resp, cid)
        want = str(media_type).lower() if media_type else None
        if want:
            items = [it for it in items if it["media_type"] == want]
        items.sort(key=lambda it: it.get("created_at") or "", reverse=True)
        return [GenerationMedia(**it) for it in items]

    async def find_generation_by_id(
        self, asset_id: str, size: int | None = None
    ) -> "GenerationMedia | None":
        """Use when: resolving a downloaded media file back to its source.

        A ``grok-video-<id>.mp4`` download-filename id (or bare id / URL) 404s on
        ``/rest/media/post/get`` — because it is a **conversationId**, not a post
        or asset id. Resolution strategy:

        1. Fetch that conversation directly (:meth:`get_conversation_media`).
        2. If ``size`` (the local file's byte length) is given, return the video
           whose asset size EXACTLY matches — this pins the exact file even when
           the conversation holds many generations (the reliable path; verified
           live to exact-match every file in a real 22-download backlog).
        3. Else if the conversation has exactly one video, return it.
        4. Else fall back to matching ``asset_id`` against enumerable generations
           (:meth:`list_generations`) — for when the id really is an asset id.

        Args:
            asset_id: Download filename / bare id / URL (a conversationId or an
                asset id).
            size: Optional local file size in bytes — pass it whenever the id is
                a conversationId (the usual case) so the exact video is picked.

        Returns:
            The matching GenerationMedia, or None. When the id is a conversationId
            with multiple videos and no ``size`` is given, returns None (the match
            is ambiguous — call :meth:`get_conversation_media` and size-match).
        """
        from ._internal import normalize_asset_id

        target = normalize_asset_id(asset_id)

        # (1) The id is usually a conversationId — fetch it directly.
        try:
            media = await self.get_conversation_media(target)
        except GrokAPIError:
            media = []
        if media:
            # The id was actually an asset id present in this conversation.
            for m in media:
                if m.asset_id and normalize_asset_id(m.asset_id) == target:
                    return m
            videos = [m for m in media if m.media_type == "video"] or media
            # (2) size-match pins the exact video.
            if size is not None:
                # (2a) Metadata byte size — NO HEAD (Grok's sizeBytes).
                for m in videos:
                    if m.size is not None and m.size == size:
                        return m
                # (2b) HD 1080 re-encode ('{id}_1080_hd.mp4' downloads) has
                # different bytes and no metadata size — HEAD it. Also HEAD the
                # base when metadata size was absent (fallback-extracted media).
                for m in videos:
                    if m.size is None:
                        try:
                            if await self.get_asset_file_size(m.url) == size:
                                return m
                        except Exception:
                            pass
                    if m.hd_url:
                        try:
                            if await self.get_asset_file_size(m.hd_url) == size:
                                return m  # download is this generation's HD variant
                        except Exception:
                            pass
            # (3) unambiguous single video.
            elif len(videos) == 1:
                return videos[0]

        # (4) Fall back to enumeration by asset id.
        for m in await self.list_generations(limit=None):
            if m.asset_id and normalize_asset_id(m.asset_id) == target:
                return m
        return None

    async def get_post_details(self, post_id: str) -> PostDetails:
        """Use when: you have ONE post id and need its record.

        Returns a PostDetails: ``original_post_id`` is the IMMEDIATE parent
        (None at the root), ``children`` the immediate children, and
        ``is_root_user_uploaded`` (on the post and each child) says upfront
        whether generating FROM it hits Grok's stricter uploaded-photo
        moderation. For many posts use :meth:`list_posts` (same flag, one
        call); to walk the lineage to the root use :meth:`get_post_ancestry`.

        Failure:
            * Post deleted, or not resolvable by REST (some edit-chain roots
              exist only in the UI) → :class:`GrokNotFoundError`
              (retryable=False) — when pre-filtering stored ids, skip it.
            * Session blocked (401/403) → :class:`GrokAuthError`.
        """
        data = await self._api_request("POST", MEDIA_POST_GET_ENDPOINT, {"id": post_id})
        post_data = data.get("post", data)
        return self._parse_post_details(post_data, post_id, raw_data=data)

    async def get_post_ancestry(self, post_id: str, max_depth: int = 32) -> list[PostDetails]:
        """Walk a post's edit lineage up to the ROOT — use when you have a
        DERIVED post (e.g. a video) and need its SOURCE (the root image), or the
        full chain between them. Returns the ANCESTORS root-first; the queried
        post is NOT included, so ``ancestry[0]`` is the root source and ``[]``
        means ``post_id`` is already a root (e.g. a txt2vid / txt2img).

        Grok links its edit tree by ``originalPostId`` (immediate parent, None
        at root); this walks those links via :meth:`get_post_details`, guarding
        against cycles and capping at ``max_depth``. Costs one REST read per
        level.

        Args:
            post_id: The post to walk up from (any image or video post id).
            max_depth: Safety cap on chain length (default 32).

        Returns:
            list[PostDetails]: ancestors ordered root-first → immediate-parent
            last. Empty list if ``post_id`` is a root (no parent).

        Failure:
            * ``post_id`` (or a link in the chain) not found → GrokAPIError
              from get_post_details; the chain returned so far is discarded.
        """
        ancestry: list[PostDetails] = []
        seen: set[str] = {post_id}
        details = await self.get_post_details(post_id)
        parent_id = details.original_post_id
        while parent_id and parent_id not in seen and len(ancestry) < max_depth:
            seen.add(parent_id)
            parent = await self.get_post_details(parent_id)
            ancestry.append(parent)
            parent_id = parent.original_post_id
        ancestry.reverse()  # root first, immediate parent last
        return ancestry

    async def check_video_moderated(self, video_id: str) -> bool:
        """Use when: you need the POST-RENDER moderation verdict for a video you didn't generate with ``verify_final=True``.

        Returns a bare bool — it can't tell ordinary moderation from the
        uploaded-source hard stop. When generating, prefer
        ``verify_final=True``: the result's ``moderated`` then includes this
        verdict and ``moderation_kind`` classifies it, with no second call.

        Unlike the ``moderated`` field on ``VideoGenerationResult`` — which
        only reflects the immediate NDJSON response from the generation
        endpoint — this consults ``/rest/media/post/get`` which is updated
        with the post-render moderation verdict. Use this after
        ``create_video()`` to catch videos that *passed* initial prompt/ref
        moderation but were blocked by post-render content review.

        Detection signals (any one → moderated):

        - ``mediaUrl`` is empty on the post or its first child video
          (non-moderated finished videos always have a populated URL)
        - ``thumbnailImageUrl`` contains the fixed moderated-placeholder
          image UUID (``MODERATED_THUMBNAIL_UUID``)

        Args:
            video_id: UUID returned by ``create_video()`` (or equivalently
                ``VideoGenerationResult.video_id``).

        Returns:
            True if Grok moderated the final video, False otherwise.

        Example:
            >>> result = await client.create_video({"images": paths, "prompt": "..."})
            >>> if not result.moderated and await client.check_video_moderated(result.video_id):
            ...     # post-render moderation caught it — retry with different frames
            ...     ...

        Failure:
            * ``video_id`` not found → :class:`GrokNotFoundError` (retryable=False).
        """
        data = await self._api_request("POST", MEDIA_POST_GET_ENDPOINT, {"id": video_id})
        post = data.get("post", data)

        def _is_moderated_obj(obj: dict) -> bool:
            if not obj.get("mediaUrl"):
                return True
            thumb = obj.get("thumbnailImageUrl") or ""
            return MODERATED_THUMBNAIL_UUID in thumb

        # Check the root post; if it has child videos, also check the first
        # one (for upload2vid the root is the container and the video sits
        # under videos[0] / childPosts).
        if _is_moderated_obj(post):
            return True
        videos = post.get("videos") or []
        return bool(videos and _is_moderated_obj(videos[0]))

    async def wait_for_video_completion(
        self, params, *legacy_args, **legacy_kwargs
    ) -> VideoGenerationResult:
        """Poll Grok's REST until an in-flight video finishes rendering.

        Canonical shape (v0.19.0+) — dict-style::

            await client.wait_for_video_completion({
                "video_id": "abc-123",
                "timeout": 600,
            })

        Use this when :meth:`create_video` or :meth:`extend_video`
        returned a result with ``in_progress == True`` — i.e. the local
        polling timeout fired before Grok finished, but the video is
        still being generated on the server. Avoids re-submitting the
        whole job (which would burn another queue slot + statsig quota).

        Polls ``/rest/media/post/get`` every ``poll_interval`` seconds,
        treating a populated ``mediaUrl`` without the moderated-placeholder
        thumbnail as success.

        Args:
            params: Dict with keys from WAIT_FOR_COMPLETION_KEYS (see
                grok_web.schema). ``video_id`` is required. Per-key
                descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            A synthesized ``VideoGenerationResult`` with ``progress=100``
            and the authoritative ``duration_s`` / ``parent_post_id`` /
            ``source_post_id`` from the finished post.

        Raises:
            GrokAPIError: If Grok moderated the video post-render, or if
                polling exceeded ``timeout`` before completion.
            TypeError: If ``params`` is not a dict (or, for the
                deprecated positional form, a ``video_id`` string), or
                if ``video_id`` is missing.

        Example:
            >>> result = await client.create_video({"images": [...], "prompt": "..."})
            >>> if result.in_progress:
            ...     # Server was still generating when we gave up — wait it out.
            ...     result = await client.wait_for_video_completion({
            ...         "video_id": result.video_id, "timeout": 600,
            ...     })
            >>> assert result.is_complete and not result.moderated

        Legacy form (deprecated v0.19.0, removed v0.20.0)::

            await client.wait_for_video_completion(video_id, timeout=600)

        Still works but emits ``DeprecationWarning``.
        """
        import warnings

        from .schema import WAIT_FOR_COMPLETION_KEYS, validate_params

        if isinstance(params, str):
            warnings.warn(
                "wait_for_video_completion(video_id, ...) positional/kwarg "
                "form is deprecated since v0.19.0; use "
                "wait_for_video_completion({'video_id': ..., ...}) for "
                "consistency with create_video / edit_image. Removed in "
                "v0.20.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            normalized = {"video_id": params}
            # Accept legacy positional timeout/poll_interval as well.
            legacy_positional_keys = ("timeout", "poll_interval")
            for i, val in enumerate(legacy_args):
                if i >= len(legacy_positional_keys):
                    raise TypeError(
                        "wait_for_video_completion: too many positional args "
                        "(legacy signature accepts at most 3, got "
                        f"{1 + len(legacy_args)})"
                    )
                normalized[legacy_positional_keys[i]] = val
            normalized.update(legacy_kwargs)
            params = normalized
        elif isinstance(params, dict):
            if legacy_args or legacy_kwargs:
                raise TypeError(
                    "wait_for_video_completion: cannot mix dict params and "
                    "positional/kwargs. Pass everything inside the dict."
                )
        else:
            raise TypeError(
                "wait_for_video_completion: first arg must be a dict "
                "(canonical) or a video_id str (deprecated), got "
                f"{type(params).__name__}"
            )

        p = validate_params(params, WAIT_FOR_COMPLETION_KEYS)
        video_id = p.get("video_id")
        if not video_id:
            raise TypeError("wait_for_video_completion: 'video_id' is required in params dict")
        timeout = p.get("timeout", 300)
        poll_interval = p.get("poll_interval", 5.0)

        import asyncio as _asyncio

        deadline = _asyncio.get_event_loop().time() + timeout
        last_post: dict = {}
        while _asyncio.get_event_loop().time() < deadline:
            try:
                data = await self._api_request("POST", MEDIA_POST_GET_ENDPOINT, {"id": video_id})
            except GrokNotFoundError:
                raise GrokAPIError(
                    f"wait_for_video_completion: video {video_id} not found "
                    "(deleted / wrong id / not yet persisted)"
                ) from None
            except Exception as e:
                logger.debug(f"wait_for_video_completion: poll error, retrying: {e}")
                await _asyncio.sleep(poll_interval)
                continue

            post = data.get("post", data)
            last_post = post
            thumb = post.get("thumbnailImageUrl") or ""
            if MODERATED_THUMBNAIL_UUID in thumb:
                raise GrokAPIError(
                    f"Video {video_id} was moderated post-render "
                    "(thumbnail matches moderated-placeholder UUID)."
                )
            if post.get("mediaUrl"):
                # Populated media URL = render complete, not moderated.
                duration_s = post.get("videoDuration")
                try:
                    duration_s_int = int(duration_s) if duration_s is not None else None
                except (TypeError, ValueError):
                    duration_s_int = None
                parent = post.get("originalPostId") or video_id
                return VideoGenerationResult(
                    video_id=video_id,
                    source_post_id=parent,
                    parent_post_id=parent,
                    moderated=False,
                    progress=100,
                    mode=post.get("mode") or "normal",
                    model_name=post.get("modelName"),
                    image_reference=None,
                    conversation_id=None,
                    statsig_id=None,
                    duration_s=duration_s_int,
                )
            await _asyncio.sleep(poll_interval)

        # Timed out. Report best-known state.
        raise GrokAPIError(
            f"wait_for_video_completion: video {video_id} did not finish "
            f"within {timeout}s (last seen: mediaUrl="
            f"{last_post.get('mediaUrl')!r}). Still in flight on Grok's "
            "side; either call wait_for_video_completion again with a "
            "larger timeout, or re-check later via get_post_details."
        )

    async def get_asset_file_size(self, asset_url: str) -> int:
        """Get file size of a Grok asset via HEAD request."""
        self._validate_asset_url(asset_url)
        return await self._asset_request_head(asset_url)

    async def validate_auth(self) -> bool:
        """Check if current authentication is working."""
        try:
            await self._api_request("POST", MEDIA_POST_LIST_ENDPOINT, {"limit": 1, "filter": {}})
            return True
        except (GrokAuthError, GrokAPIError):
            return False

    async def favorite_post(self, post_id: str) -> bool:
        """Add a post to favorites."""
        await self._api_request("POST", MEDIA_POST_LIKE_ENDPOINT, {"id": post_id})
        return True

    async def unfavorite_post(self, post_id: str) -> bool:
        """Remove a post from favorites."""
        await self._api_request("POST", MEDIA_POST_UNLIKE_ENDPOINT, {"id": post_id})
        return True

    async def create_reference(self, params: dict) -> dict:
        """Save a reusable reference subject (character / outfit / product /
        scene) from a Grok-native image, to keep it consistent across
        generations.

        Use when: you'll reuse the same subject across multiple generations
        (e.g. one character through a long video). Mint once, reuse forever —
        the returned ``reference_id`` is durable (unlike ephemeral image ids).
        Sources are **in-Grok** (a Grok ``image_id`` IS a valid asset id), so
        this uploads nothing and stays on the low-moderation path — do NOT
        pass a local file path (that's the high-mod external-upload route).
        Mutates your account (saves a reference); pair with delete_reference.

        Args:
            params: Dict with keys from REFERENCE_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            dict: ``{reference_id, name, category, asset_ids}``. ``name`` is
            the @handle to mention in prompts. You do NOT need to call
            list_references to confirm — the id and handle are here.

        Failure:
            * ``images`` empty → needs >=1 in-Grok subject image
              (``'post:<image_id>'`` or a bare ``<image_id>`` from
              create_image).
            * a local file path in ``images`` → not supported (external
              upload spikes moderation); pass an in-Grok image id instead.
            * unknown ``category`` → one of character / outfit / product /
              scene.
        """
        from .prompt_parser import classify_image_source
        from .schema import REFERENCE_KEYS, validate_params

        p = validate_params(params, REFERENCE_KEYS)
        images = list(p.get("images") or [])
        title = p.get("title")
        if not images:
            raise GrokAPIError(
                "create_reference: 'images' is required — >=1 in-Grok subject "
                "image, e.g. 'post:<image_id>' (or a bare image_id) from "
                "create_image."
            )
        if not title:
            raise GrokAPIError("create_reference: 'title' is required (becomes the @handle).")
        category = str(p.get("category") or "character").lower()
        kind = _REFERENCE_KIND.get(category)
        if not kind:
            raise GrokAPIError(
                f"create_reference: category must be one of "
                f"{sorted(_REFERENCE_KIND)}; got {category!r}."
            )

        asset_ids: list[str] = []
        for src in images:
            src_kind, val = classify_image_source(src)
            if src_kind in ("post", "upload"):
                asset_ids.append(val)  # 'post:<id>' / 'file:<id>' -> id is the asset id
            elif src_kind == "file" and _UUID_RE.match(val):
                asset_ids.append(val)  # bare uuid -> asset id
            elif src_kind == "file":
                raise GrokAPIError(
                    "create_reference: local file paths are not supported "
                    "(external upload spikes moderation). Pass an in-Grok "
                    "image id instead, e.g. 'post:<image_id>' from "
                    "create_image."
                )
            elif src_kind == "reference":
                raise GrokAPIError(
                    "create_reference: 'ref:<id>' sources are not supported "
                    "(a reference is built FROM images, not from another "
                    "reference); pass an in-Grok image id, e.g. "
                    "'post:<image_id>' from create_image."
                )
            else:  # video
                raise GrokAPIError(
                    "create_reference: 'video:' sources are not supported; use image ids."
                )

        body: dict[str, Any] = {"kind": kind, "name": title, "assetIds": asset_ids}
        if p.get("description"):
            body["description"] = p["description"]
        res = await self._api_request("POST", MEDIA_REFERENCE_CREATE_ENDPOINT, body)
        ref = res.get("reference", {}) if isinstance(res, dict) else {}
        return {
            "reference_id": ref.get("id"),
            "name": ref.get("name", title),
            "category": _REFERENCE_CATEGORY.get(ref.get("kind"), category),
            "asset_ids": [a.get("assetId") for a in ref.get("assets", []) if isinstance(a, dict)]
            or asset_ids,
        }

    async def list_references(self, limit: int = 50) -> list[dict]:
        """List your saved references (newest first). Returns a list you
        iterate directly.

        Use when: you need a reference's ``reference_id`` / ``name`` to reuse
        or delete it.

        Args:
            limit: Max references to return (default 50).

        Returns:
            list[dict]: each ``{reference_id, name, category, asset_ids}``.
        """
        res = await self._api_request("POST", MEDIA_REFERENCE_LIST_ENDPOINT, {"limit": limit})
        refs = res.get("references", []) if isinstance(res, dict) else []
        out = []
        for r in refs:
            if not isinstance(r, dict):
                continue
            out.append(
                {
                    "reference_id": r.get("id"),
                    "name": r.get("name"),
                    "category": _REFERENCE_CATEGORY.get(r.get("kind"), r.get("kind")),
                    "asset_ids": [
                        a.get("assetId") for a in r.get("assets", []) if isinstance(a, dict)
                    ],
                }
            )
        return out

    async def delete_reference(self, reference_id: str) -> bool:
        """Delete a saved reference. Idempotent — returns True if it was
        already gone.

        Args:
            reference_id: The reference's id (from create_reference /
                list_references).

        Returns:
            True on success or if already deleted.
        """
        try:
            await self._api_request("POST", MEDIA_REFERENCE_DELETE_ENDPOINT, {"id": reference_id})
        except GrokNotFoundError:
            return True
        return True

    async def get_segments(self, image: str, cached_only: bool = False) -> list[dict]:
        """Auto-detect labeled objects (segments) in a Grok image — the
        2026-08 "分段" / Segments panel.

        Use when: you want the objects Grok detects in an image — names +
        bounding boxes + masks — e.g. to know what's in a generated image or
        to feed a region into a masked edit. In-Grok (no upload): pass a
        Grok image id. A Grok txt2img ``image_id`` IS the ``assetId``.

        Args:
            image: A Grok image source — ``'post:<image_id>'`` or a bare
                ``image_id`` / asset id.
            cached_only: If True, return only already-computed segments
                (fast, may be empty). Default False computes them.

        Returns:
            list[dict]: one per detected object, each with keys ``name``,
            ``box`` (``[x1, y1, x2, y2]``), ``score``, ``mask_rle``
            (``{size:[h,w], counts:<rle>}``), and ``mask_url``. Ordered by
            Grok's detection confidence.

        Failure:
            * ``image`` not resolvable to a Grok asset id → GrokAPIError
              (pass ``'post:<image_id>'`` or a bare image_id, not a local
              path).
        """
        from .prompt_parser import classify_image_source

        src_kind, val = classify_image_source(image)
        if src_kind in ("post", "upload") or src_kind == "file" and _UUID_RE.match(val):
            asset_id = val
        else:
            raise GrokAPIError(
                "get_segments: 'image' must be an in-Grok image id "
                "('post:<image_id>' or a bare image_id), not a local path."
            )
        res = await self._api_request(
            "POST",
            MEDIA_SEGMENT_ENDPOINT,
            {"assetId": asset_id, "cachedOnly": cached_only, "maskFormat": "rle"},
        )
        objects = ((res.get("map") or {}).get("objects") or []) if isinstance(res, dict) else []
        out = []
        for o in objects:
            if not isinstance(o, dict):
                continue
            out.append(
                {
                    "name": o.get("name"),
                    "box": o.get("boxXyxy"),
                    "score": o.get("score"),
                    "mask_rle": o.get("maskRle"),
                    "mask_url": o.get("maskUrl") or None,
                }
            )
        return out

    async def precise_edit(self, params: dict) -> ImageEditResult:
        """Region-scoped ("precise" / inpaint) edit of a Grok image — the
        2026-08 精确编辑 flow. Only the selected region changes; the rest of
        the image is preserved.

        Use when: you want to change ONE object/region and leave the rest
        untouched — pair with get_segments to target a detected object (pass a
        segment as ``region``). In-Grok: pass a Grok image id as the source
        (no upload). The region is painted from its box, committed as a
        selection, then your prompt is applied. This drives the UI (the edit
        streams through Grok's own signed request), so it takes ~30-60s.

        Args:
            params: Dict with keys from PRECISE_EDIT_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            ImageEditResult with the edited image(s). ``images[i]['post_id']``
            is the new image id — feed it onward to create_video / another
            precise_edit / get_segments.

        Failure:
            * ``images`` / ``prompt`` / ``region`` missing → GrokAPIError.
            * ``region`` is neither a get_segments segment nor a normalized
              ``[x1,y1,x2,y2]`` box → GrokAPIError.
            * The 精确编辑 / 添加到选区 / 应用 controls aren't found (the post
              isn't an editable image, or Grok's UI changed) → GrokAPIError.
        """
        import asyncio
        import contextlib
        import json as json_mod

        from ai_dev_browser import cdp
        from ai_dev_browser.core.elements import click_by_text

        from .actions.post_media import switch_to_image_view
        from .prompt_parser import classify_image_source
        from .schema import PRECISE_EDIT_KEYS, validate_params

        p = validate_params(params, PRECISE_EDIT_KEYS)
        images = list(p.get("images") or [])
        prompt = p.get("prompt")
        region = p.get("region")
        timeout = p.get("timeout", 120)
        if not images:
            raise GrokAPIError("precise_edit: 'images' is required (the source image).")
        if not prompt:
            raise GrokAPIError("precise_edit: 'prompt' is required (the edit description).")
        if region is None:
            raise GrokAPIError(
                "precise_edit: 'region' is required — a get_segments segment "
                "or a normalized [x1,y1,x2,y2] box."
            )

        src_kind, src_val = classify_image_source(images[0])
        if src_kind in ("post", "upload") or (src_kind == "file" and _UUID_RE.match(src_val)):
            source_id = src_val
        else:
            raise GrokAPIError(
                "precise_edit: images[0] must be an in-Grok image id "
                "('post:<id>' or a bare image_id), not a local path."
            )
        nx1, ny1, nx2, ny2 = _region_to_norm_box(region)

        d = self._ui_delay
        captured: dict[str, Any] = {"images": {}, "request_ids": set()}

        async def handle_response(event):
            if _is_edit_stream_url(event.response.url):
                captured["request_ids"].add(event.request_id)

        async def handle_loading_finished(event):
            if event.request_id not in captured["request_ids"]:
                return
            try:
                body_result = await self._tab.send(
                    cdp.network.get_response_body(request_id=event.request_id)
                )
                body = body_result[0] if isinstance(body_result, tuple) else body_result
                if isinstance(body, dict):
                    body = body.get("body")
                for line in str(body).strip().split("\n"):
                    if not line:
                        continue
                    try:
                        _ingest_edit_image_line(json_mod.loads(line), captured["images"])
                    except json_mod.JSONDecodeError:
                        continue
            except Exception:
                pass

        # Click a visible button whose aria-label/innerText matches a regex —
        # reliable for Grok's Chinese labels where click_by_text's text search
        # is flaky.
        click_js = (
            "((rx) => { const re = new RegExp(rx);"
            "  const vis = el => { const r = el.getBoundingClientRect();"
            "    return r.width > 0 && r.height > 0; };"
            "  const b = [...document.querySelectorAll('button')].filter(vis)"
            "    .find(x => re.test((x.getAttribute('aria-label')||'') + ' ' + x.innerText));"
            "  if (!b) return 'not-found'; b.click(); return 'clicked'; })"
        )

        await self._tab.send(cdp.network.enable())
        self._tab.add_handler(cdp.network.ResponseReceived, handle_response)
        self._tab.add_handler(cdp.network.LoadingFinished, handle_loading_finished)
        try:
            await self.select_post({"post_id": source_id})
            await asyncio.sleep(3 * d)
            with contextlib.suppress(Exception):
                await switch_to_image_view(self._tab, delay=d)
            await asyncio.sleep(1 * d)

            # Enter 精确编辑 / Precise Edit.
            try:
                await click_by_text(self._tab, "精确编辑", timeout=5)
            except Exception as e:
                raise GrokAPIError(
                    "precise_edit: could not enter 精确编辑 mode (post may not "
                    f"be an editable image): {e}"
                ) from e
            await asyncio.sleep(2 * d)

            # Locate the edit canvas.
            rect_raw = await self._tab.evaluate(
                "(() => { const vis = el => { const r = el.getBoundingClientRect();"
                "  return r.width > 200 && r.height > 200; };"
                "  const el = [...document.querySelectorAll('canvas')].filter(vis)[0];"
                "  if (!el) return 'null'; const r = el.getBoundingClientRect();"
                "  return JSON.stringify({x:r.x, y:r.y, w:r.width, h:r.height}); })()"
            )
            if not isinstance(rect_raw, str) or rect_raw == "null":
                raise GrokAPIError("precise_edit: image canvas not found in 精确编辑 mode.")
            R = json_mod.loads(rect_raw)

            # Paint the region with trusted mouse drags (a canvas brush ignores
            # synthetic DOM events; tab.mouse_drag dispatches real CDP input).
            rows = 10
            for i in range(rows):
                ty = ny1 + (ny2 - ny1) * (i + 0.5) / rows
                await self._tab.mouse_drag(
                    (R["x"] + R["w"] * nx1, R["y"] + R["h"] * ty),
                    (R["x"] + R["w"] * nx2, R["y"] + R["h"] * ty),
                    steps=12,
                )
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.6 * d)

            # Commit the painted stroke into the selection (添加到选区).
            add = await self._tab.evaluate(click_js + f"({json.dumps('选区|Add to sel')})")
            if str(add).startswith("not"):
                raise GrokAPIError(
                    "precise_edit: '添加到选区' (Add to Selection) button not "
                    "found — the painted region may not have registered."
                )
            await asyncio.sleep(1.5 * d)

            # Fill the edit prompt.
            escaped = prompt.replace("\\", "\\\\").replace("`", "\\`").replace("$", "\\$")
            await self._tab.evaluate(
                "(() => { const ta = [...document.querySelectorAll("
                "'textarea,[contenteditable=\"true\"],.tiptap.ProseMirror')]"
                "  .find(e => e.getBoundingClientRect().width > 0);"
                "  if (!ta) return; ta.focus();"
                "  if (ta.tagName === 'TEXTAREA') { const s = Object."
                "getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype,'value').set;"
                f"    s.call(ta, `{escaped}`); ta.dispatchEvent(new Event('input',{{bubbles:true}})); }}"
                f"  else {{ document.execCommand('insertText', false, `{escaped}`); }} }})()"
            )
            await asyncio.sleep(1 * d)

            # Reset capture, then Apply (应用) to submit the edit.
            captured["images"].clear()
            captured["request_ids"].clear()
            sub = await self._tab.evaluate(click_js + f"({json.dumps('应用|Apply')})")
            if str(sub).startswith("not"):
                raise GrokAPIError("precise_edit: '应用' (Apply) button not found.")

            # Wait for the edit stream to settle (see _EDIT_STREAM_SETTLE_S).
            loop = asyncio.get_event_loop()
            start = loop.time()
            last_change = start
            last_sig: tuple[int, int] | None = None
            while loop.time() - start < timeout:
                imgs = captured["images"]
                done = [i for i in imgs.values() if i.get("progress") == 100]
                sig = (len(imgs), len(done))
                if sig != last_sig:
                    last_sig = sig
                    last_change = loop.time()
                if (
                    done
                    and len(done) == len(imgs)
                    and loop.time() - last_change >= _EDIT_STREAM_SETTLE_S
                ):
                    break
                await asyncio.sleep(0.5)
            images_out = list(captured["images"].values())
        finally:
            try:
                self._tab.remove_handler(cdp.network.ResponseReceived, handle_response)
                self._tab.remove_handler(cdp.network.LoadingFinished, handle_loading_finished)
            except Exception:
                pass

        return ImageEditResult(
            post_id=source_id,
            edit_prompt=prompt,
            images=images_out,
            conversation_id=captured.get("conversation_id"),
        )

    async def _download_url_to_file(self, url: str, dest: Path) -> bool:
        """Download a URL via page-context fetch and write bytes to ``dest``.

        Two-strategy fallback (mirrors :meth:`_asset_request_head`):
        ``credentials: 'omit'`` first — works for public CDN URLs
        (imagine-public.x.ai serves ACAO:* which CORS rejects with
        credentials:include). On 401/403 falls back to
        ``credentials: 'include'`` for signed paths (assets.grok.com).

        Used by :meth:`_resolve_image_refs_to_local` to download
        ``post:<uuid>`` reference images for re-upload via the file
        input on the Imagine homepage / Custom edit panel.
        """
        import base64
        import json as _json

        async def _fetch(creds: str) -> dict:
            js = """
                (async () => {
                    try {
                        const r = await fetch(__URL__, {credentials: __CREDS__});
                        if (!r.ok) return JSON.stringify({ok: false, status: r.status});
                        const buf = await r.arrayBuffer();
                        const u8 = new Uint8Array(buf);
                        let bin = '';
                        for (let i = 0; i < u8.length; i++) bin += String.fromCharCode(u8[i]);
                        return JSON.stringify({ok: true, b64: btoa(bin), size: u8.length});
                    } catch (e) {
                        return JSON.stringify({ok: false, error: String(e)});
                    }
                })()
            """.replace("__URL__", _json.dumps(url)).replace("__CREDS__", _json.dumps(creds))
            # Transport-aware: an image's base64 can exceed the extension
            # bridge's ~1 MiB message cap (see _evaluate_string).
            raw = await self._evaluate_string(js)
            try:
                return _json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                return {"ok": False}

        obj = await _fetch("omit")
        if not obj.get("ok") and obj.get("status") in (401, 403):
            obj = await _fetch("include")
        if not obj.get("ok"):
            return False
        try:
            data = base64.b64decode(obj["b64"])
            # Same flush+fsync as _download_video_by_url — the immediate
            # consumer here is the browser's file input via CDP, which
            # also opens the file out-of-process and could see a partial
            # state on Windows.
            import os as _os

            with open(dest, "wb") as _f:
                _f.write(data)
                _f.flush()
                _os.fsync(_f.fileno())
            if dest.stat().st_size != len(data):
                return False
        except Exception:
            return False
        return True

    async def _resolve_image_refs_to_local(self, images: list[str], tmpdir: Path) -> list[Path]:
        """Resolve a mixed-form ``images`` list to local file paths.

        Each entry is one of:
        - bare path / ``"path:..."``  → used as-is, must exist on disk
        - ``"post:<uuid>"``           → downloads the post's media via
                                        :meth:`get_post_details` ``media_url``,
                                        writes to ``tmpdir`` (caller cleans up)
        - ``"file:<id>"``             → not supported here (would need an
                                        upload-vs-fetch path); raises GrokAPIError
        - ``"video:<uuid>"``          → not supported (videos can't be image refs)

        Returns the resolved list of :class:`Path` objects in input order.
        """
        from .prompt_parser import classify_image_source

        resolved: list[Path] = []
        for spec in images:
            kind, value = classify_image_source(spec)
            if kind == "file":
                p = Path(value)
                if not p.exists():
                    raise GrokAPIError(f"Image ref not found on disk: {value}")
                resolved.append(p)
                continue
            if kind == "post":
                try:
                    details = await self.get_post_details(value)
                except Exception as e:
                    raise GrokAPIError(
                        f"Resolve post:{value} as image ref: get_post_details failed: {e}"
                    ) from e
                url = details.media_url or details.thumbnail_url
                if not url:
                    raise GrokAPIError(
                        f"post:{value} has no media_url — cannot use as image ref. "
                        "Either it's a video post (use the thumbnail explicitly) or "
                        "the post has no media."
                    )
                # Pick a file extension from the URL; default .jpg.
                suffix = ".jpg"
                for ext in (".png", ".jpg", ".jpeg", ".webp"):
                    if ext in url.lower():
                        suffix = ext
                        break
                dest = tmpdir / f"ref_{value}{suffix}"
                if not await self._download_url_to_file(url, dest):
                    raise GrokAPIError(f"Failed to download post:{value}'s media from {url}")
                resolved.append(dest)
                continue
            if kind == "video":
                raise GrokAPIError(
                    f"video:{value} is not a valid image reference. Image refs "
                    "must be image posts (post:<uuid>) or local files."
                )
            if kind == "upload":
                raise GrokAPIError(
                    f"file:{value} (previously uploaded ID) is not supported as an "
                    "image ref for create_image / edit_image — these flows use "
                    "the UI file input, not the REST upload endpoint. Use "
                    "post:<uuid> or a local path instead."
                )
            raise GrokAPIError(f"Unrecognized image ref form: {spec!r}")
        return resolved

    async def _reclassify_or_return(self, gen_result):
        """Apply rate-limit / quota banner reclassification to a video-gen result.

        Grok's NDJSON frequently reports ``moderated=true`` with no
        rate-limit error code when the actual failure is anti-abuse
        throttle or daily quota — and the UI surfaces a toast banner.
        A rate-limit / quota signal is strictly more severe than
        moderation (affects the whole session, not one prompt), so
        raise regardless of the parsed moderated state.

        Centralised so every video-gen path (extend_current +
        _create_video_from_file_ids + _create_video_from_upload +
        _create_video_from_text) gets the same safety net. v0.19.20
        wired the three create_video paths through this — previously
        only extend_current had it, so a fanout that hit a per-session
        rate limit would return a flood of moderated=true results
        instead of a typed GrokRateLimitError.

        Returns ``gen_result`` unchanged when no banner; raises on
        quota / rate-limit banner. False-positive risk (stale toast
        from an earlier call while THIS one succeeded) exists but is
        low — Grok toasts auto-dismiss quickly — and the recoverable
        cost is a retry that re-finds the video via
        /rest/media/post/get.
        """
        banner = await self._scan_for_rate_limit_banner()
        if banner is None:
            return gen_result
        category, banner_text = banner
        from .exceptions import GrokQuotaExceededError, GrokRateLimitError

        if category == "quota_exceeded":
            raise GrokQuotaExceededError(
                f"Grok reports quota exceeded for this session "
                f"(visible UI banner: {banner_text!r}). Stop retrying — "
                f"quota typically resets every 24h. NDJSON-level "
                f"moderated={gen_result.moderated}; ignore that field, "
                f"the throttle classification takes precedence."
            )
        raise GrokRateLimitError(
            f"Grok rate-limited this session (visible UI banner: "
            f"{banner_text!r}). Back off 5-10 min and retry, or reduce "
            f"concurrent worker count. NDJSON-level "
            f"moderated={gen_result.moderated}; ignore that field, the "
            f"throttle classification takes precedence."
        )

    async def _scan_for_rate_limit_banner(self) -> tuple[str, str] | None:
        """Scan visible toasts / alerts for Grok rate-limit or quota text.

        Grok's UI surfaces rate-limiting and quota-exhaustion via
        transient toast banners in ``[role="status"]`` /
        ``[role="alert"]`` / ``[aria-live]`` regions. The underlying
        NDJSON response in these cases OFTEN comes back with
        ``moderated=true`` and NO rate-limit error code — so without a
        DOM-level signal, callers see a flood of "moderated" results
        and burn their retry budget on what's actually throttling.

        Returns ``(category, text)`` where category is
        ``"quota_exceeded"`` (hard stop, don't retry today) or
        ``"rate_limit"`` (transient, backoff + retry), or ``None`` if no
        matching banner is currently visible.
        """
        # JS returns JSON.stringify-ed dict (or "null"). Plain-dict returns
        # from tab.evaluate come back as a CDP RemoteObject preview shape
        # ([[key, {type,value}], ...]) which is awkward to parse — stringifying
        # in JS and loading in Python is the sturdy path.
        raw = await self._tab.evaluate(
            r"""
            JSON.stringify((() => {
                const QUOTA_RE = /(daily\s*limit|quota\s*exceeded|quota\s*used|今日.*上限|已达.*上限|用尽|额度.*耗尽|daily\s*quota)/i;
                const RATE_RE = /(rate\s*limit|too\s*many|try\s*again\s*later|slow\s*down|请稍后|稍候|频繁|限流|限制|throttl)/i;
                const nodes = document.querySelectorAll('[role="status"], [role="alert"], [aria-live]');
                for (const n of nodes) {
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) continue;
                    const t = (n.innerText || '').trim();
                    if (!t) continue;
                    if (QUOTA_RE.test(t)) return {category: 'quota_exceeded', text: t.substring(0, 240)};
                    if (RATE_RE.test(t)) return {category: 'rate_limit', text: t.substring(0, 240)};
                }
                return null;
            })())
            """,
            await_promise=False,
        )
        if not isinstance(raw, str) or raw == "null":
            return None
        import json as _json

        try:
            parsed = _json.loads(raw)
        except Exception:
            return None
        if isinstance(parsed, dict) and parsed.get("category"):
            return parsed["category"], parsed.get("text", "")
        return None

    async def _get_favorited_state(self, post_id: str) -> bool | None:
        """Best-effort detection of whether a post is in the user's favorites.

        Uses ``get_post_details`` and inspects ``userInteractionStatus``
        for any of the known "favorited"/"saved"/"liked" boolean keys.
        Returns ``None`` when the field is missing or has an unrecognised
        shape — callers that use this to drive account-state mutations
        MUST treat ``None`` as "don't touch" rather than guess, since a
        false-negative would cause the connector to silently remove a
        favorite the user placed themselves.
        """
        try:
            details = await self.get_post_details(post_id)
        except Exception:
            return None
        raw = (details.raw_data or {}).get("post", details.raw_data or {})
        uis = raw.get("userInteractionStatus")
        if isinstance(uis, dict):
            for key in ("favorited", "saved", "liked", "isFavorited", "isSaved"):
                if key in uis and isinstance(uis[key], bool):
                    return uis[key]
        if isinstance(uis, bool):
            return uis
        return None

    async def match_local_video(self, local_path: str | Path) -> VideoMatchResult:
        """Match a local grok video to its web counterpart."""
        local_path = Path(local_path)

        if not local_path.exists():
            raise GrokAPIError(f"File not found: {local_path}")

        filename = local_path.name
        local_size = local_path.stat().st_size

        fmt, extracted_uuid = self._parse_video_filename(filename)

        if fmt == "old":
            # Try 1: Treat as parent_id
            try:
                return await self._match_by_parent_id(extracted_uuid, local_size, filename)
            except (GrokNotFoundError, GrokAPIError):
                pass

            # Try 2: Treat as video_id
            try:
                return await self._match_by_video_id(extracted_uuid, local_size, filename)
            except (GrokNotFoundError, GrokAPIError):
                pass

            # Try 3: Fallback - search by file size
            return await self._match_by_file_size_via_favorites(
                local_size, filename, hint_uuid=extracted_uuid
            )

        elif fmt == "web":
            return await self._match_by_video_id(extracted_uuid, local_size, filename)

        else:
            raise GrokAPIError(
                f"Invalid filename format. Expected 'grok-video-{{uuid}}.mp4' or "
                f"'{{uuid}}.mp4' or '{{uuid}}_hd.mp4', got: {filename}"
            )

    async def _match_by_parent_id(
        self, parent_id: str, local_size: int, filename: str
    ) -> VideoMatchResult:
        """Match video by parent ID."""
        details = await self.get_post_details(parent_id)

        videos_to_check = []

        if details.mode == MODE_TXT2VID and details.hd_media_url:
            videos_to_check.append(
                {
                    "video_id": details.id,
                    "url": details.hd_media_url,
                    "is_parent": True,
                    "prompt": details.original_prompt,
                }
            )

        for child in details.children:
            url = child.hd_media_url or child.media_url
            if url:
                videos_to_check.append(
                    {
                        "video_id": child.id,
                        "url": url,
                        "is_parent": False,
                        "prompt": child.original_prompt,
                    }
                )

        for video in videos_to_check:
            try:
                web_size = await self.get_asset_file_size(video["url"])
                if web_size == local_size:
                    new_filename = f"grok-video_{parent_id}_{video['video_id']}.mp4"
                    return VideoMatchResult(
                        parent_id=parent_id,
                        video_id=video["video_id"],
                        is_parent_video=video["is_parent"],
                        mode=details.mode,
                        original_prompt=video["prompt"],
                        file_size=local_size,
                        new_filename=new_filename,
                    )
            except Exception:
                continue

        raise GrokAPIError(
            f"No matching video found on web for local file: {filename}\n"
            f"Local size: {local_size} bytes\n"
            f"Parent ID: {parent_id}\n"
            f"Videos checked: {len(videos_to_check)}"
        )

    async def _match_by_video_id(
        self, video_id: str, local_size: int, filename: str
    ) -> VideoMatchResult:
        """Match video by video ID - O(1) direct lookup."""
        try:
            details = await self.get_post_details(video_id)
        except GrokNotFoundError:
            return await self._match_by_video_id_via_favorites(video_id, local_size, filename)
        except GrokAuthError:
            raise
        except Exception as e:
            raise GrokAPIError(
                f"Failed to get video details: {video_id}\nLocal file: {filename}\nError: {e}"
            ) from e

        url = self._extract_media_url(details, video_id, filename)
        web_size = await self.get_asset_file_size(url)

        parent_id, is_parent_video = self._extract_parent_info(details, video_id)
        self._verify_file_size_match(video_id, filename, local_size, web_size)
        return self._build_video_match_result(
            parent_id, video_id, is_parent_video, details, local_size
        )

    async def _match_by_video_id_via_favorites(
        self, video_id: str, local_size: int, filename: str, max_posts: int | None = None
    ) -> VideoMatchResult:
        """Search all favorites to find parent of orphaned child video."""
        posts = await self.list_posts(limit=max_posts, source="MEDIA_POST_SOURCE_LIKED")

        for post_summary in posts:
            try:
                details = await self.get_post_details(post_summary.id)

                for child in details.children:
                    if child.id == video_id:
                        parent_id = post_summary.id
                        url = child.hd_media_url or child.media_url

                        if not url:
                            continue

                        try:
                            web_size = await self.get_asset_file_size(url)
                        except Exception:
                            web_size = local_size

                        self._verify_file_size_match(video_id, filename, local_size, web_size)

                        return VideoMatchResult(
                            parent_id=parent_id,
                            video_id=video_id,
                            is_parent_video=False,
                            mode=details.mode,
                            original_prompt=child.original_prompt,
                            file_size=local_size,
                            new_filename=f"grok-video_{parent_id}_{video_id}.mp4",
                        )
            except Exception:
                continue

        raise GrokAPIError(
            f"Video not found in all favorites.\nVideo ID: {video_id}\nLocal file: {filename}\n"
        )

    async def _match_by_file_size_via_favorites(
        self,
        local_size: int,
        filename: str,
        hint_uuid: str | None = None,
        max_posts: int | None = None,
    ) -> VideoMatchResult:
        """Search all liked posts to find video by file size.

        Bail-fast: if HEAD timeouts pile up (Chrome's network slots are
        saturated from prior slow downloads), we stop the scan and
        surface a clear error rather than grinding through 50+ more
        URLs that will all time out.
        """
        posts = await self.list_posts(limit=max_posts, source="MEDIA_POST_SOURCE_LIKED")

        MAX_CONSECUTIVE_TIMEOUTS = 3  # scan-wide — videos + posts combined
        consecutive_timeouts = 0

        def _is_timeout_err(err: BaseException) -> bool:
            text = str(err).lower()
            return "timed out" in text or "timeout" in text

        for post_summary in posts:
            try:
                details = await self.get_post_details(post_summary.id)

                # Check parent video (for txt2vid posts)
                if details.mode == MODE_TXT2VID and details.hd_media_url:
                    try:
                        web_size = await self.get_asset_file_size(details.hd_media_url)
                        consecutive_timeouts = 0
                        if web_size == local_size:
                            return VideoMatchResult(
                                parent_id=details.id,
                                video_id=details.id,
                                is_parent_video=True,
                                mode=details.mode,
                                original_prompt=details.original_prompt,
                                file_size=local_size,
                                new_filename=f"grok-video_{details.id}_{details.id}.mp4",
                            )
                    except GrokAPIError as e:
                        if _is_timeout_err(e):
                            consecutive_timeouts += 1
                    except Exception:
                        pass

                # Check all children
                for child in details.children:
                    url = child.hd_media_url or child.media_url
                    if not url:
                        continue

                    try:
                        web_size = await self.get_asset_file_size(url)
                        consecutive_timeouts = 0
                        if web_size == local_size:
                            return VideoMatchResult(
                                parent_id=post_summary.id,
                                video_id=child.id,
                                is_parent_video=False,
                                mode=details.mode,
                                original_prompt=child.original_prompt,
                                file_size=local_size,
                                new_filename=f"grok-video_{post_summary.id}_{child.id}.mp4",
                            )
                    except GrokAPIError as e:
                        if _is_timeout_err(e):
                            consecutive_timeouts += 1
                            if consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                                raise GrokAPIError(
                                    f"Favorites scan aborted after "
                                    f"{consecutive_timeouts} consecutive HEAD "
                                    f"timeouts — Chrome's network slots are "
                                    f"saturated. Re-enter get_client() to "
                                    f"reset state and retry. Local file: "
                                    f"{filename}, size {local_size} bytes."
                                ) from e
                    except Exception:
                        continue

            except GrokAPIError:
                # Already-structured errors (e.g. the bail-fast above)
                # should propagate.
                raise
            except Exception:
                continue

        hint_msg = f" (extracted UUID: {hint_uuid})" if hint_uuid else ""
        raise GrokAPIError(
            f"No matching video found by file size in all favorites.\n"
            f"Local file: {filename}{hint_msg}\n"
            f"Local size: {local_size} bytes\n"
        )

    # =========================================================================
    # GrokClient-specific methods
    # =========================================================================

    @staticmethod
    def generate_stable_id() -> str:
        """Generate a valid Statsig stable_id.

        Format: base64(70 random bytes) with padding stripped.
        This matches the format used by Statsig SDK.

        Returns:
            A 94-character base64-encoded string.

        Example:
            >>> stable_id = GrokClient.generate_stable_id()
            >>> len(stable_id)
            94
        """
        import base64
        import os

        return base64.b64encode(os.urandom(70)).decode().rstrip("=")

    async def get_stable_id(self) -> str | None:
        """Get the current stable_id from localStorage.

        Returns:
            The stable_id string, or None if not set.
        """
        js_code = "localStorage.getItem('STATSIG_LOCAL_STORAGE_STABLE_ID')"
        try:
            result = await self._tab.evaluate(js_code, await_promise=False)
            return str(result) if result else None
        except Exception:
            return None

    async def set_stable_id(self, stable_id: str, reload_page: bool = True) -> bool:
        """Inject a custom stable_id into localStorage.

        This allows controlling the A/B testing bucket for video generation styles.
        The stable_id determines which style bucket you're assigned to.

        Args:
            stable_id: The stable_id to inject (use generate_stable_id() to create one)
            reload_page: Whether to reload the page after injection (default: True).
                        Set to False if you'll navigate elsewhere immediately.

        Returns:
            True if the stable_id was successfully injected and kept after reload.

        Example:
            >>> # Generate and inject a new stable_id
            >>> new_id = GrokClient.generate_stable_id()
            >>> await client.set_stable_id(new_id)
            True

            >>> # Or inject a specific stable_id
            >>> await client.set_stable_id("your-known-stable-id")
            True
        """
        import asyncio

        # Inject stable_id into localStorage
        inject_js = f"""
        (() => {{
            // Clear existing statsig data
            for (let i = localStorage.length - 1; i >= 0; i--) {{
                const key = localStorage.key(i);
                if (key && key.toLowerCase().includes('statsig')) {{
                    localStorage.removeItem(key);
                }}
            }}
            // Set our stable_id
            localStorage.setItem('STATSIG_LOCAL_STORAGE_STABLE_ID', '{stable_id}');
            return localStorage.getItem('STATSIG_LOCAL_STORAGE_STABLE_ID');
        }})()
        """
        try:
            await self._tab.evaluate(inject_js, await_promise=False)

            if reload_page:
                # Reload to reinitialize SDK with our stable_id
                current_url = await self._tab.evaluate("window.location.href", await_promise=False)
                await self._tab.get(current_url if current_url else f"{self.BASE_URL}/imagine")
                await asyncio.sleep(4)

                # Verify stable_id was kept
                current_id = await self.get_stable_id()
                return current_id == stable_id

            return True
        except Exception:
            return False

    async def select_post(self, params, **legacy_kwargs) -> None:
        """Select a specific post on the Imagine tab.

        Canonical shape (v0.19.0+) — dict-style::

            await client.select_post({
                "post_id": "abc-123",
                "timeout": 6.0,
            })

        This is a correctness-guaranteed navigation primitive: a plain
        ``/imagine/post/<id>`` fetch is not sufficient, because Grok's
        SPA frequently redirects to the chain's "latest" node (most
        recent video / edit) when the requested node has descendants.
        Leaving that redirect uncorrected makes every subsequent UI
        action operate on the wrong post — the classic
        ``extend_video({'video_id': X})`` fanout trap, a
        ``create_video({'images': ['post:X']})`` where the source
        image is an old root with video children, ``edit_image`` on
        deep chains, etc.

        Resolution: navigate, wait for hydration, check the URL/DOM,
        and — if the redirect happened — click the sidebar thumbnail
        whose ``<img>`` src references ``post_id``. Thumbnails encode
        their post_id in the media URL so matching is reliable.

        Returns only once the page is ACTIONABLE (v0.21.7): every exit waits
        for the post's action buttons to render, so you don't need a sleep
        before :meth:`generate_video_from_current`, :meth:`extend_current` or
        any ``_click_inline_post_button`` call. Previously it returned as soon
        as the URL matched, and callers clicked into an empty DOM.

        Compose this with :meth:`extend_current`,
        :meth:`generate_video_from_current`, :meth:`edit_current` to
        build end-to-end flows where the target post is explicit.

        Args:
            params: Dict with keys from SELECT_POST_KEYS (see
                grok_web.schema). ``post_id`` is required; ``timeout``
                defaults to 6.0. Per-key descriptions below are
                generated from ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Raises:
            GrokAPIError: Post is 404, or the thumbnail-correction
                failed to find a sidebar entry matching ``post_id``
                within ``timeout`` (most often: the post doesn't
                belong to a chain Grok will show in the sidebar —
                e.g. orphaned / deleted).
            TypeError: If ``params`` is not a dict (or, for the
                deprecated positional form, a ``post_id`` string), or
                if ``post_id`` is missing.

        Legacy form (deprecated v0.19.0, removed v0.20.0)::

            await client.select_post("abc-123", timeout=6.0)

        Still works but emits ``DeprecationWarning``.
        """
        import warnings

        from .schema import SELECT_POST_KEYS, validate_params

        if isinstance(params, str):
            warnings.warn(
                "select_post(post_id, ...) positional/kwarg form is "
                "deprecated since v0.19.0; use select_post({'post_id': ...}) "
                "for consistency with create_video / edit_image. Removed "
                "in v0.20.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            params = {"post_id": params, **legacy_kwargs}
        elif isinstance(params, dict):
            if legacy_kwargs:
                raise TypeError(
                    "select_post: cannot mix dict params and kwargs. "
                    "Pass everything inside the dict."
                )
        else:
            raise TypeError(
                f"select_post: first arg must be a dict (canonical) or "
                f"a post_id str (deprecated), got {type(params).__name__}"
            )

        p = validate_params(params, SELECT_POST_KEYS)
        post_id = p.get("post_id")
        if not post_id:
            raise TypeError("select_post: 'post_id' is required in params dict")
        # select_post defaults to 6.0s — short, since the caller pays
        # the page-load latency before this is checked. Read from the
        # original params so the schema's int(300) default doesn't win.
        timeout = params.get("timeout", 6.0)

        import asyncio

        url = f"{self.BASE_URL}/imagine/post/{post_id}"
        await self._tab.get(url)
        # Initial hydration wait. Keep short; we'll poll after.
        await asyncio.sleep(2)

        # 404 check (Grok renders the SPA shell with a "not found" body).
        page_text = await self._tab.evaluate("document.body.innerText")
        if page_text and ("Page not found" in page_text or "404" in page_text):
            raise GrokAPIError(f"Post {post_id} not found (404)")

        # Fast-path: URL still contains the requested id. Common for
        # root nodes / chain tails where Grok doesn't redirect.
        current_url = await self._tab.evaluate("location.href")
        if post_id in str(current_url):
            await self._wait_for_post_actions(timeout)
            return

        # Redirect path: Grok's SPA jumped us to a descendant. The
        # sidebar (left-column post list) shows every node in the
        # chain as a clickable thumbnail with <img src> containing
        # the node's own uuid. Find the one for post_id and click it.
        logger.debug(
            "[select_post] URL redirected (%s → %s); clicking sidebar "
            "thumbnail to restore selection",
            post_id,
            current_url,
        )
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            clicked = await self._tab.evaluate(
                r"""
                (() => {
                    const want = "__POST_ID__";
                    const imgs = Array.from(document.querySelectorAll('img'))
                        .filter(i => (i.currentSrc || i.src || '').includes(want));
                    if (imgs.length === 0) return 'no-thumb';
                    // Walk up to the nearest clickable (BUTTON or A).
                    let el = imgs[0];
                    while (el && el.tagName !== 'BUTTON' && el.tagName !== 'A'
                           && el.parentElement) {
                        el = el.parentElement;
                    }
                    if (!el) return 'no-button';
                    const r = el.getBoundingClientRect();
                    const x = r.x + r.width/2, y = r.y + r.height/2;
                    const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,
                               pointerType:'mouse', button:0, pointerId:1, isPrimary:true};
                    el.dispatchEvent(new PointerEvent('pointerdown', o));
                    el.dispatchEvent(new MouseEvent('mousedown', o));
                    el.dispatchEvent(new PointerEvent('pointerup', o));
                    el.dispatchEvent(new MouseEvent('mouseup', o));
                    el.dispatchEvent(new MouseEvent('click', o));
                    return 'ok';
                })()
                """.replace("__POST_ID__", post_id)
            )
            if clicked == "ok":
                await asyncio.sleep(1.0)
                # Verify: URL should now contain post_id OR the main
                # <img>/<video> should reference it. Accept either.
                current_url = await self._tab.evaluate("location.href")
                if post_id in str(current_url):
                    await self._wait_for_post_actions(timeout)
                    return
                landed = await self._tab.evaluate(
                    r"""
                    (() => {
                        const want = "__POST_ID__";
                        // The post "main view" is typically the largest
                        // <img> or <video> near the top-right of the layout.
                        const mains = Array.from(document.querySelectorAll('img, video'))
                            .filter(e => {
                                const r = e.getBoundingClientRect();
                                return r.width > 200;
                            })
                            .map(e => e.currentSrc || e.src || '')
                            .filter(Boolean);
                        return mains.some(src => src.includes(want));
                    })()
                    """.replace("__POST_ID__", post_id)
                )
                if landed:
                    await self._wait_for_post_actions(timeout)
                    return
            # Not yet. Retry the loop (sidebar may still be hydrating).
            await asyncio.sleep(0.5)

        raise GrokAPIError(
            f"select_post: could not select {post_id} within {timeout}s. "
            "The sidebar didn't surface a thumbnail matching this id — "
            "the post may not be part of a chain Grok renders in the "
            "left column (orphan, deleted, or different account)."
        )

    async def _submit_hit_test(self) -> dict:
        """Click 提交 / Submit with REAL CDP mouse, but hit-test the point first.

        That button rejects JS-synthesised clicks (it checks isTrusted), so the
        click has to be coordinate-based — which means anything painted over
        those coords eats it silently, and the caller only finds out 30s later.
        Grok keeps shipping onboarding popups ("Text Edit BETA", Sep 2026) that
        appear DURING interaction, so a setup-time overlay kill can't cover them.

        Order: hit-test the centre → if blocked, dismiss the covering dialog via
        its own close control (never a primary action like "Try it", which would
        turn the feature on) → re-test → if the button is only partly covered,
        pick an uncovered point inside it → click.

        Returns a diagnostic dict (``blocker`` / ``dismissed`` / ``point``) that
        the caller folds into its no-frames error, so a future rollout surfaces
        as evidence instead of a guess.

        Failure:
            * Submit button absent → GrokAPIError (retryable=False).
            * Still covered after dismissal → GrokAPIError (retryable=False)
              naming the blocking element; dismiss it in the UI, or report the
              selector so it can be added.
        """
        import asyncio
        import json as _json

        from ai_dev_browser import cdp

        probe = await self._tab.evaluate(
            r"""
            JSON.stringify((() => {
              // Locale-robust: automation profile renders '提交', the user's
              // real (English) profile renders 'Submit'; both are type=submit.
              const b = document.querySelector('button[aria-label="提交"]')
                     || document.querySelector('button[aria-label="Submit"]')
                     || document.querySelector('button[type="submit"]');
              if (!b) return {found: false};
              const describe = el => el ? {
                tag: el.tagName, aria: el.getAttribute('aria-label'),
                cls: (el.className || '').toString().slice(0, 70),
                z: getComputedStyle(el).zIndex,
                text: (el.innerText || '').trim().slice(0, 80)} : null;
              const mine = el => el === b || (el && b.contains(el));
              const freePoint = () => {
                const r = b.getBoundingClientRect();
                // centre first, then a grid inside the button (partial cover)
                const xs = [0.5, 0.3, 0.7, 0.5, 0.5], ys = [0.5, 0.5, 0.5, 0.3, 0.7];
                for (let i = 0; i < xs.length; i++) {
                  const x = r.x + r.width * xs[i], y = r.y + r.height * ys[i];
                  if (mine(document.elementFromPoint(x, y)))
                    return {x: Math.round(x), y: Math.round(y)};
                }
                return null;
              };
              let point = freePoint();
              if (point) return {found: true, point, blocker: null, dismissed: false};

              const r0 = b.getBoundingClientRect();
              const top = document.elementFromPoint(r0.x + r0.width / 2, r0.y + r0.height / 2);
              const blocker = describe(top);
              // Dismiss ONLY via a close control, never a primary action.
              // Grok's modals (e.g. the Sep-2026 "Meet Grok Bot." announcement)
              // paint a FULL-SCREEN backdrop that is a SIBLING of the dialog, so
              // closest() from the blocker finds nothing — search the document
              // for any open dialog too.
              const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
              const candidates = [top && top.closest('[role=dialog],[role=alertdialog]')]
                .concat([...document.querySelectorAll(
                  '[role=dialog],[role=alertdialog]')])
                .filter(d => d && visible(d));
              let dismissed = false, dialogText = null;
              for (const d of candidates) {
                const closer = [...d.querySelectorAll('button')].find(x => {
                  const al = (x.getAttribute('aria-label') || '').trim().toLowerCase();
                  const tx = (x.innerText || '').trim();
                  return /close|dismiss|关闭|取消/.test(al) || /^(关闭|取消)$/.test(tx)
                      || tx === '×' || tx === '✕' || tx === 'X';
                });
                if (closer) {
                  dialogText = (d.innerText || '').trim().slice(0, 70);
                  closer.click();
                  dismissed = true;
                  break;
                }
              }
              return {found: true, point: null, blocker, dismissed, dialogText, retry: true};
            })())
            """
        )
        result = _json.loads(probe) if isinstance(probe, str) else (probe or {})
        if not result.get("found"):
            raise GrokAPIError("Could not find 提交/Submit submit button", retryable=False)
        if result.get("retry"):
            await asyncio.sleep(0.6 * self._ui_delay)
            again = await self._tab.evaluate(
                r"""
                JSON.stringify((() => {
                  const b = document.querySelector('button[aria-label="提交"]')
                         || document.querySelector('button[aria-label="Submit"]')
                         || document.querySelector('button[type="submit"]');
                  if (!b) return {found: false};
                  const r = b.getBoundingClientRect();
                  const mine = el => el === b || (el && b.contains(el));
                  const xs = [0.5, 0.3, 0.7, 0.5, 0.5], ys = [0.5, 0.5, 0.5, 0.3, 0.7];
                  for (let i = 0; i < xs.length; i++) {
                    const x = r.x + r.width * xs[i], y = r.y + r.height * ys[i];
                    if (mine(document.elementFromPoint(x, y)))
                      return {found: true, point: {x: Math.round(x), y: Math.round(y)}};
                  }
                  return {found: true, point: null};
                })())
                """
            )
            again = _json.loads(again) if isinstance(again, str) else (again or {})
            result["point"] = again.get("point")

        if not result.get("point"):
            blocker = result.get("blocker") or {}
            dialog_text = result.get("dialogText")
            raise GrokAPIError(
                "create_image: the 提交/Submit button is covered by another "
                f"element, so a real mouse click can't reach it: {blocker!r}"
                + (f"; open dialog: {dialog_text!r}" if dialog_text else "")
                + (
                    ". The connector clicked that dialog's close control and it "
                    "still covers the button"
                    if result.get("dismissed")
                    else ". No dialog with a close control was found to dismiss"
                )
                + ". Inspect the blocking element in this browser profile "
                "before retrying, or report its class and dialog text.",
                retryable=False,
            )
        if result.get("blocker"):
            logger.warning(
                "[create_image] submit was covered by %r; %s and clicked at %r",
                result["blocker"],
                "dismissed the dialog" if result.get("dismissed") else "found a free point",
                result["point"],
            )

        point = result["point"]
        for _ev, _btn, _cc in [
            ("mouseMoved", cdp.input_.MouseButton.NONE, 0),
            ("mousePressed", cdp.input_.MouseButton.LEFT, 1),
            ("mouseReleased", cdp.input_.MouseButton.LEFT, 1),
        ]:
            await self._tab.send(
                cdp.input_.dispatch_mouse_event(
                    type_=_ev,
                    x=float(point["x"]),
                    y=float(point["y"]),
                    button=_btn,
                    click_count=_cc,
                    pointer_type="mouse",
                )
            )
            await asyncio.sleep(0.05)
        return result

    async def _wait_for_post_actions(self, timeout: float = 6.0) -> bool:
        """Wait until the post page's action buttons are actually rendered.

        ``select_post`` used to return as soon as the URL matched, so callers
        clicked into an empty DOM and got "Inline post button not found …
        Visible inline labels: []" (hit three ways: a last-frame probe and two
        live test steps). Poll for a visible action button that BOTH post types
        render — image posts show Share / Download / More options next to Make
        Video, video posts next to Regenerate / Extend / Upscale.

        Non-fatal: returns False on timeout (some pages legitimately render a
        reduced action set) so callers still get their own, clearer error.
        """
        import asyncio
        import json as _json

        labels = _json.dumps(["Share", "分享", "Download", "下载", "More options", "更多选项"])
        js = (
            "((labels) => [...document.querySelectorAll('button')].some(b => {"
            "  const r = b.getBoundingClientRect();"
            "  if (!(r.width > 0 && r.height > 0)) return false;"
            "  return labels.includes((b.getAttribute('aria-label') || '').trim());"
            f"}}))({labels})"
        )
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                if await self._tab.evaluate(js):
                    return True
            except Exception:  # noqa: BLE001 — readiness probe is best-effort
                pass
            await asyncio.sleep(0.25)
        logger.debug(
            "[select_post] post actions still not rendered after %.1fs; "
            "continuing (the caller's own error will be clearer)",
            timeout,
        )
        return False

    # =========================================================================
    # Post-page UI Operations (2026-06 inline-button era)
    # =========================================================================

    async def _click_confirm_button(self, *text_options: str) -> bool:
        """
        Click a confirmation button in a dialog.

        Args:
            *text_options: One or more text strings to match

        Returns:
            True if button was clicked

        Raises:
            GrokAPIError: If confirm button not found
        """
        import asyncio

        d = self._ui_delay
        text_list = list(text_options)

        for _ in range(3):
            result = await self._tab.evaluate(f"""
                (function() {{
                    const textOptions = {text_list};
                    const buttons = document.querySelectorAll('button');
                    for (const btn of buttons) {{
                        const text = btn.innerText.trim();
                        if (textOptions.includes(text)) {{
                            btn.click();
                            return text;
                        }}
                    }}
                    return null;
                }})()
            """)
            if result:
                return True
            await asyncio.sleep(1 * d)

        raise GrokAPIError(f"Could not find confirm button: {text_options}")

    async def _click_inline_post_button(self, *labels: str) -> str:
        """Click an inline action button on the currently-loaded post page.

        Helper for the 2026-06 UI redesign: the legacy "..." menu lost
        nearly every item (only 报告问题 remains) — every action moved
        to inline buttons on the post page. Matches by aria-label OR
        innerText first line against ``labels`` (case-sensitive trimmed),
        dispatches a full pointer-sequence click via JS, and raises
        :class:`GrokAPIError` with the visible-button dump when no label
        matches.

        Pre-condition: caller has navigated to the post page (e.g. via
        :meth:`select_post` or :meth:`_navigate_to_post_safe`).

        Args:
            labels: One or more multi-locale labels, e.g. ``("赞", "Like")``.

        Returns:
            The label that actually matched (useful when the button
            toggles between two labels like 保存/取消保存).

        Failure:
            None of ``labels`` matched a visible inline button. The
            raised message includes all visible inline-action labels
            so a Grok-side rename surfaces as an actionable error.
        """
        import json as _json

        labels_json = _json.dumps(list(labels))
        js = (
            "((labels) => {"
            "  const norm = s => (s || '').trim();"
            "  const visible = el => {"
            "    const r = el.getBoundingClientRect();"
            "    return r.width > 0 && r.height > 0;"
            "  };"
            "  const buttons = Array.from(document.querySelectorAll('button'))"
            "    .filter(visible);"
            "  const labelSet = new Set(labels);"
            "  const btn = buttons.find(b =>"
            "    labelSet.has(norm(b.getAttribute('aria-label')))"
            "    || labelSet.has(norm(b.innerText).split('\\n')[0])"
            "  );"
            "  if (!btn) {"
            "    const visibleLabels = buttons.map(b =>"
            "      norm(b.getAttribute('aria-label'))"
            "      || norm(b.innerText).split('\\n')[0].slice(0, 30)"
            "    ).filter(t => t).slice(0, 40);"
            "    return JSON.stringify({ok: false, visible: visibleLabels});"
            "  }"
            "  const r = btn.getBoundingClientRect();"
            "  const x = r.x + r.width/2, y = r.y + r.height/2;"
            "  const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,"
            "             pointerType:'mouse', button:0, pointerId:1, isPrimary:true};"
            "  btn.dispatchEvent(new PointerEvent('pointerdown', o));"
            "  btn.dispatchEvent(new MouseEvent('mousedown', o));"
            "  btn.dispatchEvent(new PointerEvent('pointerup', o));"
            "  btn.dispatchEvent(new MouseEvent('mouseup', o));"
            "  btn.dispatchEvent(new MouseEvent('click', o));"
            "  return JSON.stringify({ok: true,"
            "    found: norm(btn.getAttribute('aria-label')) || norm(btn.innerText)});"
            f"}})({labels_json})"
        )
        raw = await self._tab.evaluate(js)
        try:
            result = _json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            result = {}
        if not result.get("ok"):
            raise GrokAPIError(
                f"Inline post button not found: {list(labels)!r}. "
                f"Visible inline labels: {result.get('visible', [])!r}. "
                f"Grok may have renamed the button (post-2026-06 UI "
                f"churn) — extend the labels list or open an issue."
            )
        return result.get("found", "")

    async def _click_menuitem(self, *labels: str) -> None:
        """Click a [role="menuitem"] in a currently-open dropdown.

        Used after an inline button opens a Radix dropdown (e.g.
        clicking 动画 opens its [添加提示 / 火辣 / 快速动画化] submenu;
        clicking 宽高比 opens its [3:2 / 1:1 / 9:16 / 16:9] submenu).
        Matches by aria-label OR innerText first line against the
        provided labels.

        Failure:
            None of ``labels`` matched a visible menuitem → raises
            :class:`GrokAPIError` with the dump of available item
            labels for triage.
        """
        import json as _json

        labels_json = _json.dumps(list(labels))
        js = (
            "((labels) => {"
            "  const norm = s => (s || '').trim();"
            "  const visible = el => {"
            "    const r = el.getBoundingClientRect();"
            "    return r.width > 0 && r.height > 0;"
            "  };"
            "  const items = Array.from(document.querySelectorAll('[role=\"menuitem\"]'))"
            "    .filter(visible);"
            "  const labelSet = new Set(labels);"
            "  const item = items.find(m =>"
            "    labelSet.has(norm(m.getAttribute('aria-label')))"
            "    || labelSet.has(norm(m.innerText).split('\\n')[0])"
            "  );"
            "  if (!item) {"
            "    return JSON.stringify({ok: false, available:"
            "      items.map(m => norm(m.innerText).split('\\n')[0])});"
            "  }"
            "  const r = item.getBoundingClientRect();"
            "  const x = r.x + r.width/2, y = r.y + r.height/2;"
            "  const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,"
            "             pointerType:'mouse', button:0, pointerId:1, isPrimary:true};"
            "  item.dispatchEvent(new PointerEvent('pointerdown', o));"
            "  item.dispatchEvent(new MouseEvent('mousedown', o));"
            "  item.dispatchEvent(new PointerEvent('pointerup', o));"
            "  item.dispatchEvent(new MouseEvent('mouseup', o));"
            "  item.dispatchEvent(new MouseEvent('click', o));"
            "  return JSON.stringify({ok: true});"
            f"}})({labels_json})"
        )
        raw = await self._tab.evaluate(js)
        try:
            result = _json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            result = {}
        if not result.get("ok"):
            raise GrokAPIError(
                f"Submenu item not found: {list(labels)!r}. Available: "
                f"{result.get('available', [])!r}."
            )

    async def _navigate_to_post_safe(self, post_id: str) -> None:
        """Navigate to a post page with 404 check.

        Thin helper used by post-page UI methods (like_post / dislike_post
        / delete_video / extend_current). Does NOT do select_post's
        sidebar-correction — those callers want to act on whatever Grok
        shows when you load /imagine/post/<id>. For chain-root awareness,
        use :meth:`select_post` instead.
        """
        import asyncio

        await self._tab.get(f"{self.BASE_URL}/imagine/post/{post_id}")
        await asyncio.sleep(3 * self._ui_delay)
        page_text = await self._tab.evaluate("document.body.innerText")
        if page_text and ("Page not found" in page_text or "404" in page_text):
            raise GrokAPIError(f"Post {post_id} not found (404)")

    async def can_animate(self, post_id: str) -> bool:
        """Use when: checking UPFRONT whether ``animate``/img2vid can run on a
        post in THIS browser profile — before spending a batch that may 100% fail.

        Loads the post page (read-only, no generation, no favorite) and reports
        whether the inline '制作视频' / Make Video button is present. The button's
        presence is profile/account-scoped: the SAME post can show it in a user's
        normal browser but NOT in an automation profile (anti-bot / trust /
        feature-flag state). It does NOT detect Grok's stricter uploaded-photo
        moderation path — there the button IS present and the gen is moderated;
        check ``(await client.get_post_details(post_id)).is_root_user_uploaded``
        (or the same field from :meth:`list_posts`) for that. When the button is
        absent, :meth:`animate` will get a chat-mode reply and raise
        :class:`GrokModerationError`, so gate on this first::

            if await client.can_animate(post_id):
                await client.animate({"frame": f"post:{post_id}", ...})
            else:
                ...  # skip — the Make-Video button is absent in this profile

        Returns:
            True if the Make-Video button is present (animate should proceed),
            False if it's absent (animate would fail chat-mode in this profile).

        Failure:
            * Post not found (404) → :class:`GrokAPIError` (distinct from a
              present-but-no-button post, which returns ``False``).
        """
        import json as _json

        await self._navigate_to_post_safe(post_id)
        # 2026-07 labels: 制作视频 / Make Video (older: 动画 / Animate).
        labels_json = _json.dumps(["制作视频", "Make Video", "动画", "Animate"])
        raw = await self._tab.evaluate(
            "((labels) => {"
            "  const norm = s => (s || '').trim();"
            "  const labelSet = new Set(labels);"
            "  return Array.from(document.querySelectorAll('button')).some(b => {"
            "    const r = b.getBoundingClientRect();"
            "    if (!(r.width > 0 && r.height > 0)) return false;"
            "    return labelSet.has(norm(b.getAttribute('aria-label')))"
            "        || labelSet.has(norm(b.innerText).split('\\n')[0]);"
            "  });"
            f"}})({labels_json})"
        )
        return bool(raw)

    async def delete_video(self, video_id: str) -> bool:
        """Use when: removing a single child video post (2026-07 UI).

        Opens the post page's 更多选项 / More options dropdown, clicks the
        删除视频 / Delete video menuitem, and confirms. Returns True even
        if the video was already gone (404 navigate is idempotent).

        2026-07 change: the 删除视频 affordance moved OFF the inline
        button row and INTO the 更多选项 dropdown (it was a top-level
        inline button in the 2026-06 UI). The confirmation dialog reuses
        the 删除视频 label as its confirm button.

        Args:
            video_id: The child video UUID to delete.

        Returns:
            True on success or if already deleted (404).

        Failure:
            * 更多选项 button absent → GrokAPIError (post page layout
              changed).
            * 删除视频 menuitem not present in the dropdown (e.g. the
              post is image-only — no delete surface) → GrokAPIError
              whose message contains "删除视频" + "not found", which
              :meth:`delete_post` keys off to explain the image-post case.
            * Confirmation dialog's "删除视频" button not found →
              GrokAPIError (Grok UI may have changed the confirm wording).
        """
        import asyncio

        d = self._ui_delay

        try:
            await self._navigate_to_post_safe(video_id)
        except GrokAPIError as e:
            if "404" in str(e):
                return True  # already deleted
            raise

        # An already-gone video doesn't render a 404 page in the 2026-07
        # UI, so _navigate_to_post_safe won't catch it — it either
        # redirects to /imagine home OR renders a blank post page that
        # keeps the id in the URL. Fast-path the redirect case here.
        landed = str(await self._tab.evaluate("location.href") or "")
        if video_id not in landed:
            return True

        # 2026-07: open 更多选项 / More options, then click the 删除视频
        # menuitem inside it. The confirmation dialog reuses the 删除视频
        # label as its confirm button.
        try:
            await self._click_inline_post_button("更多选项", "More options")
            await asyncio.sleep(1 * d)
            await self._click_menuitem("删除视频", "Delete video")
            await asyncio.sleep(1 * d)
            await self._click_confirm_button("删除视频", "Delete video", "删除", "Delete")
        except GrokAPIError:
            # The delete controls are absent. This is expected when the
            # video already expired/was deleted — the blank post page has
            # no buttons. Confirm existence via REST before surfacing the
            # error: if it's gone, deletion is a no-op success (idempotent);
            # otherwise the UI genuinely changed and we re-raise.
            try:
                await self.get_post_details(video_id)
            except GrokNotFoundError:
                return True
            raise
        await asyncio.sleep(1 * d)
        return True

    async def delete_post(self, post_id: str) -> bool:
        """Use when: deleting an entire post (currently only video posts work).

        2026-06 UI redesign: the per-post 删除帖子 / Delete post menu
        item was REMOVED from image-post pages. For video posts this
        method routes to :meth:`delete_video` (which targets the
        inline 删除视频 button). For image posts, raises a typed
        error because there is no longer a UI surface — use grok.com
        directly to delete an image post.

        Returns True even if the post was already gone (404 idempotent).

        Args:
            post_id: The post UUID to delete.

        Returns:
            True on success or if already deleted (404).

        Failure:
            * Image posts: GrokAPIError explaining the 2026-06 removal.
              No code change in the connector can restore it; users
              must delete via grok.com or delete descendant videos.
        """
        try:
            await self._navigate_to_post_safe(post_id)
        except GrokAPIError as e:
            if "404" in str(e):
                return True
            raise

        try:
            return await self.delete_video(post_id)
        except GrokAPIError as e:
            msg = str(e)
            if "删除视频" in msg and "not found" in msg:
                raise GrokAPIError(
                    f"delete_post({post_id!r}): no UI surface for "
                    f"deleting image posts in the 2026-06 Grok redesign "
                    f"— the legacy '...' → 删除帖子 menu item was "
                    f"removed and no inline equivalent was added. "
                    f"Workaround: delete via grok.com directly, OR "
                    f"call delete_video(child_video_id) for each child."
                ) from e
            raise

    async def delete_image(self, post_id: str, thumbnail_index: int) -> bool:
        """Use when: previously deleted a specific image variant (REMOVED).

        2026-06 UI redesign: the per-thumbnail 删除图像 menu item
        was removed entirely; no inline equivalent on the post page.
        This method now always raises a typed error documenting the
        removal — kept (rather than deleted) so callers in old scripts
        get an actionable message instead of AttributeError.

        Args:
            post_id: Ignored.
            thumbnail_index: Ignored.

        Failure:
            Always raises GrokAPIError. There is no programmatic way
            to delete an individual image variant in the 2026-06 UI.
        """
        raise GrokAPIError(
            f"delete_image({post_id!r}, thumbnail_index={thumbnail_index}): "
            f"per-thumbnail image deletion was removed from the Grok UI "
            f"in the 2026-06 redesign — no inline button equivalent was "
            f"added. The connector has no way to drive this action; "
            f"delete the parent post via grok.com directly if you need "
            f"to remove the variant."
        )

    async def like_post(self, post_id: str) -> bool:
        """Use when: thumbs-up a post (not the same as favoriting).

        Distinct from :meth:`favorite_post` (which adds to your saved
        list via REST). This drives the post-page inline 赞/Like
        button — a toggle: calling twice removes the like.

        Args:
            post_id: The post UUID to like.

        Returns:
            True on success.

        Failure:
            * Post not found (404) → GrokAPIError.
            * 赞/Like inline button missing (UI rename) → GrokAPIError
              with visible-button dump.
        """
        import asyncio

        await self._navigate_to_post_safe(post_id)
        await self._click_inline_post_button("赞", "Like")
        await asyncio.sleep(1 * self._ui_delay)
        return True

    async def dislike_post(self, post_id: str) -> bool:
        """Use when: thumbs-down a post.

        Drives the post-page inline 踩/Dislike button — a toggle:
        calling twice removes the dislike.

        Args:
            post_id: The post UUID to dislike.

        Returns:
            True on success.

        Failure:
            * Post not found (404) → GrokAPIError.
            * 踩/Dislike inline button missing (UI rename) → GrokAPIError
              with visible-button dump.
        """
        import asyncio

        await self._navigate_to_post_safe(post_id)
        await self._click_inline_post_button("踩", "Dislike")
        await asyncio.sleep(1 * self._ui_delay)
        return True

    async def upgrade_video(self, video_id: str) -> bool:
        """Use when: upgrading a non-HD video to HD.

        Drives the post-page inline 升级视频/Upgrade video button.
        The button is only present on videos that are NOT already
        HD — HD-already and uploaded-source videos do not expose it.

        Args:
            video_id: The video UUID to upgrade.

        Returns:
            True on success.

        Failure:
            * Video not found (404) → GrokAPIError.
            * 升级视频 button absent → GrokAPIError with the dump of
              visible inline labels. Common reasons: video is already
              HD (no upgrade needed), or upgrade isn't available for
              this video type (uploaded source / external).
        """
        import asyncio

        await self._navigate_to_post_safe(video_id)
        await self._click_inline_post_button("升级视频", "Upgrade video")
        await asyncio.sleep(1 * self._ui_delay)
        return True

    async def regenerate_post(self, params: dict) -> VideoGenerationResult:
        """Use when: rerunning a post's original prompt for a fresh variation.

        Canonical shape (dict API, matches every other generation
        method in the connector — :meth:`create_video`,
        :meth:`create_image`, :meth:`edit_image`, :meth:`extend_video`,
        :meth:`animate_post`)::

            await client.regenerate_post({
                "post_id": "<source-uuid>",
                "timeout": 300,
            })

        Drives the post-page inline 重新生成 / Regenerate button (added
        in the 2026-06 redesign). Grok re-submits the post's original
        generation parameters and produces a new video post, returned
        as a :class:`VideoGenerationResult`. Saves you from manually
        re-typing prompt + reference for a re-roll.

        Returns the new video info — ``video_id`` is the new post's
        id, NOT the source's. Source's id is in ``source_post_id``.

        Args:
            params: Dict with keys from REGENERATE_KEYS.
                Required: ``post_id``.
                Optional: ``timeout`` (default 300).

        Returns:
            VideoGenerationResult for the new generation.

        Failure:
            * Missing ``post_id`` → :class:`GrokConfigError`.
            * Post not found (404) → GrokAPIError.
            * Inline 重新生成 button absent (e.g. on image posts or
              uploaded-source videos that don't expose this action)
              → GrokAPIError with visible-button dump.
            * NDJSON timeout — no response within ``timeout`` →
              GrokAPIError.
            * Rate-limit / quota classification applies (raises
              :class:`GrokRateLimitError` / :class:`GrokQuotaExceededError`
              when the page indicates throttling).
        """
        import asyncio

        from ._internal import parse_video_ndjson_response
        from .actions.extend_seed import enable_focus_emulation
        from .actions.network_monitor import CDPMonitor
        from .schema import REGENERATE_KEYS, validate_params

        p = validate_params(params, REGENERATE_KEYS)
        post_id = p.get("post_id")
        if not post_id:
            raise GrokConfigError("regenerate_post: 'post_id' is required in params dict")
        timeout = p.get("timeout", 300)

        await self._navigate_to_post_safe(post_id)
        await enable_focus_emulation(self._tab)

        async with CDPMonitor(self._tab, "/app-chat/conversations/new") as monitor:
            await asyncio.sleep(0.5 + random.uniform(0, 0.3))
            await self._click_inline_post_button("重新生成", "Regenerate")

            if not await monitor.wait_for_request(timeout=10):
                raise GrokAPIError(
                    f"regenerate_post({post_id!r}): clicked 重新生成 but no "
                    f"/conversations/new request fired within 10s. The button "
                    f"may be in a disabled state (mid-generation already, "
                    f"or rate-limited)."
                )
            await monitor.wait_for_body(timeout=timeout)

        gen_result = parse_video_ndjson_response(
            monitor.body, parent_post_id=post_id, statsig_id=monitor.statsig_id
        )
        gen_result = await self._reclassify_or_return(gen_result)
        gen_result.source_post_id = post_id
        return gen_result

    async def animate_post(self, params: dict) -> VideoGenerationResult:
        """Use when: turning an existing image post into a video (img2vid shortcut).

        Canonical shape (dict API, matches :meth:`create_video` /
        :meth:`edit_image` — main-body prompt string + structured
        ``images`` list)::

            await client.animate_post({
                "images": ["post:<source-uuid>"],   # @1 = source
                "prompt": "cinematic zoom into @1",  # optional
                "animate_mode": "quick",              # optional, auto-inferred
                "timeout": 600,
            })

        Drives the post-page inline 动画 / Animate submenu added in
        the 2026-06 redesign. Equivalent to
        ``create_video({"images": ["post:<id>"], "prompt": "..."})``
        but uses the post-page direct surface (one fewer composition
        step). Three submenu items:

        * ``animate_mode="quick"`` → 快速动画化 — fastest img2vid,
          Grok's default normal-style prompting (ignores ``prompt``).
        * ``animate_mode="spicy"`` → 火辣 — spicy-mode img2vid
          (ignores ``prompt``).
        * ``animate_mode="add_prompt"`` → 添加提示 — opens the video
          composer; uses ``prompt``.

        Mode auto-inference (when ``animate_mode`` is omitted):

        * ``prompt`` present → ``"add_prompt"``.
        * ``prompt`` absent  → ``"quick"``.

        Args:
            params: Dict with keys from ANIMATE_KEYS.
                Required: ``images`` (list with one ``"post:<uuid>"``).
                Optional: ``prompt``, ``animate_mode``, ``timeout``
                (default 600 — img2vid is slower than image gen).

        Returns:
            VideoGenerationResult.

        Failure:
            * Missing / wrong-shape ``images`` (not exactly one
              ``"post:<uuid>"`` entry) → :class:`GrokConfigError`.
            * ``animate_mode="add_prompt"`` without ``prompt`` →
              :class:`GrokConfigError`.
            * ``animate_mode`` not in the three valid values →
              :class:`GrokConfigError`.
            * Post not found (404) → :class:`GrokAPIError`.
            * 动画 button absent (e.g. on video posts where this
              action doesn't apply) → :class:`GrokAPIError`.
            * Submenu item not found (Grok renamed) →
              :class:`GrokAPIError` with available items dumped.
            * Grok server returns ``Failed to download image from
              GCS`` (the 2026-06 source-URL bug also affects this
              path) → :class:`GrokAPIError` naming the bug and
              recommending ``create_video({"images": ["post:..."]})``
              instead (REST path constructs the URL correctly).
        """
        import asyncio
        import warnings

        from ._internal import parse_video_ndjson_response
        from .actions.extend_seed import enable_focus_emulation
        from .actions.network_monitor import CDPMonitor
        from .prompt_parser import classify_image_source
        from .schema import ANIMATE_KEYS, validate_params

        # v0.20: animate_post drove the post-page 动画 button as a separate
        # img2vid surface; animate() covers the same operation (and also
        # accepts local frames) through the canonical video path.
        warnings.warn(
            "animate_post(...) is deprecated (removed in v0.21): use "
            "animate({'frame': 'post:<id>', 'prompt': ...}). "
            "See docs/API_v0.20_redesign.md.",
            DeprecationWarning,
            stacklevel=2,
        )

        p = validate_params(params, ANIMATE_KEYS)
        images = p.get("images") or []
        if not images:
            raise GrokConfigError(
                "animate_post: 'images' is required (list with one "
                "'post:<uuid>' entry — the image to animate)"
            )
        src_kind, src_value = classify_image_source(images[0])
        if src_kind != "post":
            raise GrokConfigError(
                f"animate_post: images[0] must be 'post:<uuid>'; got {images[0]!r}"
            )
        if len(images) > 1:
            logger.warning(
                f"animate_post: only images[0] is used as the source "
                f"(extras ignored — animate_post is single-source by "
                f"design). To use refs in an img2vid prompt, use "
                f"create_video with @N markers instead. Got "
                f"{len(images)} images, using {images[0]!r}."
            )
        post_id = src_value
        prompt = p.get("prompt")
        animate_mode = p.get("animate_mode")
        timeout = p.get("timeout", 600)

        SUBMENU_LABELS = {
            "quick": ("快速动画化", "Quick animate"),
            "spicy": ("火辣", "Spicy"),
            "add_prompt": ("添加提示", "Add prompt"),
        }
        if animate_mode is None:
            animate_mode = "add_prompt" if prompt else "quick"
        if animate_mode not in SUBMENU_LABELS:
            raise GrokConfigError(
                f"animate_post: animate_mode must be one of "
                f"{list(SUBMENU_LABELS)!r}, got {animate_mode!r}"
            )
        if animate_mode == "add_prompt" and not prompt:
            raise GrokConfigError(
                "animate_post: animate_mode='add_prompt' requires the 'prompt' field"
            )
        if animate_mode in ("quick", "spicy") and prompt:
            logger.info(
                f"animate_post: animate_mode={animate_mode!r} ignores "
                f"the prompt (only 'add_prompt' uses it). Set "
                f"animate_mode='add_prompt' explicitly if you want the "
                f"prompt to take effect."
            )
        labels = SUBMENU_LABELS[animate_mode]

        await self._navigate_to_post_safe(post_id)
        await enable_focus_emulation(self._tab)

        async with CDPMonitor(self._tab, "/app-chat/conversations/new") as monitor:
            await asyncio.sleep(0.5 + random.uniform(0, 0.3))
            # Open the 动画 submenu (it renders as role=menuitem children).
            await self._click_inline_post_button("动画", "Animate")
            await asyncio.sleep(1.0 * self._ui_delay)
            await self._click_menuitem(*labels)

            # For add_prompt mode the submenu click opens the video composer
            # (editor + 生成视频 submit). Fill prompt and click submit.
            if animate_mode == "add_prompt":
                await asyncio.sleep(1.5 * self._ui_delay)
                escaped = prompt.replace("\\", "\\\\").replace("`", "\\`").replace("$", "\\$")
                fill = await self._tab.evaluate(
                    "(() => {"
                    "  const ed = document.querySelector('.tiptap.ProseMirror')"
                    "         || document.querySelector('[contenteditable=\"true\"]');"
                    "  if (!ed) return 'no-editor';"
                    "  ed.focus();"
                    "  document.execCommand('selectAll');"
                    "  document.execCommand('delete');"
                    f"  document.execCommand('insertText', false, `{escaped}`);"
                    "  return 'ok';"
                    "})()"
                )
                if fill == "no-editor":
                    raise GrokAPIError(
                        "animate_post(animate_mode='add_prompt'): composer "
                        "editor not found after submenu click."
                    )
                await asyncio.sleep(1 * self._ui_delay)
                await self._click_inline_post_button("生成视频", "Generate Video")

            if not await monitor.wait_for_request(timeout=10):
                raise GrokAPIError(
                    f"animate_post(animate_mode={animate_mode!r}): no "
                    f"/conversations/new request fired within 10s after "
                    f"submenu click."
                )
            await monitor.wait_for_body(timeout=timeout)

        # Capture GCS bug specifically — same Grok-side URL issue as
        # edit_image. REST primary path (create_video) constructs the
        # correct URL and works around it.
        if monitor.body and '"Failed to download image from GCS"' in monitor.body:
            raise GrokAPIError(
                f"animate_post({post_id!r}, animate_mode={animate_mode!r}): "
                f"Grok server returned 'Failed to download image from "
                f"GCS' — the 2026-06 UI constructs the source-image URL "
                f"with the wrong CDN subdomain (the same bug edit_image "
                f"hits). Workaround: use create_video({{'images': "
                f"['post:{post_id}'], 'prompt': ...}}) — that path "
                f"constructs the URL correctly via get_post_details."
            )

        gen_result = parse_video_ndjson_response(
            monitor.body, parent_post_id=post_id, statsig_id=monitor.statsig_id
        )
        gen_result = await self._reclassify_or_return(gen_result)
        gen_result.source_post_id = post_id
        return gen_result

    async def crop_post(self, post_id: str) -> bool:
        """Use when: opening the post-page crop tool and committing the default crop.

        2026-06 UI redesign added an inline 裁剪 / Crop button on post
        pages. Clicking it opens an inline crop tool with two new
        buttons at the bottom: 取消 (cancel) and 裁剪 (confirm). This
        method opens the tool and clicks the confirm button.

        Programmatic region selection is NOT supported yet — the crop
        UI uses a region-drag interaction (no canvas / slider / role
        elements expose the rectangle), and we haven't reverse-
        engineered the drag protocol. For now this method commits
        whatever default region Grok provides (typically the original
        aspect at full image bounds, i.e. effectively a no-op crop).
        Use the browser UI for region-specific crops; this API is
        useful mostly as a confirmation hook in larger workflows
        and as a smoke test that the inline button is wired up.

        Args:
            post_id: The image post UUID to crop.

        Returns:
            True if the crop tool was opened + confirmed.

        Failure:
            * Post not found (404) → GrokAPIError.
            * 裁剪 inline button absent → GrokAPIError with visible
              button dump (button may be conditional on post type).
            * Confirm-裁剪 button not found in the open tool →
              GrokAPIError (Grok may have renamed; the tool's two
              bottom buttons should be 取消 + 裁剪).
        """
        import asyncio
        import json as json_mod

        await self._navigate_to_post_safe(post_id)
        # Snapshot the visible 裁剪 buttons BEFORE click — there's
        # already a 裁剪 inline action button. The crop-confirm
        # button is the SECOND 裁剪 that appears after click.
        await self._click_inline_post_button("裁剪", "Crop")
        await asyncio.sleep(1.5 * self._ui_delay)

        # Now find the confirm — it's the 裁剪 button at the BOTTOM
        # of the page (next to a sibling 取消 button), not the
        # original inline action. Identify by the sibling 取消.
        click_confirm = (
            "(() => {"
            "  const norm = s => (s || '').trim();"
            "  const visible = el => {"
            "    const r = el.getBoundingClientRect();"
            "    return r.width > 0 && r.height > 0;"
            "  };"
            "  const all = Array.from(document.querySelectorAll('button'))"
            "    .filter(visible);"
            "  const cancel = all.find(b =>"
            "    ['取消', 'Cancel'].includes(norm(b.getAttribute('aria-label')))"
            "    || ['取消', 'Cancel'].includes(norm(b.innerText).split('\\n')[0])"
            "  );"
            "  if (!cancel) return JSON.stringify({ok: false, reason: 'no-cancel-sibling'});"
            "  const cancelRect = cancel.getBoundingClientRect();"
            "  const confirm = all.find(b => {"
            "    if (b === cancel) return false;"
            "    const label = norm(b.getAttribute('aria-label'))"
            "      || norm(b.innerText).split('\\n')[0];"
            "    if (!['裁剪', 'Crop'].includes(label)) return false;"
            "    const r = b.getBoundingClientRect();"
            "    return Math.abs(r.y - cancelRect.y) < 40;"
            "  });"
            "  if (!confirm) return JSON.stringify({ok: false, reason: 'no-confirm-next-to-cancel'});"
            "  const r = confirm.getBoundingClientRect();"
            "  const x = r.x + r.width/2, y = r.y + r.height/2;"
            "  const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,"
            "             pointerType:'mouse', button:0, pointerId:1, isPrimary:true};"
            "  confirm.dispatchEvent(new PointerEvent('pointerdown', o));"
            "  confirm.dispatchEvent(new MouseEvent('mousedown', o));"
            "  confirm.dispatchEvent(new PointerEvent('pointerup', o));"
            "  confirm.dispatchEvent(new MouseEvent('mouseup', o));"
            "  confirm.dispatchEvent(new MouseEvent('click', o));"
            "  return JSON.stringify({ok: true});"
            "})()"
        )
        raw = await self._tab.evaluate(click_confirm)
        try:
            result = json_mod.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            result = {}
        if not result.get("ok"):
            raise GrokAPIError(
                f"crop_post({post_id!r}): could not find the confirm "
                f"button inside the crop tool (reason="
                f"{result.get('reason')!r}). Grok may have changed the "
                f"crop UI structure — expected a 取消/Cancel + 裁剪/Crop "
                f"button pair next to each other."
            )
        await asyncio.sleep(1 * self._ui_delay)
        return True

    async def extend_current(
        self,
        *,
        seed_start: float | None = None,
        duration: str | None = None,
        prompt: str | None = None,
        timeout: int = 600,
        video_duration_hint: float | None = None,
    ) -> VideoGenerationResult:
        """Extend whatever post is currently selected on the tab.

        Lower-level primitive: opens "..." → 扩展, configures the
        filmstrip (duration + optional seed drag), fills the prompt,
        submits. Does NOT navigate. Caller is responsible for ensuring
        the correct post is selected via :meth:`select_post` first —
        otherwise extend operates on whatever Grok happens to be
        showing, which is the classic "extend silently serializes the
        chain" trap.

        When ``seed_start`` is None we skip the drag entirely; the
        filmstrip's native default handle position is the currently
        selected post's own tail, which is what a freshly-selected
        node's default state resolves to. Pass an explicit
        ``seed_start`` only for surgical mid-source seeding.

        See :meth:`extend_video` for the video_id-driven wrapper that
        composes ``select_post + extend_current`` — use that for the
        common case; use ``extend_current`` directly when composing
        with your own navigation logic.

        Args:
            seed_start: Specific seed timestamp in chain-coords; None
                uses the filmstrip's native default (selected post's
                own tail).
            duration: '6s' or '10s'. None keeps Grok's current toggle.
            prompt: Extend prompt. None leaves the UI's pre-filled text.
            timeout: Max seconds to wait for the generation response.
            video_duration_hint: Optional filmstrip-timeline length in
                seconds (equal to ``videoExtensionStartTime +
                videoDuration`` on the selected post). Skips a DOM
                bootstrap inside ``wait_for_filmstrip``. If omitted we
                bootstrap from the DOM.

        Returns:
            VideoGenerationResult. For full source-linkage metadata
            (source_video_id, seed_start_*, duration_s,
            cumulative_duration_s), use :meth:`extend_video`.
        """
        import asyncio

        from .actions.extend_seed import (
            SEED_DRIFT_TOLERANCE,
            click_generate,
            drag_seed_handle,
            enable_focus_emulation,
            fill_prompt,
            read_actual_seed_start,
            select_duration,
            wait_for_filmstrip,
        )
        from .actions.network_monitor import CDPMonitor

        if duration is not None and duration not in {"6s", "10s"}:
            logger.warning(
                f"Unknown duration {duration!r} (known: '6s', '10s'); "
                "passing through — Grok UI may reject."
            )

        # Focus emulation so CDP press/release events don't get dropped
        # when the window lacks OS focus.
        await enable_focus_emulation(self._tab)

        # 2026-07: video extend submits to POST /conversations/{id}/responses
        # (append to the source video's existing conversation), NOT
        # /conversations/new — same migration edit_image / img2vid-from-post
        # hit. Match the shared prefix + POST method to catch the submit
        # without latching onto the same-prefix GET hydration read. The
        # response HOISTS the video onto result.streamingVideoGenerationResponse
        # (parse_video_ndjson_response handles both nestings).
        async with CDPMonitor(self._tab, "/app-chat/conversations/", method="POST") as monitor:
            await asyncio.sleep(1 + random.uniform(0, 0.5))

            # 1. Click the inline 扩展/Extend button. As of 2026-06 the
            # legacy "..." → 扩展 menu walk is gone; the same action
            # moved to a direct inline button on the video post page.
            # Multi-locale: include both Chinese and English aria-label
            # variants Grok has used (the historical 扩展视频 / 延长视频
            # synonyms aren't currently active but cost nothing to keep
            # as fallbacks in case Grok reverts).
            await self._click_inline_post_button(
                "扩展",
                "Extend",
                "扩展视频",
                "延长视频",
                "Extend video",
                "Extend Video",
            )

            # 2. Wait for the filmstrip to mount.
            fs = await wait_for_filmstrip(
                self._tab, timeout=8.0, video_duration_hint=video_duration_hint
            )
            video_duration = fs["video_duration"]

            # 3. Duration toggle (must precede any drag — changing
            # duration resets the selection window).
            if duration is not None:
                await select_duration(self._tab, duration)
                fs = await wait_for_filmstrip(
                    self._tab, timeout=3.0, video_duration_hint=video_duration_hint
                )

            # 4. Drag only if caller asked for a specific seed — the
            # native handle already sits at the selected post's tail.
            actual_seed: float | None = None
            displayed_seed: int | None = None
            if seed_start is not None:
                await drag_seed_handle(
                    self._tab,
                    filmstrip_rect=fs["filmstrip_rect"],
                    handle_rect=fs["handle_rect"],
                    video_duration=video_duration,
                    seed_start=seed_start,
                )
                readback = await read_actual_seed_start(self._tab, video_duration=video_duration)
                actual_seed = readback["actual"]
                displayed_seed = readback["displayed"]
                if actual_seed is not None and abs(actual_seed - seed_start) > SEED_DRIFT_TOLERANCE:
                    raise GrokAPIError(
                        f"Seed drag drifted: requested {seed_start:.2f}s, "
                        f"landed at {actual_seed:.2f}s (tolerance "
                        f"{SEED_DRIFT_TOLERANCE}s). Filmstrip DOM may not "
                        "be stable; retry."
                    )

            # 5. Prompt
            if prompt is not None:
                await fill_prompt(self._tab, prompt)

            # 6. Submit
            await click_generate(self._tab)

            if not await monitor.wait_for_request(timeout=10):
                raise GrokAPIError(
                    "Extend did not trigger a POST /conversations/{new,"
                    "<id>/responses} request after clicking 生成视频. The "
                    "button may still be disabled (missing prompt? seed not "
                    "selected?) or the UI changed. Inspect the tab DOM for "
                    "the 扩展 / Extend button state to debug."
                )
            await monitor.wait_for_body(timeout=timeout)

        # Parse response. source_post_id on the base result defaults to
        # parentPostId from NDJSON; the wrapper (extend_video) will
        # override with the caller-provided source_video_id.
        gen_result = parse_video_ndjson_response(
            monitor.body, parent_post_id="", statsig_id=monitor.statsig_id
        )

        # Rate-limit / quota reclassification — see _reclassify_or_return
        # docstring for the design intent. Raises if a quota/rate-limit
        # toast is visible; otherwise returns gen_result unchanged.
        gen_result = await self._reclassify_or_return(gen_result)

        # Stash drag metadata on private fields so the wrapper can
        # surface it on VideoExtendResult without another round-trip.
        gen_result.__dict__["_extend_seed_actual"] = actual_seed
        gen_result.__dict__["_extend_seed_displayed"] = displayed_seed
        gen_result.__dict__["_extend_seed_requested"] = seed_start
        return gen_result

    async def extend_video(self, params, **legacy_kwargs) -> VideoExtendResult:
        """Use when: continuing an existing VIDEO (a new clip seeded from its tail or ``seed_start``).

        Returns a VideoExtendResult — branch on its ``moderation_kind``, no
        follow-up call: ``"uploaded_source"`` means this video is on Grok's
        stricter uploaded-photo path, so don't retry it. Extending a batch?
        Drop videos whose ``is_root_user_uploaded`` is True first (from
        :meth:`list_posts` / :meth:`get_post_details` — the flag is per post,
        so read it on the VIDEO, not its source image). No ``audio`` knob here:
        the extend overlay has no audio toggle (passing one warns).

        Canonical shape (v0.19.0+) — dict-style, matching create_video /
        create_image / edit_image::

            await client.extend_video({
                "video_id": "abc-123",
                "prompt": "continue the scene",
                "duration": "6s",
            })

        Thin composition of the public primitives :meth:`select_post`
        and :meth:`extend_current`, plus favorite-state cleanup and
        result enrichment. If you want the composition to be more
        explicit in your own code, you can call those two directly —
        ``extend_video`` is the convenience shape for the common case.

        Flow: ``select_post`` lands the tab on the requested post
        (correcting for Grok's SPA redirect-to-chain-tail behavior),
        then ``extend_current`` opens the extend panel and submits.
        With the correct post selected, the filmstrip's default handle
        position is video_id's own tail, so ``seed_start=None``
        produces fanout-safe branching without any drag. Explicit
        ``seed_start`` still triggers the drag for mid-source seeding.

        Args:
            params: Dict with keys from EXTEND_KEYS (see grok_web.schema).
                ``video_id`` is required; everything else is optional.
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            VideoExtendResult with new video_id, source linkage,
            moderation verdict, seed drift metadata, and
            duration_s / cumulative_duration_s.

        Failure:
            * ``select_post`` can't land on ``video_id``, the Extend control is
              missing, or the seed drag drifts outside
              ``SEED_DRIFT_TOLERANCE`` (1.0s) → GrokAPIError.
            * ``duration`` not offered by the extend overlay's duration menu →
              GrokAPIError (retryable=False; use "6s" / "10s").
            * Grok returned a ``video_id`` but the chain didn't grow (phantom
              extension) → :class:`GrokGenerationFailedError`
              (retryable=True — vary the prompt or ``seed_start``).
            * ``params`` not a dict (or, for the deprecated positional form, a
              ``video_id`` string), or ``video_id`` missing → TypeError.

        Legacy form (deprecated v0.19.0, removed v0.20.0)::

            await client.extend_video("abc-123", prompt="...", duration="6s")

        Still works but emits ``DeprecationWarning``.
        """
        import warnings

        from .schema import EXTEND_KEYS, validate_params

        if isinstance(params, str):
            warnings.warn(
                "extend_video(video_id, ...) positional/kwarg form is "
                "deprecated since v0.19.0; use extend_video({'video_id': ..., "
                "...}) for consistency with create_video / edit_image. "
                "Removed in v0.20.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            params = {"video_id": params, **legacy_kwargs}
        elif isinstance(params, dict):
            if legacy_kwargs:
                raise TypeError(
                    "extend_video: cannot mix dict params and kwargs. "
                    "Pass everything inside the dict."
                )
        else:
            raise TypeError(
                f"extend_video: first arg must be a dict (canonical) or "
                f"a video_id str (deprecated), got {type(params).__name__}"
            )

        p = validate_params(params, EXTEND_KEYS)
        video_id = p.get("video_id")
        if not video_id:
            raise TypeError("extend_video: 'video_id' is required in params dict")
        seed_start = p.get("seed_start")
        duration = p.get("duration")
        prompt = p.get("prompt")
        # extend_video defaults to 600s (not the shared schema default of 300)
        # for the same reason as create_video — extend under NSFW or queue
        # pressure regularly needs >300s. Read from the original `params`
        # dict so an explicit caller value still wins.
        timeout = params.get("timeout", 600)
        preserve_source_favorite_state = p.get("preserve_source_favorite_state", False)

        # One get_post_details call does double duty: the duration
        # hint (skips a wait_for_filmstrip bootstrap) and the
        # favorite-state snapshot if the caller opted in.
        try:
            details = await self.get_post_details(video_id)
        except Exception as e:
            raise GrokAPIError(
                f"extend_video: could not fetch post details for {video_id}: {e}"
            ) from e
        raw = details.raw_data or {}
        post = raw.get("post", raw)
        own = post.get("videoDuration")
        start = post.get("videoExtensionStartTime") or 0
        video_duration_hint: float | None = None
        if own is not None:
            video_duration_hint = float(start) + float(own)

        # Known Grok behavior: clicking 扩展 silently appends the
        # source video to favorites on every call. Only auto-revert
        # when the caller opts in AND we can confirm the source was
        # NOT favorited pre-call.
        was_source_favorited: bool | None = None
        if preserve_source_favorite_state:
            was_source_favorited = await self._get_favorited_state(video_id)
        elif not self._favorite_pollution_hinted:
            logger.info(
                "[extend_video] Grok auto-favorites the source video on "
                "each UI-driven extend call, which accumulates duplicate "
                "entries in the user's favorites tab. Pass "
                "preserve_source_favorite_state=True to have the connector "
                "snapshot-and-revert the state (only when the source was "
                "unambiguously not favorited pre-call — safe default). "
                "Hint fires once per client."
            )
            self._favorite_pollution_hinted = True

        # Correctness: select_post guarantees video_id is actually
        # shown even when Grok's SPA redirects to a descendant.
        await self.select_post({"post_id": video_id})

        gen_result = await self.extend_current(
            seed_start=seed_start,
            duration=duration,
            prompt=prompt,
            timeout=timeout,
            video_duration_hint=video_duration_hint,
        )

        # Duration enrichment from post metadata (skip moderated).
        duration_s: int | None = None
        cumulative_duration_s: float | None = None
        if not gen_result.moderated and gen_result.video_id:
            duration_s, cumulative_duration_s = await self._fetch_video_duration(
                gen_result.video_id
            )

        # Phantom detection: Grok occasionally returns a structurally
        # valid streamingVideoGenerationResponse (with a UUID-formatted
        # videoId and moderated=False) even though no real extension
        # occurred — the "new" post just echoes the source's metadata
        # and eventually becomes unfetchable. Observed on specific
        # prompt+source combinations where the pipeline silently drops
        # the generation upstream of the usual moderation verdict.
        #
        # Signal: a real extension always grows chain-coord duration
        # past the source's own tail (which we already computed as
        # video_duration_hint). If the new post reports
        # cumulative_duration_s <= source_tail, the response was fake.
        # Restore favorite state BEFORE we raise so retry loops don't
        # leave the user's account in a weird state.
        if preserve_source_favorite_state and was_source_favorited is False:
            try:
                await self.unfavorite_post(video_id)
            except Exception as _e:
                logger.warning(
                    f"[extend_video] could not restore favorite state for {video_id}: {_e}"
                )
        if (
            not gen_result.moderated
            and gen_result.video_id
            and video_duration_hint is not None
            and cumulative_duration_s is not None
            and cumulative_duration_s <= video_duration_hint + 0.01  # float slack
        ):
            from .exceptions import GrokGenerationFailedError

            raise GrokGenerationFailedError(
                f"extend_video: phantom response — Grok returned video_id "
                f"{gen_result.video_id!r} with moderated=False but "
                f"cumulative_duration_s ({cumulative_duration_s:.2f}s) did "
                f"not grow past the source's own tail "
                f"({video_duration_hint:.2f}s). No real extension occurred; "
                "Grok silently dropped the generation upstream of the "
                "usual moderation verdict. The returned video_id will "
                "typically become unfetchable within seconds. Retrying "
                "with the same prompt may reproduce; vary the prompt "
                "phrasing or seed_start to recover."
            )

        # Recover seed drag metadata stashed by extend_current.
        seed_actual = gen_result.__dict__.get("_extend_seed_actual")
        seed_displayed = gen_result.__dict__.get("_extend_seed_displayed")
        seed_requested = gen_result.__dict__.get("_extend_seed_requested")

        # is_persisted probe — see VideoGenerationResult docstring for
        # rationale. ~150ms; best-effort.
        is_persisted: bool | None = None
        if gen_result.video_id:
            try:
                await self.get_post_details(gen_result.video_id)
                is_persisted = True
            except GrokNotFoundError:
                is_persisted = False
            except Exception:
                pass

        return VideoExtendResult(
            video_id=gen_result.video_id,
            source_video_id=video_id,
            parent_post_id=gen_result.parent_post_id or video_id,
            moderated=gen_result.moderated,
            is_root_user_uploaded=gen_result.is_root_user_uploaded,
            progress=gen_result.progress,
            mode=gen_result.mode,
            model_name=gen_result.model_name,
            conversation_id=gen_result.conversation_id,
            statsig_id=gen_result.statsig_id,
            seed_start_requested=seed_requested,
            seed_start_actual=seed_actual,
            seed_start_displayed=seed_displayed,
            duration_s=duration_s,
            cumulative_duration_s=cumulative_duration_s,
            is_persisted=is_persisted,
        )

    async def get_thumbnails(self, post_id: str) -> list[dict]:
        """Get image thumbnails on a post page.

        Navigates to the post, switches to image view, and returns
        all thumbnail buttons.

        Args:
            post_id: The post UUID

        Returns:
            List of dicts: [{"index": 1, "name": "Thumbnail 1", "ref": "..."}]
            Empty list if post has only one image.
        """
        from .actions.navigation import navigate_to_post
        from .actions.post_image import get_thumbnails
        from .actions.post_media import switch_to_image_view

        await navigate_to_post(self._tab, post_id, delay=self._ui_delay)
        await switch_to_image_view(self._tab, delay=self._ui_delay)
        return await get_thumbnails(self._tab)

    async def select_thumbnail(self, post_id: str, index: int) -> bool:
        """Select an image thumbnail on a post page.

        Navigates to the post, switches to image view, and clicks
        the thumbnail at the given 1-based index.

        Args:
            post_id: The post UUID
            index: 1-based thumbnail index

        Returns:
            True if thumbnail was clicked

        Raises:
            GrokAPIError: If thumbnail not found
        """
        from .actions.navigation import navigate_to_post
        from .actions.post_image import select_thumbnail
        from .actions.post_media import switch_to_image_view

        await navigate_to_post(self._tab, post_id, delay=self._ui_delay)
        await switch_to_image_view(self._tab, delay=self._ui_delay)
        return await select_thumbnail(self._tab, index, delay=self._ui_delay)

    async def _download_video_by_url(self, video_url: str, output_path: Path) -> Path:
        """Download a video file by URL using the browser's fetch API.

        Grok's video CDN has two slightly different auth modes depending
        on which storage tier the asset lives in:

        1. ``imagine-public.x.ai/.../share-videos/...`` — accepts
           ``?dl=1`` + ``credentials: 'omit'``. This is the path used
           by most create_video / extend_video outputs.
        2. ``assets.grok.com/...`` (signed URL) — rejects
           ``?dl=1`` with HTTP 403; needs ``credentials: 'include'``.
           Happens when Grok routes certain extend outputs through
           authenticated storage.

        Try (1) first (common case, fastest), fall back to (2) on
        4xx/5xx. Each attempt is a page-context fetch that returns
        headers + body or an error code.
        """
        import asyncio
        import base64
        import json as json_module

        # Ensure we're on grok.com (required for proper cookie context)
        current_url = await self._tab.evaluate("window.location.href", await_promise=False)
        if not current_url or "grok.com" not in str(current_url):
            await self._tab.get(f"{self.BASE_URL}/imagine")
            await asyncio.sleep(3)

        async def _fetch(fetch_url: str, credentials: str) -> dict:
            js_code = f"""
            (async () => {{
                try {{
                    const response = await fetch({json_module.dumps(fetch_url)}, {{
                        credentials: '{credentials}',
                        mode: 'cors'
                    }});
                    if (!response.ok) {{
                        return JSON.stringify({{
                            "status": response.status,
                            "error": "HTTP " + response.status + " " + response.statusText
                        }});
                    }}
                    const buffer = await response.arrayBuffer();
                    const bytes = new Uint8Array(buffer);
                    let binary = '';
                    const chunkSize = 8192;
                    for (let i = 0; i < bytes.length; i += chunkSize) {{
                        const chunk = bytes.slice(i, i + chunkSize);
                        binary += String.fromCharCode.apply(null, chunk);
                    }}
                    const base64 = btoa(binary);
                    return JSON.stringify({{"status": 200, "data": base64}});
                }} catch (e) {{
                    return JSON.stringify({{"status": 0, "error": e.message}});
                }}
            }})()
            """
            # Transport-aware: a video's base64 is megabytes, far past the
            # extension bridge's ~1 MiB message cap (see _evaluate_string).
            raw = await self._evaluate_string(js_code)
            return json_module.loads(raw)

        # Build attempt list: (url_to_fetch, credentials_mode, description)
        sep = "&" if "?" in video_url else "?"
        attempts = [
            (f"{video_url}{sep}dl=1", "omit", "dl=1 + omit (standard)"),
            (video_url, "include", "no-dl + include-creds (signed URLs)"),
            (video_url, "omit", "no-dl + omit (permissive CDN)"),
        ]

        last_error = None
        for fetch_url, creds, desc in attempts:
            result = await _fetch(fetch_url, creds)
            if result.get("status") == 200:
                video_data = base64.b64decode(result["data"])
                output_path.parent.mkdir(parents=True, exist_ok=True)
                # Explicit flush + fsync + post-close size check. On
                # Windows, Path.write_bytes returns before the OS finishes
                # making the file readable to other processes — a caller
                # that subprocesses ffprobe immediately can hit empty/
                # partial state ~20-30% of the time. fsync forces the
                # writeback before we return; the size check catches the
                # rare disk-full / truncated-write case.
                import os as _os

                with open(output_path, "wb") as _f:
                    _f.write(video_data)
                    _f.flush()
                    _os.fsync(_f.fileno())
                actual = output_path.stat().st_size
                if actual != len(video_data):
                    raise GrokAPIError(
                        f"download_video: size mismatch after write — "
                        f"expected {len(video_data)} bytes, got {actual} "
                        f"(URL: {video_url[:80]}). Disk full or filesystem "
                        "race; retry the call."
                    )
                logger.debug(
                    "[download_video] success via %s for %s",
                    desc,
                    video_url[:80],
                )
                return output_path
            last_error = result.get("error", "Unknown error")
            logger.debug(
                "[download_video] %s failed: %s — trying next strategy",
                desc,
                last_error,
            )

        raise GrokAPIError(
            f"Download failed after all fallback strategies. "
            f"URL: {video_url[:100]}, Last error: {last_error}"
        )

    async def edit_image(self, params: dict) -> ImageEditResult:
        """Edit an image to generate new variations, with optional refs.

        Canonical shape (v0.18.0+) — semi-structured ``prompt`` + ``images``::

            await client.edit_image({
                "prompt": "edit @1 to add ropes from @2 colored like @3",
                "images": ["post:source", "post:ref_a", "post:ref_b"],
            })

        ``images[0]`` is the post being edited; ``images[1:]`` are
        reference images. ``@1`` in the prompt = source, ``@2..@N+1`` =
        refs. Each entry may be ``"post:<uuid>"`` (Grok auto-downloads
        the media into a temp file and re-uploads) or a local file
        path.

        Args:
            params: Dict with keys from EDIT_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            ImageEditResult with image URLs and moderation info.

        Raises:
            GrokAPIError(WKE=imagine:invalid-parent-post): The source post
                ``images[0]`` is rejected by Grok's server-side lineage
                validator. As of 2026-04 this fires for **chain-root
                posts** — image posts that have video descendants. Such
                posts can be viewed normally but Grok refuses them as an
                edit_image source. Workarounds: (a) use a non-chain-root
                image post as source, or (b) pass the chain-root post as
                a *reference* image (``images=[<other_source>,
                'post:<chain_root>']``) rather than as the source.

        Examples:
            # Single-source (no refs) — direct REST when sid available
            await client.edit_image({
                "prompt": "add wings",
                "images": ["post:abc-123"],
            })

            # Multi-ref — uses UI path (REST single-ref-only today)
            await client.edit_image({
                "prompt": "@1 character with @2 outfit and @3 lighting",
                "images": ["post:src", "post:outfit_ref", "post:light_ref"],
            })

            # Legacy shape (deprecated, still works with a DeprecationWarning):
            await client.edit_image({
                "post_id": "abc-123",
                "edit_prompt": "add wings",
            })
        """
        import warnings

        from .prompt_parser import classify_image_source
        from .schema import EDIT_KEYS, validate_params

        p = validate_params(params, EDIT_KEYS)

        # Canonical input is `prompt` + `images`. Legacy is `post_id` +
        # `edit_prompt`; normalize and warn. Either form works through
        # v0.18.x; legacy form will be removed in v0.19.0.
        canonical_prompt = p.get("prompt")
        canonical_images = p.get("images")
        legacy_post_id = p.get("post_id")
        legacy_edit_prompt = p.get("edit_prompt")

        if canonical_images is None and legacy_post_id:
            warnings.warn(
                "edit_image: 'post_id' is deprecated since v0.18.0; "
                "use images=[f'post:{post_id}', ...] instead. "
                "post_id will be removed in v0.19.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            canonical_images = [f"post:{legacy_post_id}"]
        if canonical_prompt is None and legacy_edit_prompt is not None:
            warnings.warn(
                "edit_image: 'edit_prompt' is deprecated since v0.18.0; "
                "use 'prompt' instead. edit_prompt will be removed in v0.19.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            canonical_prompt = legacy_edit_prompt

        if not canonical_images:
            raise GrokAPIError(
                "edit_image: 'images' is required (or legacy 'post_id'). "
                "First entry is the post being edited; rest are references."
            )
        if canonical_prompt is None:
            raise GrokAPIError("edit_image: 'prompt' is required (or legacy 'edit_prompt').")

        source_kind, source_value = classify_image_source(canonical_images[0])
        if source_kind != "post":
            raise GrokAPIError(
                f"edit_image: images[0] (the source being edited) must be "
                f"'post:<uuid>'; got {canonical_images[0]!r}"
            )

        # Re-bind to the existing local names so the rest of the body
        # (REST primary + UI fallback) doesn't need rewriting.
        post_id = source_value
        edit_prompt = canonical_prompt
        ref_specs: list[str] = list(canonical_images[1:])
        # References are consumed by VIDEO generation only — reject 'ref:<id>'
        # among the edit reference images with a clear pointer.
        if any(str(s).startswith("ref:") for s in ref_specs):
            raise GrokAPIError(
                "edit_image: 'ref:<id>' reference sources are not supported — "
                "Grok consumes references only in video gen. Use "
                "create_video({'images': ['ref:<id>'], 'prompt': ...}) to "
                "generate a video with a consistent referenced character."
            )

        timeout = p.get("timeout", 60)

        # Multi-ref always takes the UI path. The direct REST primary
        # was built for single-ref edits; multi-ref via REST would need
        # an extra probe of Grok's image_edit payload shape that we
        # haven't done. UI is naturally paced and verified working.
        if ref_specs:
            import tempfile

            tmpdir = Path(tempfile.mkdtemp(prefix="grok_edit_refs_"))
            try:
                ref_paths = await self._resolve_image_refs_to_local(ref_specs, tmpdir)
                await self.select_post({"post_id": post_id})
                return await self.edit_current(
                    edit_prompt,
                    timeout=timeout,
                    source_post_id=post_id,
                    reference_images=ref_paths,
                )
            finally:
                for f in tmpdir.iterdir():
                    f.unlink(missing_ok=True)
                tmpdir.rmdir()
        import asyncio
        import json as json_mod

        from ai_dev_browser import cdp

        d = self._ui_delay

        # 2026-04 edit_image dispatch:
        #
        # Grok's post pages redirect /imagine/post/<image_id> to the
        # tail video when the image has video descendants, which
        # collapses the UI driving path on any non-trivial chain — the
        # sidebar no longer shows the root image thumbnail, and the "…"
        # menu's image-context items (Custom / Spicy / Normal / 删除帖子)
        # are replaced by video-context items (扩展 / 删除视频).
        #
        # Primary path: POST /rest/app-chat/conversations/new directly
        # via page-context fetch, using the payload shape Grok's own UI
        # sends. Works on any chain depth since it doesn't touch UI
        # state. Requires a cached x-statsig-id — populated by the
        # snitch whenever the session has previously fired
        # /rest/app-chat/conversations/new (any create_video /
        # extend_video / edit_image call).
        #
        # Fallback path: UI driving (kept for sessions where the sid
        # cache is cold — e.g. edit_image is the very first generation
        # call of the session). Works for shallow chains; raises a
        # clear error on deep chains telling the caller to run any
        # other generation call first to warm the sid cache.

        statsig_id: str | None = None
        if self._statsig_snitch is not None:
            statsig_id = await self._statsig_snitch.get(
                "/rest/app-chat/conversations/new", timeout=0.1
            )

        if not statsig_id:
            # No sid yet — fall back to UI path.
            return await self._edit_image_via_ui(post_id, edit_prompt, timeout)

        # Ensure we're on grok.com (for cookie context on the fetch).
        current_url_raw = await self._tab.evaluate("window.location.href", await_promise=False)
        if not current_url_raw or "grok.com" not in str(current_url_raw):
            await self._tab.get(f"{self.BASE_URL}/imagine")
            await asyncio.sleep(3 * d)

        # Set up network monitoring
        await self._tab.send(cdp.network.enable())

        captured_data = {"conversation_id": None, "images": {}}

        async def handle_response(event: cdp.network.ResponseReceived):
            url = event.response.url
            # Only match the specific video generation endpoint, not conversation list
            if "/app-chat/conversations/new" in url:
                captured_data["request_id"] = event.request_id

        async def handle_loading_finished(event: cdp.network.LoadingFinished):
            if captured_data.get("request_id") == event.request_id:
                try:
                    body_result = await self._tab.send(
                        cdp.network.get_response_body(request_id=event.request_id)
                    )
                    body = body_result[0] if isinstance(body_result, tuple) else str(body_result)

                    # Parse NDJSON response
                    for line in body.strip().split("\n"):
                        if not line:
                            continue
                        try:
                            data = json_mod.loads(line)
                            result = data.get("result", {})

                            # Capture conversation ID
                            if isinstance(result, dict) and "conversation" in result:
                                captured_data["conversation_id"] = result["conversation"].get(
                                    "conversationId"
                                )

                            # Capture image generation responses (both nestings)
                            _ingest_edit_image_line(data, captured_data["images"])
                        except json_mod.JSONDecodeError:
                            continue
                except Exception:
                    pass

        self._tab.add_handler(cdp.network.ResponseReceived, handle_response)
        self._tab.add_handler(cdp.network.LoadingFinished, handle_loading_finished)

        # Wait for page to load
        await asyncio.sleep(3 * d)

        # Resolve the source image's public URL. The image_edit endpoint
        # wants a resolvable https URL in imageReferences; using the
        # mediaUrl from post metadata handles user-uploaded images
        # (which live at a different CDN path than Grok-generated ones)
        # as well as the share-images path we'd otherwise construct.
        #
        # On GrokNotFoundError, we used to fall straight to UI (v0.19.5).
        # That made the chain-root edit case dependent on the UI menu
        # working — which it doesn't (the chain-root layout has both
        # image-card and video-card menus and Grok's menu items reflect
        # global viewport state, not which trigger we click). v0.19.10
        # tries the constructed-URL pattern on 404 and stays in the REST
        # path; if Grok rejects the request later (4xx), the existing
        # 4xx-fallback-to-UI handler still kicks in.
        constructed_media_url = f"https://imagine-public.x.ai/imagine-public/images/{post_id}.jpg"
        try:
            src_details = await self.get_post_details(post_id)
        except GrokNotFoundError:
            logger.info(
                "edit_image: get_post_details(%s) returned 404 — post "
                "exists at the UI layer but REST media/post/get can't "
                "resolve it (common for edit_image-derived chain-root "
                "posts in 2026-04). Trying the constructed-URL pattern "
                "(%s) with REST; will fall through to UI on 4xx.",
                post_id,
                constructed_media_url,
            )
            src_details = None
        except Exception as e:
            raise GrokAPIError(
                f"edit_image: could not fetch post details for {post_id}: {e}"
            ) from e
        src_media_url = (src_details.media_url if src_details else None) or constructed_media_url

        # statsig_id already resolved at top of edit_image — reuse.
        # Build the exact request body Grok's own UI sends. Captured
        # 2026-04-22 by observing a successful edit_image UI run.
        request_body = {
            "temporary": True,
            "modelName": "imagine-image-edit",
            "message": edit_prompt,
            "enableImageGeneration": True,
            "returnImageBytes": False,
            "returnRawGrokInXaiRequest": False,
            "enableImageStreaming": True,
            "imageGenerationCount": 2,
            "forceConcise": False,
            "toolOverrides": {"imageGen": True},
            "enableSideBySide": True,
            "sendFinalMetadata": True,
            "isReasoning": False,
            "disableTextFollowUps": True,
            "responseMetadata": {
                "modelConfigOverride": {
                    "modelMap": {
                        "imageEditModelConfig": {
                            "imageReferences": [src_media_url],
                            "parentPostId": post_id,
                        },
                        "imageEditModel": "imagine",
                    }
                }
            },
            "disableMemory": False,
            "forceSideBySide": False,
        }

        # POST via page-context fetch. This runs in the grok.com origin,
        # so session cookies flow automatically. We include x-statsig-id
        # manually — Grok's own JS adds it server-side but a page-fetch
        # from our injected JS does not.
        fetch_js = r"""
            (async (body, sid) => {
                try {
                    const headers = {'Content-Type': 'application/json'};
                    if (sid) headers['x-statsig-id'] = sid;
                    const r = await fetch('/rest/app-chat/conversations/new', {
                        method: 'POST',
                        headers: headers,
                        body: body,
                        credentials: 'include',
                    });
                    // Always read body text — the server returns the NDJSON
                    // stream for successes but an error object for 4xx.
                    const text = await r.text();
                    return JSON.stringify({
                        status: r.status,
                        ok: r.ok,
                        body: text.slice(0, 500),
                    });
                } catch (e) {
                    return JSON.stringify({
                        ok: false,
                        error: (e && e.name) ? e.name + ': ' + e.message : String(e),
                    });
                }
            })(__BODY__, __SID__)
        """.replace("__BODY__", json_mod.dumps(json_mod.dumps(request_body))).replace(
            "__SID__", json_mod.dumps(statsig_id) if statsig_id else "null"
        )
        post_result_raw = await self._tab.evaluate(fetch_js, await_promise=True)
        try:
            post_result = (
                json_mod.loads(post_result_raw) if isinstance(post_result_raw, str) else {}
            )
        except Exception:
            post_result = {}
        if not post_result.get("ok"):
            status = post_result.get("status")
            err = post_result.get("error", "unknown")
            body_preview = post_result.get("body", "")
            # Any 4xx from /rest/app-chat/conversations/new means Grok's
            # REST validator rejected the request — observed reasons
            # include anti-bot rules (rapid successive calls), lineage
            # checks on certain post classes (chain-root edit_image
            # outputs), or statsig drift between cache and server. All
            # of these are recoverable via the UI path which Grok treats
            # as higher-trust (DOM-paced, full session context). Drop
            # the cached sid so the next call probes fresh, then fall
            # through. 5xx is genuine server-side and not UI-recoverable
            # so it still raises.
            if isinstance(status, int) and 400 <= status < 500:
                # Fail-fast: Grok's server-side lineage validator rejects
                # certain post classes as edit_image source. The signal
                # is the WKE (well-known error) code in the response body.
                # As of 2026-04, the relevant one is
                # ``imagine:invalid-parent-post`` — emitted for chain-root
                # posts (image posts with video descendants). Falling
                # back to UI doesn't help (UI hits the same validator
                # via /conversations/new), so save the round-trip and
                # tell the caller exactly what happened + the workaround.
                if "invalid-parent-post" in body_preview.lower():
                    raise GrokAPIError(
                        f"edit_image: post {post_id} cannot be used as an "
                        f"edit_image source — Grok server-side validator "
                        f"rejected it (WKE=imagine:invalid-parent-post). "
                        f"This typically means the post is a chain root "
                        f"(an image post that has video descendants) or "
                        f"has lineage state that disqualifies it as an "
                        f"edit source. The UI path also fails on these "
                        f"posts, so the connector skips that fallback. "
                        f"Workarounds: (a) use a non-chain-root image "
                        f"post as the source; (b) pass this post as a "
                        f"reference image instead of as the source "
                        f"(``images=[<other-source>, 'post:{post_id}']``). "
                        f"Original error body: {body_preview!r}"
                    )

                reason = (
                    "anti-bot"
                    if "anti-bot" in body_preview.lower()
                    else f"validator-rejected ({status})"
                )
                logger.info(
                    "edit_image REST path got HTTP %d (%s) — falling back to UI path. body=%r",
                    status,
                    reason,
                    body_preview[:200],
                )
                if self._statsig_snitch is not None:
                    self._statsig_snitch._by_endpoint.pop("/rest/app-chat/conversations/new", None)
                # Detach the current network handlers so the UI fallback's
                # own handlers don't double-fire on the same events.
                try:
                    self._tab.remove_handler(cdp.network.ResponseReceived, handle_response)
                    self._tab.remove_handler(cdp.network.LoadingFinished, handle_loading_finished)
                except Exception:
                    pass
                return await self._edit_image_via_ui(post_id, edit_prompt, timeout)
            raise GrokAPIError(
                f"edit_image REST POST failed: status={status}, "
                f"error={err}, body={body_preview!r}, "
                f"statsig_id={'present' if statsig_id else 'MISSING'}"
            )

        # Wait for the edit stream to settle (see _EDIT_STREAM_SETTLE_S).
        loop = asyncio.get_event_loop()
        start_time = loop.time()
        last_change = start_time
        last_sig: tuple[int, int] | None = None
        while loop.time() - start_time < timeout:
            imgs = captured_data["images"]
            completed = [img for img in imgs.values() if img.get("progress") == 100]
            sig = (len(imgs), len(completed))
            if sig != last_sig:
                last_sig = sig
                last_change = loop.time()
            # Done when every streamed image is complete and the stream has
            # gone quiet — adaptive to Grok sending 1 (2026-07) or 2 images.
            if (
                completed
                and len(completed) == len(imgs)
                and loop.time() - last_change >= _EDIT_STREAM_SETTLE_S
            ):
                break
            await asyncio.sleep(0.5)

        # Build result
        images = list(captured_data["images"].values())
        logger.info(
            "edit_image REST: %d image(s) in %.1fs (%d completed)",
            len(images),
            loop.time() - start_time,
            sum(1 for i in images if i.get("progress") == 100),
        )

        return ImageEditResult(
            post_id=post_id,
            edit_prompt=edit_prompt,
            images=images,
            conversation_id=captured_data.get("conversation_id"),
        )

    async def edit_current(
        self,
        edit_prompt: str,
        *,
        timeout: int = 300,
        source_post_id: str | None = None,
        reference_images: list[Path] | None = None,
    ) -> ImageEditResult:
        """Use when: source image already selected on tab; edit via inline composer.

        Lower-level primitive of :meth:`edit_image`. Drives the
        post-page inline edit composer that Grok added in the 2026-06
        UI redesign (the legacy "..." → Custom → 图片 menu flow no
        longer exists). Switches viewport to image-mode, verifies the
        composer is present, types the prompt (clearing any pre-fill
        from a prior 编辑提示 click), uploads optional reference
        images, clicks 编辑/Edit, and waits for the NDJSON image
        responses. Does NOT navigate — caller selects the source via
        :meth:`select_post` first.

        Reference images: the source post is always implicit ``@1``
        in the prompt. Each path in ``reference_images`` becomes
        ``@2, @3, ...`` in order. So a 2-ref edit with
        ``edit_prompt = "edit @1 to add ropes from @2 colored like @3"``
        and ``reference_images=[ref_a, ref_b]`` resolves as:
        @1 = source (current selection), @2 = ref_a, @3 = ref_b.

        ``source_post_id`` is used only for result metadata
        (``ImageEditResult.post_id``); it does not affect the UI walk.

        Args:
            edit_prompt: The edit instruction text. May contain
                ``@N`` markers (1 = source, 2..N = reference_images).
            timeout: Max seconds to wait for both candidate images to
                reach progress=100 (default 300). Returns early on
                any typed server error.
            source_post_id: Optional label for the result.
            reference_images: Optional local file paths uploaded as
                additional refs. Up to ~6 (Grok UI cap). Use
                :meth:`edit_image` if you want the connector to
                resolve ``post:<uuid>`` / file paths for you.

        Returns:
            ImageEditResult. ``post_id`` reflects ``source_post_id``
            (or empty). ``images`` is empty when Grok moderates the
            output server-side or rejects the request.

        Failure:
            * Inline composer not present on the post page → typed
              GrokAPIError with the visible-button dump for triage
              (post may not be an editable surface).
            * Server returns ``Failed to download image from GCS``
              (a 2026-06 Grok-side URL inconsistency between display
              and edit CDN paths) → typed GrokAPIError with the
              REST-primary warmup workaround spelled out.
            * Reference-image upload didn't reach the expected count
              within 15s → typed GrokAPIError.
        """
        import asyncio
        import json as json_mod

        from ai_dev_browser import cdp

        from .actions.extend_seed import enable_focus_emulation

        d = self._ui_delay

        await self._tab.send(cdp.network.enable())

        # request_ids is a SET (not single value) — Grok's 2026-06 UI
        # fires the edit POST multiple times per submit click (observed:
        # 1–3 calls per click; auto-like + edit + retry internal). The
        # pre-2026-06 single-id capture overwrote and missed the real
        # image-edit response in that race. Track all.
        #
        # 2026-07: the submit endpoint moved from /conversations/new to
        # /conversations/{id}/responses (see _is_edit_stream_url). The
        # same post page also *hydrates* that conversation on load, which
        # replays the source's prior images through the identical stream
        # shape — so we clear captured images right before the submit
        # click (below) to avoid ingesting stale history as edit output.
        captured_data: dict[str, Any] = {
            "conversation_id": None,
            "images": {},
            "request_ids": set(),
            "server_error": None,  # e.g. "Failed to download image from GCS"
        }

        async def handle_response(event: cdp.network.ResponseReceived):
            url = event.response.url
            if _is_edit_stream_url(url):
                captured_data["request_ids"].add(event.request_id)

        async def handle_loading_finished(event: cdp.network.LoadingFinished):
            if event.request_id not in captured_data["request_ids"]:
                return
            try:
                body_result = await self._tab.send(
                    cdp.network.get_response_body(request_id=event.request_id)
                )
                body = body_result[0] if isinstance(body_result, tuple) else str(body_result)
                # 2026-06: short non-NDJSON error bodies surface server-side
                # rejections (e.g. ``{"error":{"code":13,"message":"Failed
                # to download image from GCS"}}``). Capture the message so
                # the wait-loop expiry can surface a typed error instead of
                # an empty ImageEditResult silently.
                stripped = body.strip()
                if stripped.startswith("{") and '"error"' in stripped[:50]:
                    try:
                        err_obj = json_mod.loads(stripped)
                        err = err_obj.get("error") if isinstance(err_obj, dict) else None
                        if isinstance(err, dict):
                            captured_data["server_error"] = err.get("message") or str(err)
                    except json_mod.JSONDecodeError:
                        pass
                for line in body.strip().split("\n"):
                    if not line:
                        continue
                    try:
                        data = json_mod.loads(line)
                        result = data.get("result", {})
                        if isinstance(result, dict) and "conversation" in result:
                            captured_data["conversation_id"] = result["conversation"].get(
                                "conversationId"
                            )
                        _ingest_edit_image_line(data, captured_data["images"])
                    except json_mod.JSONDecodeError:
                        continue
            except Exception:
                pass

        self._tab.add_handler(cdp.network.ResponseReceived, handle_response)
        self._tab.add_handler(cdp.network.LoadingFinished, handle_loading_finished)

        await asyncio.sleep(1 * d)
        await enable_focus_emulation(self._tab)

        # 0. Switch viewport to image mode. select_post locks the URL
        # onto the source image, but on posts with video descendants
        # Grok's viewport defaults to the tail video — and the inline
        # 编辑/Edit submit binds to the *visible* media, so a
        # video-mode viewport would route our edit prompt into 动画
        # (animate / img2vid) instead of image-edit. switch_to_image_view
        # is a no-op when the viewport is already image-mode.
        from .actions.post_media import switch_to_image_view

        await switch_to_image_view(self._tab, delay=d)

        # 1. Verify the post-page edit composer is present. As of
        # 2026-06 Grok flattened the post-page UI: the old "..." menu
        # (Custom / Spicy / Normal / 编辑图像) now holds only 报告问题
        # (Report Issue), and every action moved to inline buttons.
        # The image-edit composer is always rendered on the post page
        # — a ProseMirror editor at the bottom plus an 编辑/Edit submit
        # button next to it. Submit stays disabled until the editor
        # has text. Note: 编辑提示/Edit-prompt is a separate convenience
        # button that *pre-fills* the editor with the source post's
        # original prompt — we deliberately skip it because the caller
        # supplies their own edit_prompt and a source-prompt pre-fill
        # would race our subsequent insertText.
        composer_ready_raw = await self._tab.evaluate(
            r"""
            (() => {
                const norm = s => (s || '').trim();
                const visible = el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const ed = document.querySelector('.tiptap.ProseMirror')
                        || document.querySelector('[contenteditable="true"]');
                const buttons = Array.from(document.querySelectorAll('button'))
                    .filter(visible);
                const editBtn = buttons.find(b =>
                    ['编辑', 'Edit'].includes(norm(b.getAttribute('aria-label')))
                );
                const visibleLabels = buttons.map(b =>
                    norm(b.getAttribute('aria-label'))
                    || norm(b.innerText).split('\n')[0].slice(0, 20)
                ).filter(t => t).slice(0, 40);
                return JSON.stringify({
                    has_editor: !!ed,
                    has_edit_submit: !!editBtn,
                    visible_labels: visibleLabels,
                });
            })()
            """
        )
        try:
            composer_ready = (
                json_mod.loads(composer_ready_raw) if isinstance(composer_ready_raw, str) else {}
            )
        except Exception:
            composer_ready = {}
        if not composer_ready.get("has_editor") or not composer_ready.get("has_edit_submit"):
            raise GrokAPIError(
                f"edit_current: post-page image-edit composer not present "
                f"(editor={composer_ready.get('has_editor')!r}, "
                f"编辑/Edit button="
                f"{composer_ready.get('has_edit_submit')!r}). The post "
                f"may not be an editable surface (e.g. moderated content, "
                f"chain-root images with video-only descendants where "
                f"Grok routes to the 动画 / animate panel instead). "
                f"Workaround: pass this post as a reference image via "
                f"edit_image(images=[<other-source>, 'post:<this>']). "
                f"Visible inline labels: "
                f"{composer_ready.get('visible_labels', [])!r}."
            )

        # 4b. Upload reference images (if any). One setFileInputFiles call
        # for ALL refs — calling it multiple times REPLACES rather than
        # appends. Probe-verified: the source post is the implicit @1 in
        # Grok's @ popup; each upload becomes @2, @3, ... in order.
        if reference_images:
            from ai_dev_browser import cdp as _cdp_refs

            from .actions.imagine_input import _count_uploaded_images, set_prompt_with_refs
            from .prompt_parser import parse_prompt

            doc = await self._tab.send(_cdp_refs.dom.get_document(-1, True))
            node_id = await self._tab.send(
                _cdp_refs.dom.query_selector(doc.node_id, 'input[type="file"][name="files"]')
            )
            if not node_id:
                raise GrokAPIError(
                    "edit_current: file input not found in the edit panel — "
                    "Grok UI may have changed."
                )
            from ai_dev_browser.core._element import filter_recurse

            node = filter_recurse(doc, lambda n: n.node_id == node_id)
            await self._tab.send(
                _cdp_refs.dom.set_file_input_files(
                    [str(p.absolute()) for p in reference_images],
                    backend_node_id=node.backend_node_id,
                )
            )
            # Wait for the Remove buttons to appear, proving uploads landed.
            deadline = asyncio.get_event_loop().time() + 15
            while asyncio.get_event_loop().time() < deadline:
                cnt = await _count_uploaded_images(self._tab)
                if cnt >= len(reference_images):
                    break
                await asyncio.sleep(0.5)
            else:
                raise GrokAPIError(
                    f"edit_current: only {cnt}/{len(reference_images)} reference "
                    "images appeared after upload (timed out at 15s)."
                )

            # Validate @N markers against combined image list (source + refs).
            # parse_prompt raises if @N out of range — surface that clearly.
            full_image_list = ["__source__", *[str(p) for p in reference_images]]
            try:
                segments = parse_prompt(edit_prompt, full_image_list)
            except ValueError as e:
                raise GrokAPIError(
                    f"edit_current: {e} (source counts as @1, "
                    f"reference_images map to @2..@{len(full_image_list)})"
                ) from e
        else:
            segments = []

        # 5. Fill prompt. If we have refs AND the prompt uses @N markers,
        # walk segments via set_prompt_with_refs (types text + types @ +
        # clicks "Image N" per ref). Otherwise plain execCommand insert.
        prompt_filled_via_refs = False
        if reference_images and segments and any(s["type"] == "ref" for s in segments):
            from .actions.imagine_input import set_prompt_with_refs

            await set_prompt_with_refs(self._tab, segments, delay=self._ui_delay)
            prompt_filled_via_refs = True
            await asyncio.sleep(1 * d)

        if not prompt_filled_via_refs:
            # Robust fill (see _fill_prompt_robust): focus-emul-before-fill so it
            # works on a BACKGROUNDED tab (extension transport), + verify/retry.
            await self._fill_prompt_robust(edit_prompt)
            await asyncio.sleep(1 * d)

        # Drop anything captured during page hydration (the source
        # conversation's prior images replay through the same stream shape
        # on load). Only responses observed after this point are the edit
        # output. Without this, /conversations/{id}/responses hydration
        # would seed captured_data["images"] with stale history.
        captured_data["images"].clear()
        captured_data["request_ids"].clear()

        # 6. Click 编辑 / Edit submit. We deliberately do NOT fall back
        # to 生成视频 if 编辑 is missing — that would silently generate
        # a video using the edit prompt (wrong API semantics and an
        # unintended account mutation). The mode_state check above
        # already raises in that case; this is the belt-and-suspenders
        # in case the panel state changed between check and click.
        submit_clicked = await self._tab.evaluate(
            r"""
            (() => {
                const labels = ['编辑', 'Edit'];
                const b = Array.from(document.querySelectorAll('button'))
                    .find(x => labels.includes((x.getAttribute('aria-label')||'')));
                if (!b) return false;
                const r = b.getBoundingClientRect();
                const x = r.x + r.width/2, y = r.y + r.height/2;
                const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,
                           pointerType:'mouse', button:0, pointerId:1, isPrimary:true};
                b.dispatchEvent(new PointerEvent('pointerdown', o));
                b.dispatchEvent(new MouseEvent('mousedown', o));
                b.dispatchEvent(new PointerEvent('pointerup', o));
                b.dispatchEvent(new MouseEvent('mouseup', o));
                b.dispatchEvent(new MouseEvent('click', o));
                return true;
            })()
            """
        )
        if not submit_clicked:
            raise GrokAPIError(
                "edit_current: 编辑/Edit submit button disappeared between "
                "the panel-mode verification and the click — likely a race "
                "with Grok's UI rehydration. Retry; if persistent, report "
                "the post id."
            )

        # Wait for the edit stream to settle. Exit early if the server
        # returned a typed error — silently waiting the full timeout on a
        # known error is the exact silent-hang bug callers were hitting.
        # Otherwise return once every streamed image is complete and the
        # stream has gone quiet (see _EDIT_STREAM_SETTLE_S); the old
        # ``>= 2`` gate never fired once Grok dropped to 1 image per edit.
        loop = asyncio.get_event_loop()
        start_time = loop.time()
        last_change = start_time
        last_sig: tuple[int, int] | None = None
        while loop.time() - start_time < timeout:
            if captured_data.get("server_error"):
                break
            imgs = captured_data["images"]
            completed = [img for img in imgs.values() if img.get("progress") == 100]
            sig = (len(imgs), len(completed))
            if sig != last_sig:
                last_sig = sig
                last_change = loop.time()
            if (
                completed
                and len(completed) == len(imgs)
                and loop.time() - last_change >= _EDIT_STREAM_SETTLE_S
            ):
                break
            await asyncio.sleep(0.5)

        server_error = captured_data.get("server_error")
        images = list(captured_data["images"].values())
        if server_error and not images:
            # 2026-06 observed: ``Failed to download image from GCS`` —
            # Grok's UI sends the source-image URL as
            # ``images-public.x.ai/xai-images-public/...`` but the
            # actual image is hosted at
            # ``imagine-public.x.ai/imagine-public/...``. The two
            # subdomains diverged in the redesign and Grok's own
            # submit handler now constructs a URL that doesn't resolve.
            # No connector-side fix possible — the UI fires the request,
            # we just observe it. REST primary path (statsig-cached)
            # constructs the URL correctly from get_post_details and
            # works around this. Type the error so the caller can
            # branch on it rather than guessing why images=[] came back.
            raise GrokAPIError(
                f"edit_current: Grok server rejected the edit request: "
                f"{server_error!r}. As of 2026-06 the post-page inline "
                f"edit composer sometimes constructs an incorrect "
                f"source-image URL (wrong CDN subdomain) — a Grok-side "
                f"bug we can observe but not fix from the client. "
                f"Workaround: ensure a previous /conversations/new "
                f"request has warmed the statsig snitch so edit_image "
                f"takes the REST primary path (which constructs the "
                f"correct URL via get_post_details), e.g. run a single "
                f"create_image call before the first edit_image of the "
                f"session."
            )

        return ImageEditResult(
            post_id=source_post_id or "",
            edit_prompt=edit_prompt,
            images=images,
            conversation_id=captured_data.get("conversation_id"),
        )

    async def _edit_image_via_ui(
        self, post_id: str, edit_prompt: str, timeout: int
    ) -> ImageEditResult:
        """UI fallback for edit_image when no x-statsig-id is cached.

        Thin composition of :meth:`select_post` and :meth:`edit_current`.
        Works on any chain depth since select_post defensively lands
        the tab on post_id even when Grok's SPA redirects to a
        descendant. See :meth:`edit_image` for the public entry point.
        """
        await self.select_post({"post_id": post_id})
        # Defense in depth: select_post is supposed to land us on post_id,
        # but on some chain-root posts Grok's SPA re-redirects after the
        # sidebar-thumbnail click (or the thumbnail click lands on a
        # cosmetic match without updating the route). Running edit_current
        # in that state silently drives the WRONG post — and worse, the
        # video-fallback at submit-time would mutate the user's account.
        # Fail loud here so callers get a typed error within seconds.
        landed_url = await self._tab.evaluate("location.href")
        if post_id not in str(landed_url):
            raise GrokAPIError(
                f"edit_image: could not stay on source post {post_id} after "
                f"select_post — Grok redirected to {landed_url!r}. This "
                f"typically means the post is a chain-root image with video "
                f"descendants; Grok's lineage validator rejects these as "
                f"edit sources. Suggested workarounds (in order of "
                f"reliability): (a) use a different image post as the "
                f"source — chain-root posts can't be edited even after "
                f"this code-path defense lands; (b) pass this post as a "
                f"reference image (images=[<other-source>, "
                f"'post:{post_id}']) — works for benign content but Grok "
                f"may moderate the reference image's content server-side "
                f"and return no images."
            )
        return await self.edit_current(edit_prompt, timeout=timeout, source_post_id=post_id)

    async def _upload_image(self, image_path: str | Path, timeout: int = 15) -> int:
        """Upload a local image to Grok Imagine (internal).

        The image appears as a tag above the input bar. Multiple calls
        upload multiple images (supports "Image 1", "Image 2", etc.).

        Args:
            image_path: Path to the local image file (PNG, JPG, etc.)
            timeout: Max seconds to wait for upload confirmation (default 15)

        Returns:
            Number of images currently attached (e.g., 1 after first upload).
        """
        from .actions.imagine_input import navigate_to_imagine
        from .actions.imagine_input import upload_image as _upload

        await navigate_to_imagine(self._tab, delay=self._ui_delay)
        return await _upload(self._tab, image_path, timeout=timeout, delay=self._ui_delay)

    async def upload_images(self, params: dict) -> list[str]:
        """Upload local image files and return reusable reference strings.

        Each returned string is of the form ``"file:<fileMetadataId>"`` and
        can be passed back to :meth:`create_video` as an ``images`` entry.
        This avoids re-uploading when retrying generation (e.g. after the
        server moderates the first attempt's output video even though the
        images themselves passed moderation).

        Args:
            params: Dict with keys from UPLOAD_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            List of ``"file:<uuid>"`` strings, one per input path, in order.

        Example:
            >>> refs = await client.upload_images({"images": ["a.jpg", "b.jpg"]})
            >>> refs
            ['file:477c03f8-...', 'file:09b7e799-...']
            >>> # Retry up to 3 times without re-uploading. Use
            >>> # verify_final=True to also catch post-render moderation
            >>> # (see client.check_video_moderated for details).
            >>> for _ in range(3):
            ...     res = await client.create_video({
            ...         "images": refs, "prompt": "@1 @2", "verify_final": True,
            ...     })
            ...     if not res.moderated:
            ...         break
        """
        from .actions.direct_rest import capture_upload_file_id
        from .actions.imagine_input import (
            navigate_to_imagine,
            remove_all_images,
        )
        from .actions.imagine_input import upload_image as _upload
        from .schema import UPLOAD_KEYS, validate_params

        p = validate_params(params, UPLOAD_KEYS)
        image_paths = p.get("images", [])
        if not image_paths:
            raise ValueError("upload_images requires 'images' list with at least one path")

        await navigate_to_imagine(self._tab, delay=self._ui_delay)
        await remove_all_images(self._tab, delay=self._ui_delay)

        refs: list[str] = []
        for path in image_paths:
            data = await capture_upload_file_id(
                self._tab,
                lambda p=path: _upload(self._tab, p, timeout=15, delay=self._ui_delay),
            )
            file_id = data.get("fileMetadataId")
            if not file_id:
                raise GrokAPIError(f"Upload of {path} did not return a fileMetadataId")
            refs.append(f"file:{file_id}")

        return refs

    async def _create_video_from_file_ids(
        self,
        file_ids: list[str],
        prompt: str = "",
        duration: int = 10,
        resolution: str = "720p",
        aspect_ratio: str | None = None,
        preset: str = "normal",
        timeout: int = 300,
    ) -> VideoGenerationResult:
        """Submit video generation directly via REST, reusing uploaded file IDs.

        Bypasses the UI flow entirely:
        - No upload (caller already uploaded via :meth:`upload_images`)
        - No mode/options/prompt UI interaction
        - No click_submit

        Relies on a recently-captured x-statsig-id (populated passively by
        StatsigSnitch from ordinary page telemetry). Without a fresh token
        the server rejects the POST as anti-bot.
        """
        from .actions.direct_rest import (
            build_video_submit_payload,
            create_media_post,
            direct_submit_video,
        )

        # We need the fileUri alongside the fileMetadataId for the `message`
        # field. Reconstruct from the known per-user scheme.
        if not self.cookies or not self.cookies.x_userid:
            raise GrokAPIError("Cannot reconstruct asset URIs without x-userid cookie")
        user_id = self.cookies.x_userid
        file_uris = [f"users/{user_id}/{fid}/content" for fid in file_ids]

        # Snitch caches sids per-endpoint. A prior UI-triggered create_video
        # populates both /rest/media/post/create and
        # /rest/app-chat/conversations/new.
        snitch = self._statsig_snitch
        if snitch is None:
            raise GrokAPIError("Direct REST submit requires a StatsigSnitch on the client")
        create_sid = await snitch.get("/rest/media/post/create", timeout=2.0)
        conv_sid = await snitch.get("/rest/app-chat/conversations/new", timeout=2.0)
        if not (create_sid and conv_sid):
            raise GrokAPIError(
                "Direct REST submit requires cached x-statsig-id tokens from a "
                "prior UI-triggered create_video(). Run at least one "
                "create_video() with local file paths before using 'file:' "
                "references on the same client."
            )

        # Step 1: ask Grok to register a new post (parentPostId). Using a
        # client-made UUID here returns 404 "Source post not found".
        parent_post_id = await create_media_post(
            self._tab,
            statsig_id=create_sid,
            prompt=prompt,
            media_type="MEDIA_POST_TYPE_VIDEO",
        )

        # Step 2: submit the video generation request.
        payload = build_video_submit_payload(
            file_ids=file_ids,
            file_uris=file_uris,
            parent_post_id=parent_post_id,
            prompt=prompt,
            duration=duration,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
        )
        # `preset` is unused in the direct path — the "--mode=normal/custom"
        # tag is driven by prompt presence inside build_video_submit_payload,
        # matching what the UI actually sends.
        _ = preset

        try:
            response_text = await direct_submit_video(
                self._tab,
                payload=payload,
                statsig_id=conv_sid,
                timeout=float(timeout),
            )
        except RuntimeError as e:
            # x-statsig-id appears to be effectively single-use per endpoint;
            # after one successful direct submit, the cached sid is stale and
            # Grok returns HTTP 403 anti-bot. Give the caller a clear signal
            # rather than letting the cryptic error bubble up.
            if "403" in str(e):
                # Invalidate the cache so a subsequent UI-path create_video
                # can repopulate from fresh telemetry.
                snitch._by_endpoint.pop("/rest/app-chat/conversations/new", None)
                snitch._by_endpoint.pop("/rest/media/post/create", None)
                raise GrokAPIError(
                    "Direct REST submit rejected by anti-bot (cached "
                    "x-statsig-id consumed). Re-prime by calling "
                    "create_video() once with local file paths, then retry."
                ) from e
            raise

        gen_result = parse_video_ndjson_response(
            response_text, parent_post_id=parent_post_id, statsig_id=conv_sid
        )
        # Rate-limit / quota reclassification — see _reclassify_or_return.
        # Previously only extend_current ran this; v0.19.20 wires it into
        # every video-gen path so a fanout that hits per-session limit
        # no longer returns a flood of moderated=true.
        return await self._reclassify_or_return(gen_result)

    async def _create_video_from_upload(
        self,
        image_paths: list[str | Path],
        prompt: str = "",
        timeout: int = 300,
        duration: int = 10,
        resolution: str = "720p",
        aspect_ratio: str | None = None,
    ) -> VideoGenerationResult:
        """Generate video from local image(s) using the Imagine homepage flow.

        Supports multiple images with @N references in the prompt.

        Flow:
        1. Navigate to grok.com/imagine
        2. Upload all images via file input
        3. Switch to video mode
        4. Set video options (resolution, duration, aspect ratio)
        5. Set prompt (with @N references if present)
        6. Click submit and capture NDJSON response

        Args:
            image_paths: List of local image file paths
            prompt: Optional prompt text. Use @1, @2... to reference uploaded images.
            timeout: Max seconds to wait for video generation (default 300)
            duration: Video duration in seconds (6 or 10, default 10)
            resolution: Video resolution ("480p" or "720p", default "720p")
            aspect_ratio: Video aspect ratio (e.g., "2:3", "16:9")

        Returns:
            VideoGenerationResult with video_id and metadata.
        """
        import asyncio

        from ai_dev_browser import cdp

        from .actions.imagine_input import (
            check_moderated_images,
            click_submit,
            navigate_to_imagine,
            remove_all_images,
            set_mode,
            set_prompt,
            set_prompt_with_refs,
            set_video_options,
        )
        from .actions.imagine_input import (
            upload_image as _upload,
        )
        from .actions.network_monitor import CDPMonitor
        from .prompt_parser import parse_prompt

        # Step 0: Fast health-check the tab. If the browser died between
        # calls (e.g. after a previous upload-moderation raise the user
        # observed Chrome on port N disappear), we want to surface that
        # here as a clear error rather than hanging later on a CDP call
        # whose target is gone.
        try:
            await asyncio.wait_for(
                self._tab.evaluate("1", await_promise=False, return_by_value=True),
                timeout=5.0,
            )
        except Exception as e:
            raise GrokAPIError(
                f"Browser tab appears unresponsive or closed "
                f"(health check failed: {type(e).__name__}: {e}). "
                f"This usually means Chrome crashed or the debug port is "
                f"no longer reachable. Exit and re-enter the get_client() "
                f"context to recover."
            ) from e

        # Step 1: Navigate to imagine homepage (clean state)
        await navigate_to_imagine(self._tab, delay=self._ui_delay)
        await remove_all_images(self._tab, delay=self._ui_delay)

        # Step 2: Upload all images, sniffing fileMetadataIds from the
        # /rest/app-chat/upload-file responses so the caller can later retry
        # without re-uploading (see VideoGenerationResult.image_file_ids).
        # ai-dev-browser has no remove_handler, so we install exactly one
        # handler and gate its body with an 'active' flag — when this
        # call exits (success or raise), the handler becomes a no-op.
        captured_file_ids: list[str] = []
        seen_upload_req_id: dict[str, int | None] = {"id": None}
        sniff_state: dict[str, bool] = {"active": True}

        async def _sniff_upload(event):
            if not sniff_state["active"]:
                return
            if "/rest/app-chat/upload-file" in event.response.url:
                seen_upload_req_id["id"] = event.request_id

        await self._tab.send(cdp.network.enable())
        self._tab.add_handler(cdp.network.ResponseReceived, _sniff_upload)

        try:
            for path in image_paths:
                seen_upload_req_id["id"] = None
                await _upload(self._tab, path, delay=self._ui_delay)
                req_id = seen_upload_req_id["id"]
                if req_id:
                    try:
                        body = await self._tab.send(
                            cdp.network.get_response_body(request_id=req_id)
                        )
                        body_text = body[0] if isinstance(body, tuple) else body
                        import json as _json

                        fid = _json.loads(body_text).get("fileMetadataId")
                        if fid:
                            captured_file_ids.append(fid)
                    except Exception:
                        pass  # best-effort; upload already succeeded

            # Step 2.5: Wait briefly then check for moderated images
            await asyncio.sleep(2)
            moderated = await check_moderated_images(self._tab)
            if moderated:
                total = len(image_paths)
                mod_indices = [i + 1 for i in moderated]  # 1-based for user
                mod_files = [str(image_paths[i]) for i in moderated if i < len(image_paths)]
                raise GrokAPIError(
                    f"{len(moderated)} of {total} images were moderated by Grok "
                    f"(images {mod_indices}): {mod_files}. "
                    "All images must pass moderation to proceed."
                )
        except BaseException:
            # Stop the sniff handler early on ANY exit path, not just the
            # happy one. We can't remove the handler from the tab, so mark
            # it inactive — subsequent fires become cheap no-ops instead
            # of accumulating over repeated create_video() calls.
            sniff_state["active"] = False
            raise

        # Step 3: Switch to video mode
        await set_mode(self._tab, "视频", delay=self._ui_delay)

        # Step 4: Set video options
        await set_video_options(
            self._tab,
            resolution=resolution,
            duration=duration,
            aspect_ratio=aspect_ratio,
            delay=self._ui_delay,
        )

        # Step 5: Set prompt — use @ref parser if images were uploaded
        if prompt:
            segments = parse_prompt(prompt, [str(p) for p in image_paths])
            has_refs = any(s["type"] == "ref" for s in segments)
            if has_refs:
                await set_prompt_with_refs(self._tab, segments, delay=self._ui_delay)
            else:
                await set_prompt(self._tab, prompt, delay=self._ui_delay)

        await asyncio.sleep(random.uniform(0.3, 0.8))

        # Step 6: Set up network monitor, click submit, capture response.
        #
        # Grok's frontend streams the /app-chat/conversations/new response as
        # NDJSON and, as soon as it sees the generated video_id in the stream,
        # router.push's to /imagine/post/{video_id}. That SPA navigation can
        # abort the in-flight XHR BEFORE the browser fires LoadingFinished
        # — the tab ends up on the post page, the video exists, but our
        # CDPMonitor (which only watches LoadingFinished) hangs forever.
        #
        # To keep the flow reliable we race two signals: (a) CDPMonitor gets
        # the body the normal way, OR (b) the tab URL lands on
        # /imagine/post/{uuid}. Whichever comes first wins.
        import re as _re

        _post_re = _re.compile(r"/imagine/post/([0-9a-f-]{36})")

        async def _wait_body_or_nav(timeout_s: float) -> tuple[str, str] | None:
            """Return (mode, payload):
            ('body', ndjson_text) — got the full NDJSON body, normal path
            ('url', video_id)     — navigated to the post page AND the NDJSON
                                    body never arrived within the grace
                                    window; caller falls back to REST recovery
            ('failed', reason)    — CDP reported transport-level failure

            The NDJSON body is STRONGLY preferred. On the 2026-07 Imagine UI
            the frontend router.push'es to /imagine/post/{id} a beat before
            the XHR stream closes, but the body DOES still arrive at
            LoadingFinished (confirmed via live CDP capture). So on detecting
            the post-page nav we do NOT abandon capture — we note it and keep
            polling for the body up to NAV_GRACE_S, only returning 'url' if
            the body genuinely never lands. url-recovery looks up a
            freshly-minted id via /rest/media/post/get and is 404-prone
            (upload2vid mints several variant ids that aren't immediately
            queryable), so it is a last resort, never a race winner.
            """
            NAV_GRACE_S = 20.0
            start = asyncio.get_event_loop().time()
            nav_video_id: str | None = None
            nav_seen_at: float | None = None
            while True:
                if monitor.body is not None:
                    return ("body", monitor.body)
                if monitor.failed_reason is not None:
                    return ("failed", monitor.failed_reason)
                if nav_video_id is None:
                    try:
                        cur = await asyncio.wait_for(
                            self._tab.evaluate(
                                "window.location.href",
                                await_promise=False,
                                return_by_value=True,
                            ),
                            timeout=2.0,
                        )
                    except Exception:
                        cur = ""
                    if isinstance(cur, str):
                        m = _post_re.search(cur)
                        if m:
                            nav_video_id = m.group(1)
                            nav_seen_at = asyncio.get_event_loop().time()
                            logger.info(
                                "video submit: tab navigated to post page (%s) "
                                "before stream closed; preferring NDJSON body "
                                "(grace %.0fs) over 404-prone url-recovery.",
                                nav_video_id,
                                NAV_GRACE_S,
                            )
                if (
                    nav_video_id is not None
                    and nav_seen_at is not None
                    and asyncio.get_event_loop().time() - nav_seen_at > NAV_GRACE_S
                ):
                    return ("url", nav_video_id)
                if asyncio.get_event_loop().time() - start > timeout_s:
                    return None
                await asyncio.sleep(1.0)

        async def _snapshot_tab_diagnostics() -> str:
            """Gather a short human-readable blob describing the tab state
            when a submit hangs — saves a round-trip to the user for the
            next bug report."""
            probes: list[str] = []
            try:
                url = await asyncio.wait_for(
                    self._tab.evaluate(
                        "window.location.href",
                        await_promise=False,
                        return_by_value=True,
                    ),
                    timeout=2.0,
                )
                probes.append(f"url={url!r}")
            except Exception as e:
                probes.append(f"url=<evaluate failed: {e}>")
            try:
                # Visible toast/banner text, if any. Grok tends to surface
                # rate-limit / anti-abuse messages via role=status or
                # role=alert nodes, plus body text scrap.
                err_text = await asyncio.wait_for(
                    self._tab.evaluate(
                        """
                        (function() {
                            var parts = [];
                            document.querySelectorAll(
                              '[role=status], [role=alert], [aria-live]'
                            ).forEach(n => {
                                var t = (n.textContent || '').trim();
                                if (t) parts.push(t.substring(0, 200));
                            });
                            return parts.join(' | ');
                        })()
                        """,
                        await_promise=False,
                        return_by_value=True,
                    ),
                    timeout=2.0,
                )
                probes.append(f"toasts={err_text!r}")
            except Exception as e:
                probes.append(f"toasts=<evaluate failed: {e}>")
            probes.append(f"monitor.request_id={monitor.request_id!r}")
            probes.append(f"monitor.body_received={monitor.body is not None}")
            probes.append(f"monitor.failed_reason={monitor.failed_reason!r}")
            probes.append(f"monitor.statsig_id_captured={monitor.statsig_id is not None}")
            return " ; ".join(probes)

        async with CDPMonitor(self._tab, "/app-chat/conversations/new") as monitor:
            await click_submit(self._tab, delay=self._ui_delay)

            if not await monitor.wait_for_request(timeout=8):
                raise GrokAPIError("Submit did not trigger video generation request")

            outcome = await _wait_body_or_nav(timeout_s=float(timeout))
            if outcome is None:
                # Timed out. Snapshot the tab so the next bug report has
                # enough context to distinguish Grok-side rate limiting
                # from a transport-level drop we didn't observe in time.
                diag = await _snapshot_tab_diagnostics()
                raise GrokAPIError(
                    f"Timed out ({timeout}s) waiting for video generation "
                    f"response. Neither NDJSON body nor post-page "
                    f"navigation observed. Diagnostics: {diag}"
                )

        mode, payload = outcome
        if mode == "body":
            # Happy path — parse the full NDJSON stream.
            result = parse_video_ndjson_response(
                payload, parent_post_id="", statsig_id=monitor.statsig_id
            )
        elif mode == "failed":
            # CDP told us the request's transport dropped (TCP reset,
            # net::ERR_ABORTED, etc.). We have no body and no video_id.
            # Attach any tab-state context the user might want to see.
            diag = await _snapshot_tab_diagnostics()
            raise GrokAPIError(
                f"Video generation request failed at transport level "
                f"(CDP LoadingFailed: {payload}). This usually means "
                f"Grok dropped the connection — possible causes include "
                f"anti-abuse rate limiting after prior moderation events, "
                f"auth expiry, or a network blip. Diagnostics: {diag}"
            )
        else:  # mode == "url"
            # Fallback — XHR was aborted by SPA nav but Grok still completed
            # the generation. Reconstruct a VideoGenerationResult from the
            # post's REST record. Cap the REST read at 15s so a stuck
            # /rest/media/post/get doesn't silently stall the whole call.
            video_id = payload
            logger.warning(
                f"CDP NDJSON body never arrived for video {video_id}; "
                f"recovering via /rest/media/post/get (happens when Grok's "
                f"frontend router.push's before the XHR stream closes)."
            )
            try:
                details = await asyncio.wait_for(
                    self.get_post_details(video_id),
                    timeout=15.0,
                )
                raw = details.raw_data.get("post", details.raw_data) if details.raw_data else {}
                # Minimal fields — parse_video_ndjson_response's output shape
                result = VideoGenerationResult(
                    video_id=video_id,
                    source_post_id=raw.get("originalPostId") or video_id,
                    parent_post_id=raw.get("originalPostId") or video_id,
                    moderated=False,  # verify_final (if set) will re-check
                    progress=100,
                    mode=raw.get("mode") or "normal",
                    model_name=raw.get("modelName"),
                    image_reference=None,
                    conversation_id=None,
                    statsig_id=monitor.statsig_id,
                )
            except asyncio.TimeoutError as e:
                raise GrokAPIError(
                    f"NDJSON body missing; REST recovery via get_post_details "
                    f"timed out after 15s. Video {video_id} exists in Grok but "
                    f"/rest/media/post/get is not returning — likely Grok-side "
                    f"rate limiting, or the post has not been indexed yet."
                ) from e
            except Exception as e:
                raise GrokAPIError(
                    f"NDJSON body missing and REST recovery failed: {e}. "
                    f"The video was created (id={video_id}) but its details "
                    f"could not be fetched.",
                    retryable=True,
                ) from e

        # Attach uploaded file IDs so the caller can retry via 'file:' refs
        # (bypasses both re-upload and the UI flow on subsequent calls).
        result.image_file_ids = captured_file_ids
        # Stop the upload sniffer now that this call has finished. Each
        # create_video() installs its own closure-scoped sniffer; without
        # this, repeated calls accumulate dead handlers.
        sniff_state["active"] = False
        # Rate-limit / quota reclassification — see _reclassify_or_return.
        # Covers both NDJSON-body path and REST-recovery path.
        return await self._reclassify_or_return(result)

    async def _scan_favorited_indices(self) -> list[int]:
        """Scan gallery DOM to find which items have been favorited.

        Gallery items have a save button with aria-label:
        - Non-favorited: "保存" (Save)
        - Favorited: "取消保存" (Unsave)

        Returns:
            List of indices (0-based) of favorited gallery items.
        """
        result = await self._tab.evaluate("""
            (function() {
                const items = document.querySelectorAll('[role="listitem"]');
                const favorited = [];

                items.forEach((item, idx) => {
                    // Look for save button - gallery uses "保存" (Save) / "取消保存" (Unsave)
                    const saveBtn = item.querySelector('button[aria-label*="保存"]') ||
                                   item.querySelector('button[aria-label*="Save"]');
                    if (saveBtn) {
                        const label = saveBtn.getAttribute('aria-label') || '';
                        // "取消保存" or "Unsave" means it's currently favorited
                        // "保存" or "Save" means it's not favorited
                        if (label.includes('取消') || label.toLowerCase().includes('unsave')) {
                            favorited.push(idx);
                        }
                    }
                });

                return favorited;
            })()
        """)
        return list(result) if result else []

    # Warming hint shared by the multi-image compose path (Failure -> hint).
    _COMPOSE_WARM_HINT = (
        "multi-image in-Grok composition needs a warm session token. Grok's "
        "/rest/app-chat/conversations/new requires a frontend-signed x-statsig-id "
        "that create_image (WebSocket) and edit_image (/responses) do NOT mint — "
        "only create_video / img2vid / video-extend do. Run ANY create_video(...) "
        "once in THIS session first (it mints + caches the token, reusable for a "
        "while), then retry this call. A single 'post:<id>' reference composes "
        "without warming (it goes through edit_image)."
    )

    async def _create_image_via_imagetoimage(
        self, image_ids: list[str], prompt: str, timeout: int = 300
    ) -> list[dict]:
        """Compose N Grok-native images into a new image, in-Grok, by id.

        POSTs the 2026-08 composer payload
        ``mediaGenInput.imageToImage{inputAssets:[image_ids]}`` to
        conversations/new (verified: composes N Grok assets, NO ``/upload-file``
        request — references by id, so it works for EPHEMERAL generations that
        aren't in the gallery). Reuses the same x-statsig-id + NDJSON capture
        machinery as edit_image. Raises GrokAPIError with a warming hint if no
        signed conversations/new token is cached (see class ``_COMPOSE_WARM_HINT``).
        """
        import asyncio
        import contextlib
        import json as _json

        from ai_dev_browser import cdp

        statsig_id = None
        if self._statsig_snitch is not None:
            statsig_id = await self._statsig_snitch.get(
                "/rest/app-chat/conversations/new", timeout=0.1
            )
        if not statsig_id:
            raise GrokAPIError("create_image: " + self._COMPOSE_WARM_HINT)

        d = self._ui_delay
        cur = await self._tab.evaluate("window.location.href", await_promise=False)
        if not cur or "grok.com" not in str(cur):
            await self._tab.get(f"{self.BASE_URL}/imagine")
            await asyncio.sleep(3 * d)

        await self._tab.send(cdp.network.enable())
        captured: dict = {"images": {}, "conversation_id": None, "gen_rid": None}

        async def on_resp(ev: cdp.network.ResponseReceived):
            if "/app-chat/conversations/new" in ev.response.url:
                captured["gen_rid"] = ev.request_id

        async def on_finished(ev: cdp.network.LoadingFinished):
            if captured.get("gen_rid") == ev.request_id:
                try:
                    b = await self._tab.send(
                        cdp.network.get_response_body(request_id=ev.request_id)
                    )
                    body = b[0] if isinstance(b, tuple) else str(b)
                    for line in body.strip().split("\n"):
                        if not line:
                            continue
                        try:
                            data = _json.loads(line)
                            result = data.get("result", {})
                            if isinstance(result, dict) and "conversation" in result:
                                captured["conversation_id"] = result["conversation"].get(
                                    "conversationId"
                                )
                            _ingest_edit_image_line(data, captured["images"])
                        except _json.JSONDecodeError:
                            continue
                except Exception:
                    pass

        self._tab.add_handler(cdp.network.ResponseReceived, on_resp)
        self._tab.add_handler(cdp.network.LoadingFinished, on_finished)
        try:
            request_body = {
                "temporary": True,
                "modelName": "imagine-image-edit",
                "message": prompt,
                "enableImageStreaming": True,
                "enableSideBySide": True,
                "sendFinalMetadata": True,
                "responseMetadata": {
                    "modelConfigOverride": {"modelMap": {"imageEditModel": "imagine"}}
                },
                "mediaGenInput": {
                    "imageToImage": {"prompt": prompt, "inputAssets": list(image_ids)}
                },
                "kind": "CONVERSATION_KIND_IMAGINE",
            }
            fetch_js = r"""
                (async (body, sid) => {
                    try {
                        const headers = {'Content-Type': 'application/json'};
                        if (sid) headers['x-statsig-id'] = sid;
                        const r = await fetch('/rest/app-chat/conversations/new', {
                            method: 'POST', headers: headers, body: body, credentials: 'include',
                        });
                        const text = await r.text();
                        return JSON.stringify({status: r.status, ok: r.ok, body: text.slice(0, 300)});
                    } catch (e) {
                        return JSON.stringify({ok: false, error: String(e)});
                    }
                })(__BODY__, __SID__)
                """.replace("__BODY__", _json.dumps(_json.dumps(request_body))).replace(
                "__SID__", _json.dumps(statsig_id)
            )
            raw = await self._tab.evaluate(fetch_js, await_promise=True)
            res = _json.loads(raw) if isinstance(raw, str) else {}
            if not res.get("ok"):
                body_preview = str(res.get("body") or res.get("error") or "")
                # Stale/invalid signed token → invalidate cache so the next
                # warm re-populates it, and steer the caller to re-warm.
                if self._statsig_snitch is not None:
                    self._statsig_snitch._by_endpoint.pop("/rest/app-chat/conversations/new", None)
                low = body_preview.lower()
                if res.get("status") in (401, 403) or "out of date" in low or "statsig" in low:
                    raise GrokAPIError(
                        "create_image: cached compose token was rejected — "
                        + self._COMPOSE_WARM_HINT
                        + f" (server: {body_preview[:120]!r})"
                    )
                raise GrokAPIError(
                    "create_image: in-Grok compose POST failed "
                    f"(status={res.get('status')}): {body_preview[:200]!r}"
                )

            loop = asyncio.get_event_loop()
            start = loop.time()
            last_change = start
            last_sig: tuple[int, int] | None = None
            while loop.time() - start < timeout:
                imgs = captured["images"]
                completed = [i for i in imgs.values() if i.get("progress") == 100]
                sig = (len(imgs), len(completed))
                if sig != last_sig:
                    last_sig = sig
                    last_change = loop.time()
                if (
                    completed
                    and len(completed) == len(imgs)
                    and loop.time() - last_change >= _EDIT_STREAM_SETTLE_S
                ):
                    break
                await asyncio.sleep(0.5)
            images = list(captured["images"].values())
            if not images:
                raise GrokAPIError(
                    "create_image: in-Grok compose accepted the request but no "
                    "images streamed back (prompt/reference may have been "
                    "moderated, or the stream stalled)."
                )
            return images
        finally:
            with contextlib.suppress(Exception):
                self._tab.remove_handler(cdp.network.ResponseReceived, on_resp)
                self._tab.remove_handler(cdp.network.LoadingFinished, on_finished)

    async def img2img(self, params: dict) -> ImageGenerationResult:
        """Use when: making a NEW image FROM one existing image (img2img).

        The single-source, role-explicit replacement for the old
        ``create_image({"images": ["post:<id>"], ...})`` overload. Give it one
        ``source`` and a ``prompt``; it returns a fresh image derived from that
        source. A Grok-native source ('post:<id>' or a bare image_id) rides the
        in-Grok imageToImage path — referenced by id server-side, NO
        download/re-upload (low moderation). A local file path is uploaded.

        Args:
            params: Dict with keys from IMG2IMG_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            ImageGenerationResult with the derived image URLs.

        Failure:
            * ``source`` missing → GrokConfigError. For TWO+ sources use
              :meth:`compose`; for text-only use :meth:`create_image`.
            * A Grok source that is a chain-root image (has video children)
              may be rejected by Grok's edit lineage validator — pass it to
              :meth:`compose` instead (compose has no parent-post constraint).

        Examples:
            await client.img2img({
                "source": "post:<hero_image_id>",
                "prompt": "the same character sitting on a park bench",
            })
        """
        from .schema import IMG2IMG_KEYS, validate_params

        p = validate_params(params, IMG2IMG_KEYS)
        source = p.get("source")
        if not source:
            raise GrokConfigError(
                "img2img: 'source' is required (one 'post:<id>', a bare "
                "image_id, or a local file path). For several sources use "
                "compose({'sources': [...], ...}); for text-only use create_image."
            )
        inner = {"images": [source], "prompt": p.get("prompt", "")}
        for k in ("aspect_ratio", "quality", "timeout"):
            if k in p:
                inner[k] = p[k]
        return await self.create_image(inner, _internal=True)

    async def compose(self, params: dict) -> ImageGenerationResult:
        """Use when: combining TWO OR MORE Grok images into one new image.

        The multi-source, role-explicit replacement for the old
        ``create_image({"images": ["post:a", "post:b"], ...})`` overload. All
        ``sources`` must be Grok-native ('post:<id>' or bare image_ids) — they
        are composed in one in-Grok imageToImage gen, referenced by id (NO
        re-upload, low moderation).

        Args:
            params: Dict with keys from COMPOSE_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            ImageGenerationResult with the composed image URLs.

        Failure:
            * Fewer than 2 ``sources`` → GrokConfigError (use :meth:`img2img`
              for one source).
            * A non-Grok (local path) source → GrokConfigError; compose is
              in-Grok-only. Upload+compose is not a low-mod operation.
            * Compose token is cold → GrokAPIError telling you to run any
              ``create_video(...)`` once this session first, then retry.
              Grok's compose endpoint needs a frontend-signed x-statsig-id
              that only video gen mints this session.

        Examples:
            await client.compose({
                "sources": ["<hero_a>", "<hero_b>"],
                "prompt": "the two characters standing together in a park",
            })
        """
        from .prompt_parser import classify_image_source as _classify
        from .schema import COMPOSE_KEYS, validate_params

        p = validate_params(params, COMPOSE_KEYS)
        sources = list(p.get("sources") or [])
        if len(sources) < 2:
            raise GrokConfigError(
                "compose: 'sources' needs 2+ Grok images. For one source use "
                "img2img({'source': <id>, ...})."
            )
        for s in sources:
            _k, _v = _classify(s)
            if not (_k == "post" or (_k == "file" and _UUID_RE.match(_v))):
                raise GrokConfigError(
                    f"compose: {s!r} is not a Grok-native image — compose is "
                    "in-Grok-only ('post:<id>' or bare image_id). Local files "
                    "aren't supported here (upload+compose isn't low-mod)."
                )
        inner = {"images": sources, "prompt": p.get("prompt", "")}
        for k in ("aspect_ratio", "quality", "timeout"):
            if k in p:
                inner[k] = p[k]
        return await self.create_image(inner, _internal=True)

    async def animate(self, params: dict) -> VideoGenerationResult:
        """Use when: turning ONE image into a video (img2vid).

        The role-explicit replacement for ``create_video({"images": [...]})``
        (img2vid) and for :meth:`animate_post`. Give it one ``frame`` — a
        Grok-native 'post:<id>' (or bare image_id) or a local file path — and
        an optional motion ``prompt``.

        Returns a VideoGenerationResult — branch on its ``moderation_kind``, no
        follow-up call. Animating a batch? Drop frames whose
        ``is_root_user_uploaded`` is True first (from :meth:`list_posts` /
        :meth:`get_post_details`): they run on Grok's stricter uploaded-photo
        moderation. ``last_frame`` puts you on that same strict path by
        definition — the image is UPLOADED, so expect
        ``moderation_kind == "uploaded_source"`` on anything borderline. The
        output's aspect follows the source frame; there is no aspect control on
        this composer (see :meth:`create_video` for txt2vid aspect).

        Args:
            params: Dict with keys from ANIMATE_IMAGE_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            VideoGenerationResult with video_id and metadata.

        Failure:
            * ``frame`` missing → GrokConfigError. For text-only use
              :meth:`create_video`; for a saved Reference use
              :meth:`reference_video`; to continue a video use
              :meth:`extend_video`.
            * Inherits create_video's transport/moderation behavior — pass
              ``verify_final=True`` to confirm the post-render verdict.
            * :class:`GrokModerationError` — Grok answered in CHAT mode instead
              of generating (no video streamed; its reply led with the
              ``--mode=...`` tag). The video pipeline did not run. Causes:
              content moderation, OR a profile/account-scoped restriction (the
              '制作视频' / Make Video button can be absent in an automation
              browser profile — open the post URL in the UI to check). Not a
              parser bug; retrying the same source in the same profile is
              unlikely to help. See :meth:`can_animate` to check upfront.
            * Returned ``moderation_kind == "uploaded_source"`` → don't retry
              this frame; ``"standard"`` → a retry or reworded prompt can pass.
            * Requested ``duration`` / ``resolution`` not offered by Grok's
              composer menu → GrokAPIError (retryable=False) listing what is.
            * ``last_frame`` on a composer with no "Add last frame" slot, or the
              upload not landing → GrokAPIError (retryable=False).

        Examples:
            await client.animate({
                "frame": "post:<image_id>",
                "prompt": "slow cinematic zoom",
                "duration": "6s",
            })
        """
        from .schema import ANIMATE_IMAGE_KEYS, validate_params

        p = validate_params(params, ANIMATE_IMAGE_KEYS)
        frame = p.get("frame")
        if not frame:
            raise GrokConfigError(
                "animate: 'frame' is required (a 'post:<id>', bare image_id, or "
                "local file path — the image to animate). For text-only use "
                "create_video; for a saved Reference use reference_video."
            )
        inner: dict = {"images": [frame], "prompt": p.get("prompt", "")}
        for k in (
            "resolution",
            "duration",
            "aspect_ratio",
            "preset",
            "timeout",
            "wait_for_video",
            "verify_final",
            "audio",
            "last_frame",
        ):
            if k in p:
                inner[k] = p[k]
        return await self.create_video(inner, _internal=True)

    async def reference_video(self, params: dict) -> VideoGenerationResult:
        """Use when: generating a video conditioned on saved Reference(s).

        The role-explicit replacement for
        ``create_video({"images": ["ref:<id>"], ...})``. A saved Reference
        (from :meth:`create_reference`) keeps a character/subject consistent
        across videos. Grok consumes References ONLY in video gen — there is
        no reference->image path (for image-from-image use :meth:`img2img`).
        Returns a VideoGenerationResult — branch on its ``moderation_kind``.
        No ``last_frame`` here: that slot exists only on the post-page img2vid
        composer (passing one warns).

        Args:
            params: Dict with keys from REFERENCE_VIDEO_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            VideoGenerationResult with video_id and metadata.

        Failure:
            * ``references`` empty → GrokConfigError. Mint one first with
              ``create_reference({'images': ['post:<image_id>'], ...})``.

        Examples:
            ref = await client.create_reference({
                "images": ["post:<hero_image_id>"], "title": "Hero",
            })
            await client.reference_video({
                "references": [ref["reference_id"]],
                "prompt": "the hero waves hello in a sunny park",
                "duration": "6s",
            })
        """
        from .schema import REFERENCE_VIDEO_KEYS, validate_params

        p = validate_params(params, REFERENCE_VIDEO_KEYS)
        references = list(p.get("references") or [])
        if not references:
            raise GrokConfigError(
                "reference_video: 'references' is required (saved Reference "
                "id(s) from create_reference). References are video-only."
            )
        inner: dict = {
            "images": [f"ref:{r}" for r in references],
            "prompt": p.get("prompt", ""),
        }
        for k in ("resolution", "duration", "aspect_ratio", "timeout", "audio"):
            if k in p:
                inner[k] = p[k]
        return await self.create_video(inner, _internal=True)

    async def _fill_prompt_robust(self, text: str, *, attempts: int = 4) -> None:
        """Fill the ProseMirror prompt editor reliably — even on a BACKGROUNDED
        tab (extension transport / non-foreground automation window).

        ``document.execCommand('insertText')`` silently no-ops when the document
        reports no focus, so re-assert focus emulation IMMEDIATELY before the
        fill (verified: ``document.hasFocus()`` flips True over the extension
        bridge and the fill then lands — an earlier mode/aspect click can drop
        the emulation), then VERIFY the text stuck and retry. Raises
        :class:`GrokAPIError` if the editor is missing or the fill won't stick.
        """
        import asyncio
        import contextlib

        from .actions.extend_seed import enable_focus_emulation as _efe

        d = self._ui_delay
        escaped = text.replace("\\", "\\\\").replace("`", "\\`").replace("$", "\\$")
        fill_js = (
            "(() => { const ed = document.querySelector('.tiptap.ProseMirror')"
            " || document.querySelector('[contenteditable=\"true\"]');"
            " if (!ed) return 'no-editor'; ed.focus();"
            # Pin the selection INSIDE the editor before execCommand. On some
            # composers (e.g. the post-page video composer) document.activeElement
            # is a dropdown wrapper, so a bare execCommand targets the wrong node
            # and insertText silently no-ops. A Range collapsed into the editor
            # forces the selection there so insertText lands in ProseMirror.
            " try { const rg = document.createRange(); rg.selectNodeContents(ed);"
            " rg.collapse(false); const sel = window.getSelection();"
            " sel.removeAllRanges(); sel.addRange(rg); } catch (e) {}"
            " document.execCommand('selectAll'); document.execCommand('delete');"
            f" document.execCommand('insertText', false, `{escaped}`);"
            " return ((ed.innerText||'').trim().length>0) ? 'ok' : 'empty'; })()"
        )
        read_js = (
            "((document.querySelector('.tiptap.ProseMirror')"
            "||document.querySelector('[contenteditable=\"true\"]')||{})"
            ".innerText||'').trim()"
        )
        for _ in range(attempts):
            with contextlib.suppress(Exception):
                await _efe(self._tab)
            res = await self._tab.evaluate(fill_js)
            if res == "no-editor":
                raise GrokAPIError("Could not find prompt editor (ProseMirror)")
            await asyncio.sleep(0.25 * d)
            if await self._tab.evaluate(read_js):
                return
            await asyncio.sleep(0.4 * d)
        raise GrokAPIError(
            "Prompt fill did not stick after retries — the editor stayed empty "
            "(backgrounded tab lost document focus, or a Grok UI re-mount race)."
        )

    async def _submit_image_and_wait(self, captured_data: dict, *, timeout: float = 30) -> None:
        """Submit one image batch and wait for new WS jobs or a POST rejection.

        Arm before clicking, including re-submits. Existing jobs cannot satisfy
        a new batch's wait. HTTP capture stops on exit, including exceptions.
        """
        import asyncio
        import time

        from ._internal import parse_generation_error
        from .actions.network_monitor import CDPMonitor
        from .exceptions import GrokQuotaExceededError

        old_jobs = set(captured_data["jobs"])
        async with CDPMonitor(self._tab, "/app-chat/conversations/", method="POST") as monitor:
            submit_probe = await self._submit_hit_test()
            if captured_data.get("submit_ts_ns") is None:
                captured_data["submit_ts_ns"] = time.perf_counter_ns()
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                # Explicit server errors win over inferred UI state. Do not
                # scan model prose for quota wording: only error envelopes.
                if monitor.body:
                    error = parse_generation_error(monitor.body)
                    if error is not None:
                        raise error
                if set(captured_data["jobs"]) - old_jobs:
                    return
                if monitor.failed_reason:
                    raise GrokAPIError(
                        f"create_image: generation request failed at transport: {monitor.failed_reason}",
                        retryable=True,
                    )
                if asyncio.get_running_loop().time() >= deadline:
                    break
                # Some accounts still report limits only in a transient UI
                # alert. Keep this path alongside the server response reader.
                alert = await self._tab.evaluate(
                    r"""(() => {
                      const re = /(weekly|daily|hourly)\s*limit\s*reached|limit reached|reset available|已达上限|次数已用完|额度已用完/i;
                      for (const e of document.querySelectorAll('[role="alert"],[role="status"],div,span,p')) {
                        const t = e.innerText || '';
                        if (t && t.length < 140 && re.test(t)) return t.replace(/\s+/g,' ').slice(0,110);
                      }
                      return '';
                    })()"""
                )
                if alert:
                    raise GrokQuotaExceededError(
                        f"create_image: Grok reports a generation limit reached. "
                        f"Stop this account's generation batch until its limit resets. Alert: {alert!r}"
                    )
                await asyncio.sleep(0.5)

            typed = await self._classify_submit_block(action="create_image")
            if typed is not None:
                raise typed
            raise GrokAPIError(
                f"create_image: no new WebSocket generation jobs received within {timeout:g}s "
                "after submit, and no recognized server error or UI limit was captured. "
                f"Hit-test at click time: {submit_probe.get('blocker') or 'nothing covering the button'}"
                f"{' (a dialog was dismissed first)' if submit_probe.get('dismissed') else ''}, "
                f"clicked at {submit_probe.get('point')}. "
                "The cause and retryability are unknown; inspect the browser session before retrying."
            )

    async def create_image(
        self,
        params: dict,
        *,
        progress_callback: "Callable[[int], Awaitable[bool]] | None" = None,
        _internal: bool = False,
    ) -> ImageGenerationResult:
        """Use when: generating images from a text prompt (txt2img).

        v0.20: this is now txt2img ONLY. To make an image FROM existing
        image(s), use the role-explicit methods instead:
          * one source image  -> :meth:`img2img`
          * several composed   -> :meth:`compose`
        Passing ``images=`` here still works but is deprecated
        and emits a DeprecationWarning. See docs/API_v0.20_redesign.md.

        Navigates to grok.com/imagine, selects Image mode, enters the prompt,
        and captures generated images via WebSocket. Scrolls for more if needed.

        The result already includes image URLs, success_count and moderated_count;
        use these to choose outputs without a follow-up status call. Submission
        checks both WebSocket jobs and explicit server rejection responses.

        IMPORTANT: Generated images are temporary! The gallery disappears on refresh.

        Args:
            params: Dict with keys from IMAGE_KEYS (see grok_web.schema).
                Per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

            progress_callback: Internal callback for shared target across workers.

        Returns:
            ImageGenerationResult with image URLs and generation info.

        In-Grok img2img: passing Grok-native ``images`` ('post:<id>' or a bare
        image_id) makes a NEW image FROM those, referenced by id server-side —
        NO download/re-upload (low moderation). ONE ref = img2img from it (via
        edit_image); MULTIPLE all-Grok refs = compose them in one gen. Local
        files / a Grok+local mix use the upload path. 'ref:<id>' (a saved
        Reference) is rejected — those are video-only (see create_video).

        Failure:
            * GrokQuotaExceededError (retryable=False): a server response or
              visible alert reports exhausted credits/limits. Stop the whole
              account's batch until credits reset or are replenished. Catch
              this before GrokRateLimitError, which is its parent class.
            * GrokAPIError (retryable=False): submit is missing or remains
              covered after closing a dialog. The error describes the blocker;
              inspect the browser before continuing.
            * Other explicit server rejections preserve the server message;
              retryable=None means unknown. A timeout without a server error
              or UI limit also has unknown retryability; inspect the session.
            * A captured request transport failure has retryable=True.
            * GrokRateLimitError (retryable=True): pause the account's workers
              for a global backoff before retrying; do not retry immediately.
            * MULTIPLE Grok-native refs but the compose token is cold →
              GrokAPIError telling you to run any ``create_video(...)`` once
              this session first, then retry. Grok's compose endpoint needs a
              frontend-signed x-statsig-id that only video gen mints; a single
              'post:<id>' ref composes without warming.
            * 'ref:<id>' in images → rejected; saved References are video-only,
              use reference_video({'references': ['<id>'], ...}).

        Examples:
            await client.create_image({"prompt": "a cat wearing sunglasses"})

            # in-Grok img2img — reuse a hero across new scenes (low-mod)
            await client.img2img({
                "source": "post:<hero_image_id>",
                "prompt": "the same character sitting on a park bench",
            })

            # compose TWO Grok images (needs a warmed session — do a
            # create_video first; see Failure above)
            await client.compose({
                "sources": ["<hero_a>", "<hero_b>"],
                "prompt": "the two characters standing together in a park",
            })
        """
        from .schema import IMAGE_KEYS, validate_params

        p = validate_params(params, IMAGE_KEYS)

        prompt = p.get("prompt", "")
        ref_specs: list[str] = list(p.get("images") or [])
        # v0.20 orthogonal API: create_image is txt2img. Feeding source
        # images through `images=` multiplexed img2img/compose into a
        # text method; those now have single-purpose entry points. The
        # overload still works (routes below) but warns. Suppressed when a
        # role method (img2img/compose) is delegating here internally.
        if ref_specs and not _internal:
            import warnings

            warnings.warn(
                "create_image(images=...) is deprecated: "
                "use img2img({'source': <id>, 'prompt': ...}) for one source "
                "image, or compose({'sources': [<id>, ...], 'prompt': ...}) to "
                "combine several. create_image is now txt2img only. "
                "See docs/API_v0.20_redesign.md.",
                DeprecationWarning,
                stacklevel=2,
            )
        # References are consumed by VIDEO generation only (Grok has no
        # reference→image path). Reject 'ref:<id>' here with a clear pointer
        # instead of silently ignoring it or emitting a video.
        if any(str(s).startswith("ref:") for s in ref_specs):
            raise GrokAPIError(
                "create_image: 'ref:<id>' (a saved Reference) is video-only — "
                "Grok consumes saved References only in video gen; use "
                "reference_video({'references': ['<id>'], 'prompt': ...}). To make "
                "a new image from a Grok image, use "
                "img2img({'source': 'post:<image_id>', 'prompt': ...}).",
                retryable=False,
            )

        # In-Grok img2img: a SINGLE Grok-native reference ('post:<id>' or a
        # bare image_id) with a prompt is served via edit_image's imageToImage
        # path — it references the source's media URL server-side (NO download
        # / re-upload → low moderation), unlike the multi/local upload path.
        # This makes "the same character in a new scene" low-mod: the Grok
        # image_id rides in the gen payload directly. (Verified 2026-08: the
        # composer's 生成-gallery attach emits mediaGenInput.imageToImage with
        # the Grok asset id and issues NO /upload-file request.)
        if len(ref_specs) == 1 and prompt:
            from .prompt_parser import classify_image_source as _classify

            _k, _v = _classify(ref_specs[0])
            if _k == "post" or (_k == "file" and _UUID_RE.match(_v)):
                logger.info(
                    "[create_image] single Grok-native ref post:%s → in-Grok "
                    "imageToImage (no re-upload, low-mod).",
                    _v,
                )
                edit = await self.edit_image(
                    {"images": [f"post:{_v}"], "prompt": prompt, "timeout": p.get("timeout", 300)}
                )
                return ImageGenerationResult(
                    prompt=prompt,
                    images=edit.images,
                    conversation_id=edit.conversation_id,
                )

        # MULTIPLE all-Grok-native refs → in-Grok imageToImage COMPOSITION,
        # referenced BY ID (works for ephemeral gens, no gallery). Needs a
        # warm conversations/new statsig token; if cold it raises with a clear
        # warming hint (Failure -> hint) rather than silently degrading.
        if len(ref_specs) >= 2 and prompt:
            from .prompt_parser import classify_image_source as _classify

            grok_ids: list[str] = []
            all_grok = True
            for _spec in ref_specs:
                _k, _v = _classify(_spec)
                if _k == "post" or (_k == "file" and _UUID_RE.match(_v)):
                    grok_ids.append(_v)
                else:
                    all_grok = False
                    break
            if all_grok:
                logger.info(
                    "[create_image] %d Grok-native refs → in-Grok imageToImage "
                    "composition by id (no re-upload, low-mod).",
                    len(grok_ids),
                )
                composed = await self._create_image_via_imagetoimage(
                    grok_ids, prompt, p.get("timeout", 300)
                )
                return ImageGenerationResult(prompt=prompt, images=composed, conversation_id=None)

        aspect_ratio = p.get("aspect_ratio", "2:3")
        min_success = p.get("min_success", 1)
        max_scroll = p.get("max_scroll", 5)
        timeout = p.get("timeout", 300)
        thumbnail_selector = p.get("thumbnail_selector")
        auto_favorite = p.get("auto_favorite", 0)
        # JSON/CLI-friendly shortcut — wrap the int into the equivalent
        # auto_favorite_first_n callable. Skip when caller already passed
        # a thumbnail_selector explicitly (power-user callable wins, per
        # the schema docstring). Default is 0 (opt-in): persistence
        # mutates the user's grok.com account state and should never
        # happen silently — callers who want a durable post_id must ask.
        if thumbnail_selector is None and auto_favorite:
            from .selectors import auto_favorite_first_n as _auto_fav

            thumbnail_selector = _auto_fav(int(auto_favorite))
        elif thumbnail_selector is None and not auto_favorite and not self._persistence_hinted:
            # One-shot nudge per client instance — tell the caller how
            # to persist if they want to, without spamming every call.
            logger.info(
                "[create_image] auto_favorite=0 (default). Generated "
                "images will be ephemeral on the account — URLs work but "
                "there's no post_id for edit_image / img2vid. Pass "
                "auto_favorite=N to also favorite N as persistent posts "
                "(modifies your grok.com favorites list)."
            )
            self._persistence_hinted = True
        quality = p.get("quality", "speed")
        # 'quality' and 'v2' both select the 2026-08 "质量 (v2.0)" tier (Image
        # 2.0, Grok's most powerful image model); 'speed' selects "速度".
        if quality not in {"speed", "quality", "v2", "v2.0"}:
            logger.warning(
                f"Unknown quality {quality!r} (known: 'speed', 'quality'/'v2'); "
                "passing through — Grok UI may reject."
            )
        # Image 2.0 'quality'/'v2' tiers deliver a FIXED batch per submit
        # (~4 images) and do NOT infinite-scroll to generate more (verified
        # live 2026-08: the gallery sits at scroll-bottom and wheel events add
        # nothing). So on these tiers we accumulate toward min_success by
        # RE-SUBMITTING the prompt (each submit = one fresh batch; 提交 stays
        # enabled between batches). 'speed' keeps the proven infinite-scroll
        # path. max_scroll is reinterpreted as the max number of extra batches.
        is_batch_tier = quality in ("quality", "v2", "v2.0")
        import asyncio
        import json as json_mod

        from ai_dev_browser import cdp

        d = self._ui_delay

        # Navigate to imagine page (go to blank first to ensure clean state on reused Chrome)
        current_url = await self._tab.evaluate("window.location.href")
        if "grok.com/imagine" in str(current_url):
            # Already on imagine page (reused Chrome) - force full reload
            logger.debug("[create_image] Reused Chrome on imagine page, forcing reload")
            await self._tab.page_reload()
            await asyncio.sleep(2 * d)
        await self._tab.get(f"{self.BASE_URL}/imagine")
        # Grok's Imagine panel lazy-hydrates the ProseMirror editor; a
        # fixed sleep races the mount on slower/churning builds. Poll up
        # to 30s for the editor to appear so we don't hit Bug #1 flake.
        if not await self._wait_for_selector(".tiptap.ProseMirror", timeout=30):
            raise GrokAPIError(
                "Prompt editor (ProseMirror) did not mount within 30s. "
                "Grok's /imagine hydration may be abnormally slow or the "
                "page structure changed."
            )

        # Set up WebSocket monitoring (imagine page uses wss://grok.com/ws/imagine/listen)
        await self._tab.send(cdp.network.enable())

        # ``submit_ts_ns`` is set right after the submit click succeeds
        # (see the "Step 5b" fail-fast block). ``jobs`` maps job_id to
        # per-job telemetry — first_frame_ts_ns / frame_count are the
        # inputs to the mod-layer heuristic ( v0.19.31+).
        captured_data: dict = {"jobs": {}, "submit_ts_ns": None}

        async def handle_ws_frame(event: cdp.network.WebSocketFrameReceived):
            """Capture WebSocket frames from imagine/listen endpoint."""
            import time as _time

            try:
                payload = event.response.payload_data
                if not payload:
                    return

                data = json_mod.loads(payload)
                msg_type = data.get("type")

                if msg_type == "json":
                    # Job status update
                    job_id = data.get("job_id")
                    if job_id:
                        # Update or create job entry
                        if job_id not in captured_data["jobs"]:
                            captured_data["jobs"][job_id] = {
                                "image_id": job_id,
                                "image_url": "",
                                "moderated": False,
                                "r_rated": False,
                                "progress": 0,
                                "post_id": "",  # Gallery images are temp, no post_id
                                "prompt": data.get("prompt", ""),
                                "full_prompt": data.get("full_prompt", ""),
                                "model_name": data.get("model_name", ""),
                                # v0.19.31: per-attempt mod-layer telemetry
                                "first_frame_ts_ns": _time.perf_counter_ns(),
                                "frame_count": 0,
                            }
                        # Every json frame counts (including the first).
                        captured_data["jobs"][job_id]["frame_count"] += 1

                        # Update progress
                        progress = data.get("percentage_complete", 0)
                        captured_data["jobs"][job_id]["progress"] = int(progress)

                        # Check for moderation and r_rated
                        if data.get("moderated"):
                            captured_data["jobs"][job_id]["moderated"] = True
                        if data.get("r_rated"):
                            captured_data["jobs"][job_id]["r_rated"] = True

                        # When completed, construct the image URL.
                        # The WS payload doesn't include a direct URL field
                        # (only image_id), so we template it. Empirically
                        # verified 2026-04-21: the CDN serves
                        # .../images/<id>.jpg (image/jpeg) and returns 404
                        # NoSuchKey for .png / .png?cache=1 (what older
                        # versions of this code generated). Keep the path
                        # exact — no query-string suffix.
                        if data.get("current_status") == "completed":
                            image_id = data.get("image_id", job_id)
                            captured_data["jobs"][job_id]["image_url"] = (
                                f"https://imagine-public.x.ai/imagine-public/images/{image_id}.jpg"
                            )
                            captured_data["jobs"][job_id]["model_name"] = data.get("model_name", "")
                            captured_data["jobs"][job_id]["full_prompt"] = data.get(
                                "full_prompt", ""
                            )

                elif msg_type == "image":
                    # Image blob received - we don't store the blob (too large)
                    pass

            except json_mod.JSONDecodeError:
                pass
            except Exception:
                pass

        self._tab.add_handler(cdp.network.WebSocketFrameReceived, handle_ws_frame)

        # 2026-04 Grok Imagine UI: the old 模型选择 Radix dropdown is
        # gone. Mode + aspect ratio live inline on the prompt panel as
        # text-toggle buttons (图片 / 视频) and an aria-labelled
        # aspect-ratio dropdown. Submit is still aria-label="提交" but
        # only responds to real CDP mouse input, not JS pointer-event
        # dispatch — the panel runs its own onPointerDown handler that
        # checks Chrome's native pointer state.
        from .actions.extend_seed import enable_focus_emulation

        await enable_focus_emulation(self._tab)

        # Step 1: Make sure 图片 text-toggle is active. On fresh /imagine
        # loads this is the default, but if the Chrome was reused from
        # a 视频 generation the toggle may still be on 视频 — in which case
        # a txt2img submit silently generates a VIDEO instead.
        # 2026-07 UI: the mode segmented-control is [role="radio"] and its
        # label moved to aria-label (inactive radios are icon-only, empty
        # textContent). The old `innerText==='图片' && !aria-label` selector
        # matched nothing → silent no-op → stuck in 视频. Match the radio by
        # aria-label OR text, and skip the click if it's already active.
        await self._tab.evaluate(
            r"""
            (() => {
                const cands = Array.from(
                    document.querySelectorAll('[role="radio"], button')
                );
                const b = cands.find(x =>
                    (x.getAttribute('aria-label')||'').trim() === '图片'
                    || (x.innerText||'').trim() === '图片');
                if (!b) return 'no-toggle';
                if (b.getAttribute('aria-checked') === 'true') return 'already';
                const r = b.getBoundingClientRect();
                const x = r.x + r.width/2, y = r.y + r.height/2;
                const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,
                           pointerType:'mouse', button:0, pointerId:1, isPrimary:true};
                b.dispatchEvent(new PointerEvent('pointerdown', o));
                b.dispatchEvent(new MouseEvent('mousedown', o));
                b.dispatchEvent(new PointerEvent('pointerup', o));
                b.dispatchEvent(new MouseEvent('mouseup', o));
                b.dispatchEvent(new MouseEvent('click', o));
                return 'clicked';
            })()
            """
        )
        await asyncio.sleep(0.5 * d)

        # Step 1b: Select the speed/quality tier (new in 2026-04). Default is
        # 'speed'; Grok's UI persists the last choice, so we always explicitly
        # click. Match the chip by label PREFIX — the 2026-08 Image 2.0 UI
        # renders the quality tier as "质量 (v2.0)" (not bare "质量"), so an
        # exact match silently missed it. quality accepts speed | quality | v2
        # (v2 == the "质量 (v2.0)" tier); English "Speed"/"Quality" too.
        import json as _json_q

        if quality == "speed":
            quality_prefixes = ["速度", "Speed"]
        elif quality in ("quality", "v2", "v2.0"):
            quality_prefixes = ["质量", "Quality"]
        else:
            quality_prefixes = [quality]
        q_click = await self._tab.evaluate(
            r"""
            ((prefixes) => {
                const norm = s => (s||'').trim();
                const b = Array.from(document.querySelectorAll('button'))
                    .find(x => prefixes.some(p => norm(x.innerText).startsWith(p)
                                                || norm(x.getAttribute('aria-label')).startsWith(p)));
                if (!b) return 'not-found';
                const r = b.getBoundingClientRect();
                const x = r.x + r.width/2, y = r.y + r.height/2;
                const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,
                           pointerType:'mouse', button:0, pointerId:1, isPrimary:true};
                b.dispatchEvent(new PointerEvent('pointerdown', o));
                b.dispatchEvent(new MouseEvent('mousedown', o));
                b.dispatchEvent(new PointerEvent('pointerup', o));
                b.dispatchEvent(new MouseEvent('mouseup', o));
                b.dispatchEvent(new MouseEvent('click', o));
                return 'clicked:' + norm(b.innerText).slice(0, 20);
            })(__PREFIXES__)
            """.replace("__PREFIXES__", _json_q.dumps(quality_prefixes))
        )
        if q_click == "not-found":
            logger.warning(
                "[create_image] quality tier chip %r not found (prefixes=%r) — "
                "Grok may have renamed it again; using whatever tier is active.",
                quality,
                quality_prefixes,
            )
        await asyncio.sleep(0.3 * d)

        # Step 2: Set aspect ratio. The 宽高比 button opens a popup of
        # aspect-ratio options. Each has text like '2:3', '3:2', '1:1',
        # '9:16', '16:9'. Users can also pass 'portrait' / 'landscape'
        # / 'square' — translate to the concrete ratio labels.
        _aspect_aliases = {
            "portrait": "2:3",
            "landscape": "3:2",
            "square": "1:1",
        }
        aspect_label = _aspect_aliases.get(aspect_ratio, aspect_ratio)
        # Step 2: open 宽高比 popup. Multi-locale aria-label list (Grok
        # 2026-05 sometimes ships English-only on certain account locales
        # / experiments).
        open_result = await self._tab.evaluate(
            r"""
            (() => {
                const wanted = ['宽高比', 'Aspect ratio', 'Aspect Ratio', 'Ratio'];
                const b = Array.from(document.querySelectorAll('button'))
                    .find(x => wanted.includes((x.getAttribute('aria-label')||'').trim()));
                if (!b) return 'no-btn';
                const r = b.getBoundingClientRect();
                const x = r.x + r.width/2, y = r.y + r.height/2;
                const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,
                           pointerType:'mouse', button:0, pointerId:1, isPrimary:true};
                b.dispatchEvent(new PointerEvent('pointerdown', o));
                b.dispatchEvent(new MouseEvent('mousedown', o));
                b.dispatchEvent(new PointerEvent('pointerup', o));
                b.dispatchEvent(new MouseEvent('mouseup', o));
                b.dispatchEvent(new MouseEvent('click', o));
                return 'ok';
            })()
            """
        )
        if open_result != "ok":
            # 2026-05 reproduce: Grok renamed/restructured the aspect
            # button on some locales. Silent fallback meant users got
            # Grok's default landscape and didn't know why. Now: dump
            # candidate buttons so the next failure is debuggable, log
            # a clear warning so caller knows aspect_ratio was ignored.
            candidates = await self._tab.evaluate(
                r"""
                (() => {
                    const out = Array.from(document.querySelectorAll('button'))
                        .filter(b => {
                            const r = b.getBoundingClientRect();
                            return r.width > 0 && r.height > 0;
                        })
                        .map(b => ({
                            aria: (b.getAttribute('aria-label')||'').trim(),
                            text: (b.innerText||'').trim().slice(0, 30),
                        }))
                        .filter(d => d.aria || d.text)
                        .slice(0, 25);
                    return JSON.stringify(out);
                })()
                """
            )
            try:
                cand = json.loads(candidates) if isinstance(candidates, str) else None
            except Exception:
                cand = None
            logger.warning(
                "[create_image] aspect_ratio button (宽高比/Aspect ratio) "
                "not found — generation will use Grok's default aspect "
                "(typically landscape). Requested aspect=%r was IGNORED. "
                "Visible button candidates: %r. If the button has been "
                "renamed, file an issue with this list.",
                aspect_label,
                cand,
            )
        else:
            # Poll for menuitems to mount, then click the matching one.
            # Grok 2026-06: ai-dev-browser 0.10.0's webdriver-hiding changed
            # the page-load timing enough that the popup is now opened
            # before React mounts its menuitems → previous single-evaluate
            # got `available: []` and silently fell back to Grok's default
            # aspect. Reporter on 0.10.0 lost a full batch to this race
            # before noticing.
            #
            # Label match: FIRST LINE of innerText (Grok 2026-05 added an
            # orientation suffix on a newline, so '9:16' became
            # '9:16\nVertical' — ratio still on line 1). Exact-match
            # fallback for older UI variants.
            click_js = r"""
                (() => {
                    const want = "__LABEL__";
                    // 2026-08: Grok changed the aspect popup items from
                    // [role=menuitem] to [role=option] (the popup now also
                    // carries speed/quality options). Match both so this
                    // survives the role rename.
                    const items = Array.from(document.querySelectorAll(
                        '[role="menuitem"], [role="option"], [role="menuitemradio"]'));
                    if (items.length === 0) {
                        return JSON.stringify({ok: false, populated: false, available: []});
                    }
                    const firstLine = el => (el.innerText || '')
                        .trim()
                        .split(/[\n\r]/)[0]
                        .trim();
                    const mi = items.find(x => firstLine(x) === want)
                        || items.find(x => (x.innerText||'').trim() === want);
                    if (!mi) {
                        return JSON.stringify({
                            ok: false,
                            populated: true,
                            available: items.map(it => (it.innerText||'').trim()).slice(0, 12),
                        });
                    }
                    const r = mi.getBoundingClientRect();
                    const x = r.x + r.width/2, y = r.y + r.height/2;
                    const o = {bubbles:true, cancelable:true, clientX:x, clientY:y,
                               pointerType:'mouse', button:0, pointerId:1, isPrimary:true};
                    mi.dispatchEvent(new PointerEvent('pointerdown', o));
                    mi.dispatchEvent(new MouseEvent('mousedown', o));
                    mi.dispatchEvent(new PointerEvent('pointerup', o));
                    mi.dispatchEvent(new MouseEvent('mouseup', o));
                    mi.dispatchEvent(new MouseEvent('click', o));
                    return JSON.stringify({ok: true, populated: true});
                })()
            """.replace("__LABEL__", aspect_label)

            cr: dict = {}
            deadline = asyncio.get_event_loop().time() + 2.0
            while asyncio.get_event_loop().time() < deadline:
                click_result_raw = await self._tab.evaluate(click_js)
                try:
                    cr = json.loads(click_result_raw) if isinstance(click_result_raw, str) else {}
                except Exception:
                    cr = {}
                if cr.get("ok"):
                    break
                # If popup populated but our label isn't in it, no point
                # polling — it's a real rename, not a mount race.
                if cr.get("populated"):
                    break
                await asyncio.sleep(0.1)

            if not cr.get("ok"):
                # Close popup so we don't leave the UI in a broken state
                # for the next step.
                await self._tab.evaluate("document.body.click()")
                if cr.get("populated"):
                    raise GrokAPIError(
                        f"create_image: aspect_ratio menuitem {aspect_label!r} "
                        f"not found in popup. Available menuitems: "
                        f"{cr.get('available')!r}. Likely Grok renamed the "
                        f"labels (e.g. '9:16' → '9:16 (portrait)'). aspect_ratio "
                        f"is an explicit caller intent — failing fast rather "
                        f"than silently falling back to Grok's default "
                        f"(which would produce images with the WRONG aspect)."
                    )
                raise GrokAPIError(
                    f"create_image: aspect_ratio popup never populated any "
                    f"menuitems within 2s of opening — Grok's lazy mount "
                    f"didn't complete. Likely a page-load timing race "
                    f"(ai-dev-browser 0.10.0+ changes are known to widen "
                    f"the window). aspect_ratio={aspect_label!r} requested; "
                    f"failing fast rather than silently falling back to "
                    f"Grok's default."
                )
            await asyncio.sleep(0.5 * d)

        # Step 2.5: Upload reference images (if any). One setFileInputFiles
        # call for ALL refs — calling it multiple times REPLACES rather
        # than appends. Each upload becomes @1, @2, ... in Grok's @
        # popup (no implicit source on the Imagine homepage, unlike
        # edit_image's edit panel where @1 is the source).
        #
        # NOTE: a SINGLE pure-Grok-native ref ('post:<id>' / bare image_id) is
        # intercepted far earlier and served IN-GROK via edit_image's
        # imageToImage path (no download/re-upload → low moderation). Anything
        # reaching here (local files, multi-ref, mixed) uses the upload path.
        ref_paths: list[Path] = []
        ref_tmpdir: Path | None = None
        if ref_specs:
            import tempfile

            ref_tmpdir = Path(tempfile.mkdtemp(prefix="grok_create_image_refs_"))
            try:
                ref_paths = await self._resolve_image_refs_to_local(ref_specs, ref_tmpdir)
                doc = await self._tab.send(cdp.dom.get_document(-1, True))
                node_id = await self._tab.send(
                    cdp.dom.query_selector(doc.node_id, 'input[type="file"][name="files"]')
                )
                if not node_id:
                    raise GrokAPIError("create_image: file input not found on Imagine page")
                from ai_dev_browser.core._element import filter_recurse

                node = filter_recurse(doc, lambda n: n.node_id == node_id)
                await self._tab.send(
                    cdp.dom.set_file_input_files(
                        [str(p.absolute()) for p in ref_paths],
                        backend_node_id=node.backend_node_id,
                    )
                )
                # Wait for Remove buttons to appear
                from .actions.imagine_input import _count_uploaded_images

                deadline = asyncio.get_event_loop().time() + 15
                while asyncio.get_event_loop().time() < deadline:
                    cnt = await _count_uploaded_images(self._tab)
                    if cnt >= len(ref_paths):
                        break
                    await asyncio.sleep(0.5)
                else:
                    raise GrokAPIError(
                        f"create_image: only {cnt}/{len(ref_paths)} reference "
                        "images appeared after upload (timed out at 15s)."
                    )
            except BaseException:
                # Best-effort cleanup on any error path
                if ref_tmpdir and ref_tmpdir.exists():
                    for f in ref_tmpdir.iterdir():
                        f.unlink(missing_ok=True)
                    ref_tmpdir.rmdir()
                raise

        # Step 3: Fill the prompt into the tiptap editor.
        # If we have refs AND the prompt uses @N markers, walk segments
        # via set_prompt_with_refs (types text, types @, clicks 'Image N').
        # Otherwise plain execCommand insert (tiptap-safe).
        if not await self._wait_for_selector(".tiptap.ProseMirror", timeout=10):
            raise GrokAPIError("Prompt editor (ProseMirror) disappeared after aspect selection")

        prompt_filled_via_refs = False
        if ref_specs and prompt:
            from .actions.imagine_input import set_prompt_with_refs
            from .prompt_parser import parse_prompt

            try:
                segments = parse_prompt(prompt, [str(p) for p in ref_paths])
            except ValueError as e:
                raise GrokAPIError(
                    f"create_image: {e} (images map to @1..@{len(ref_paths)})"
                ) from e
            if any(s["type"] == "ref" for s in segments):
                await set_prompt_with_refs(self._tab, segments, delay=self._ui_delay)
                prompt_filled_via_refs = True
                await asyncio.sleep(1 * d)

        if not prompt_filled_via_refs:
            # Robust fill (focus-emul-before-fill + verify/retry) so it works on
            # a BACKGROUNDED tab (extension transport / non-foreground window).
            await self._fill_prompt_robust(prompt)
            await asyncio.sleep(1 * d)

        # Capture POST rejections as well as WS jobs, before clicking submit.
        await self._submit_image_and_wait(captured_data)

        # Step 6: Wait for the initial batch to finish. Batch size is
        # tier-dependent (speed ≈ 6, Image 2.0 'quality'/'v2' ≈ 4), so DON'T
        # hard-code a count — a fixed `>= 6` made v2 (batch of 4) wait the full
        # `timeout` every call for a 6th image that never arrives (BR 2026-08).
        # Break when the batch has settled: all registered jobs are complete
        # and the completed count has stopped growing, or min_success is met.
        start_time = asyncio.get_event_loop().time()
        settle_ok = 0
        prev_completed = -1
        while asyncio.get_event_loop().time() - start_time < timeout:
            all_jobs = list(captured_data["jobs"].values())
            completed = [job for job in all_jobs if job.get("progress") == 100]
            if len(completed) >= min_success:
                break
            # Settled = ≥1 done, every registered job done, count stable a few
            # checks (catches images that register slightly after the first).
            if all_jobs and len(completed) == len(all_jobs) and len(completed) == prev_completed:
                settle_ok += 1
                if settle_ok >= 3:
                    break
            else:
                settle_ok = 0
            prev_completed = len(completed)
            await asyncio.sleep(1)

        async def _resubmit_batch() -> bool:
            """Re-fill the prompt and click 提交 to trigger another fixed batch.

            Image 2.0 'quality'/'v2' tiers have no infinite-scroll (verified
            live 2026-08: 提交 stays enabled between batches and each click
            yields a fresh ~4-image batch). In-page, NO reload. Returns True if
            the click fired, False if the submit button is absent/disabled.
            """
            try:
                await self._fill_prompt_robust(prompt)  # focus-emul + verify/retry
            except GrokAPIError:
                return False
            await asyncio.sleep(0.5 * d)
            rect_raw = await self._tab.evaluate(
                r"""
                JSON.stringify((() => {
                    const b = document.querySelector('button[aria-label="提交"]')
                           || document.querySelector('button[aria-label="Submit"]')
                           || document.querySelector('button[type="submit"]');
                    if (!b) return null;
                    const r = b.getBoundingClientRect();
                    return {x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2),
                            disabled: b.disabled || b.getAttribute('aria-disabled') === 'true'};
                })())
                """
            )
            rect = json_mod.loads(rect_raw) if isinstance(rect_raw, str) else rect_raw
            if not rect or rect.get("disabled"):
                return False
            await self._submit_image_and_wait(captured_data)
            return True

        # Step 7: generate more until min_success.
        #   * speed tier  -> scroll the gallery (infinite-scroll loads more).
        #   * batch tiers -> re-submit the prompt (no infinite-scroll; BR 2026-08).
        # Note: Grok rate-limits generation - new batches appear every 2-3 minutes
        # We use exponential backoff when scroll doesn't generate new jobs
        scroll_count = 0
        jobs_before_scroll = 0
        consecutive_no_new_jobs = 0
        while scroll_count < max_scroll:
            # Wait until ALL current jobs have completed (progress=100)
            # This ensures moderated status has been received for all images
            prev_job_count = 0
            stable_count = 0
            stable_wait_start = asyncio.get_event_loop().time()
            max_stable_wait = 30  # Max 30 seconds to wait for stability

            while stable_count < 3:  # Wait for 3 consecutive stable checks
                # Timeout check
                if asyncio.get_event_loop().time() - stable_wait_start > max_stable_wait:
                    logger.debug("[scroll] stable wait timeout after 30s")
                    break

                all_jobs = list(captured_data["jobs"].values())
                completed = [job for job in all_jobs if job.get("progress") == 100]

                # Check if all jobs are completed and count is stable
                if len(completed) == len(all_jobs) and len(all_jobs) > 0:
                    if len(all_jobs) == prev_job_count:
                        stable_count += 1
                    else:
                        stable_count = 0
                    prev_job_count = len(all_jobs)
                else:
                    stable_count = 0
                    prev_job_count = len(all_jobs)

                await asyncio.sleep(1)

            # Now count non-moderated (successful) images
            completed = [
                job for job in captured_data["jobs"].values() if job.get("progress") == 100
            ]
            success_count = sum(1 for job in completed if not job.get("moderated"))
            moderated_count = sum(1 for job in completed if job.get("moderated"))

            logger.info(
                f"[scroll {scroll_count}] jobs={len(completed)}, success={success_count}, moderated={moderated_count}, target={min_success}"
            )

            # Check shared target callback (used by pool for multi-worker coordination)
            if progress_callback is not None:
                should_continue = await progress_callback(success_count)
                if not should_continue:
                    logger.info(
                        f"[scroll] progress_callback signaled stop at {success_count} success"
                    )
                    break

            if success_count >= min_success:
                logger.info(f"[scroll] reached min_success={min_success}, stopping")
                break

            # Image 2.0 batch tiers ('quality'/'v2'): no infinite-scroll — get
            # more by RE-SUBMITTING the prompt (each submit = one fresh batch),
            # not by scrolling. Verified live 2026-08. This is the internalised
            # form of the reporter's "loop create_image N times" workaround, so
            # create_image(quality='v2', min_success=N) just works.
            if is_batch_tier:
                jobs_before = len(captured_data["jobs"])
                fired = await _resubmit_batch()
                if not fired:
                    # 提交 gone/disabled → distinguish throttle vs simply done.
                    typed = await self._classify_submit_block(action="create_image")
                    if typed is not None:
                        raise typed
                    logger.info(
                        "[create_image] batch tier: 提交 no longer fireable "
                        "(disabled/absent); stopping at success=%d",
                        success_count,
                    )
                    break
                logger.info(
                    "[create_image] batch tier: re-submitted for another batch "
                    "(success=%d, target=%d, batch %d/%d)",
                    success_count,
                    min_success,
                    scroll_count + 1,
                    max_scroll,
                )
                # Wait for the new batch to register + fully render before the
                # next iteration recounts (bounded so a stalled batch can't
                # hang). The loop-top stability wait then confirms completion.
                batch_deadline = asyncio.get_event_loop().time() + min(timeout, 200)
                while asyncio.get_event_loop().time() < batch_deadline:
                    all_jobs = list(captured_data["jobs"].values())
                    if len(all_jobs) > jobs_before and all(
                        j.get("progress") == 100 for j in all_jobs
                    ):
                        break
                    await asyncio.sleep(2)
                if len(captured_data["jobs"]) == jobs_before:
                    # Re-submit fired but produced no new jobs — treat like the
                    # scroll no-progress case: classify throttle, else stop.
                    typed = await self._classify_submit_block(action="create_image")
                    if typed is not None:
                        raise typed
                    logger.warning(
                        "[create_image] batch tier: re-submit produced no new "
                        "jobs; stopping at success=%d",
                        success_count,
                    )
                    break
                scroll_count += 1
                continue

            # Check if scrolling is generating new jobs
            if scroll_count > 0 and len(completed) == jobs_before_scroll:
                consecutive_no_new_jobs += 1
                logger.warning(
                    f"[scroll] no new jobs after scroll {scroll_count}, jobs still at {len(completed)} (consecutive: {consecutive_no_new_jobs})"
                )
            else:
                consecutive_no_new_jobs = 0  # Reset when new jobs appear
            jobs_before_scroll = len(completed)

            # When no new jobs after 3 scroll cycles, two possibilities:
            #   (a) Grok is rate-limiting generation but submit still works
            #       — new batches will eventually appear; backoff and retry.
            #   (b) Grok server-side disabled the submit button (hourly limit,
            #       quota exhausted, preflight content moderation block,
            #       account flag). No new jobs will EVER appear no matter
            #       how long we wait. Used to silently loop until
            #       max_scroll abort, wasting 10-30 min per call.
            #
            # Probe submit-button state + nearby banners to distinguish.
            # The probe is cheap (one JS evaluate) and only fires when
            # we'd otherwise be sleeping anyway.
            if consecutive_no_new_jobs >= 3:
                # Same classifier as the submit-click-fail site —
                # silent-disabled-no-banner now resolves to
                # GrokRateLimitError so downstream pools early-exit
                # instead of escalating the throttle via retry.
                typed = await self._classify_submit_block(action="create_image")
                if typed is not None:
                    raise typed

                # Submit is still active → genuine rate-limit, just slow.
                # Wait longer before next scroll (15s, 30s, capped at 60s).
                backoff_wait = min(15 * (2 ** (consecutive_no_new_jobs - 3)), 60)
                logger.info(
                    f"[scroll] rate-limited but submit still enabled, "
                    f"waiting {backoff_wait}s before next scroll"
                )
                await asyncio.sleep(backoff_wait)

            # Scroll down to trigger more generation.
            #
            # Grok's infinite-scroll loader listens for TRUSTED wheel
            # events on the gallery container. ``container.scrollTop =
            # scrollHeight`` from JS moves the scrollbar but does not
            # fire a wheel event, so the sentinel/IntersectionObserver
            # that mounts more jobs never triggers — the loader stays
            # silent and new gens never start. Use CDP
            # Input.dispatchMouseEvent with type=mouseWheel for
            # isTrusted=true events.
            scroll_anchor_raw = await self._tab.evaluate(
                r"""
                JSON.stringify((() => {
                    const c = document.querySelector('.overflow-scroll') ||
                              document.querySelector('[class*="overflow-scroll"]') ||
                              document.querySelector('main');
                    if (!c) return null;
                    const r = c.getBoundingClientRect();
                    const vx = Math.max(0, r.x);
                    const vy = Math.max(0, r.y);
                    const vw = Math.min(window.innerWidth, r.x + r.width) - vx;
                    const vh = Math.min(window.innerHeight, r.y + r.height) - vy;
                    if (vw <= 0 || vh <= 0) return null;
                    return {
                        x: Math.round(vx + vw / 2),
                        y: Math.round(vy + vh / 2),
                    };
                })())
                """
            )
            import json as _json_scroll

            anchor = (
                _json_scroll.loads(scroll_anchor_raw)
                if isinstance(scroll_anchor_raw, str)
                else scroll_anchor_raw
            )
            if not anchor:
                # Fallback: viewport centre.
                anchor = {"x": 640, "y": 400}
            # Fire wheel events until we reach the bottom (or give up
            # after N). Each wheel ~800px; modern galleries need several.
            for _ in range(12):
                await self._tab.send(
                    cdp.input_.dispatch_mouse_event(
                        type_="mouseWheel",
                        x=float(anchor["x"]),
                        y=float(anchor["y"]),
                        delta_x=0.0,
                        delta_y=800.0,
                        pointer_type="mouse",
                    )
                )
                await asyncio.sleep(0.15)
                at_bottom = await self._tab.evaluate(
                    r"""
                    (() => {
                        const c = document.querySelector('.overflow-scroll') ||
                                  document.querySelector('[class*="overflow-scroll"]') ||
                                  document.querySelector('main');
                        if (!c) return true;
                        return (c.scrollTop + c.clientHeight) >= (c.scrollHeight - 150);
                    })()
                    """
                )
                if at_bottom:
                    break
            await asyncio.sleep(3 * d)  # Brief wait for scroll to trigger new jobs
            scroll_count += 1

        # Build result
        images = list(captured_data["jobs"].values())
        selected_post_ids: list[str] = []

        # Step 8: Collect post_ids via thumbnail_selector callback
        # When user clicks "Create Video" on a gallery image, Grok auto-favorites it
        # by sending POST /rest/media/post/like with {"id": "post_id"}
        # We capture these requests to get post_ids without navigation
        logger.info(
            f"[create_image] thumbnail_selector={thumbnail_selector is not None}, "
            f"images={len(images)} → will {'enter' if thumbnail_selector and images else 'skip'} capture block"
        )
        if thumbnail_selector and images:
            await asyncio.sleep(2 * d)  # Wait for DOM to settle

            # Set up request capture for /rest/media/post/like
            captured_like_ids: list[str] = []

            # Expose the running count to the selector so it can verify
            # its clicks actually fire persist requests, and retry.
            self._captured_persist_count = lambda: len(captured_like_ids)  # noqa: E731

            # 2026-04 UI POSTs /rest/media/post/create with body carrying
            # the gallery image's public URL; the RESPONSE is the new
            # post_id. Legacy UI POSTed /rest/media/post/like with id in
            # the request body. Support both: track req_ids on
            # RequestWillBeSent, extract id from whichever side carries
            # it on LoadingFinished.
            _pending_req_ids: set[str] = set()
            _request_bodies: dict[str, str] = {}

            async def on_persist_request(event: cdp.network.RequestWillBeSent):
                url = event.request.url
                if "/rest/media" in url:
                    logger.info(f"[post_id_capture] req seen: {url}")
                if MEDIA_POST_CREATE_ENDPOINT not in url and MEDIA_POST_LIKE_ENDPOINT not in url:
                    return
                _pending_req_ids.add(event.request_id)
                post_data = getattr(event.request, "post_data", None)
                if not post_data:
                    try:
                        r = await self._tab.send(
                            cdp.network.get_request_post_data(event.request_id)
                        )
                        post_data = r
                    except Exception:
                        pass
                if post_data:
                    _request_bodies[event.request_id] = post_data
                logger.info(
                    f"[post_id_capture] tracking {url} req_id={event.request_id} "
                    f"req_body={(post_data or '')[:150]!r}"
                )

            async def on_persist_finished(event: cdp.network.LoadingFinished):
                if event.request_id not in _pending_req_ids:
                    return
                logger.info(f"[post_id_capture] finished req_id={event.request_id}")
                _pending_req_ids.discard(event.request_id)
                # Try response body first (2026-04 /create path)
                body = ""
                try:
                    body_result = await self._tab.send(
                        cdp.network.get_response_body(request_id=event.request_id)
                    )
                    body = body_result[0] if isinstance(body_result, tuple) else str(body_result)
                except Exception as e:
                    logger.warning(f"[post_id_capture] response body fetch failed: {e}")
                logger.info(f"[post_id_capture] response body preview: {body[:300]!r}")
                # Fall back to request body (legacy /like path)
                req_body = _request_bodies.pop(event.request_id, "")

                import re

                post_id = None
                for src in (body, req_body):
                    if not src:
                        continue
                    try:
                        data = json_mod.loads(src)
                    except Exception:
                        data = None
                    if isinstance(data, dict):
                        post_id = (
                            data.get("id")
                            or data.get("postId")
                            or (data.get("post") or {}).get("id")
                        )
                    if not post_id:
                        m = re.search(r'"(?:postId|id)"\s*:\s*"([0-9a-f-]{36})"', src)
                        if m:
                            post_id = m.group(1)
                    if post_id:
                        break

                if post_id and post_id not in captured_like_ids:
                    captured_like_ids.append(post_id)
                    logger.info(f"[post_id_capture] Captured post_id: {post_id}")

            self._tab.add_handler(cdp.network.RequestWillBeSent, on_persist_request)
            self._tab.add_handler(cdp.network.LoadingFinished, on_persist_finished)

            # Get count of gallery items
            item_count_result = await self._tab.evaluate(
                "document.querySelectorAll('[role=\"listitem\"]').length"
            )
            item_count = int(item_count_result) if item_count_result else 0

            # Call the selector callback
            # For manual selection: user clicks "Create Video" in browser, we capture post_ids
            # The callback can wait for user input (e.g., signal file, keyboard input)
            # then return indices (which we ignore - we use captured_like_ids instead)
            await thumbnail_selector(item_count, self._scan_favorited_indices)

            # Use captured post_ids from /rest/media/post/like requests
            selected_post_ids = captured_like_ids

        # Post-generation aspect-ratio verification. Probe the natural
        # dimensions of the first non-moderated image and compare to the
        # ratio implied by `aspect_label`. Mismatch >5% → loud warning.
        # Two known causes: (a) UI manipulation silently failed (caught
        # above by no-btn / aspect-not-found), (b) Grok backend chose to
        # override (visual-layout-driven, observed for multi-actor scenes).
        try:
            await self._verify_aspect_ratio(images, requested=aspect_label)
        except Exception as _e:
            logger.debug(f"[create_image] aspect verification skipped: {_e}")

        # Gallery is ephemeral as of 2026-05 — clears immediately after
        # generation. Callers that rely on the post-gen browse-and-heart
        # human workflow need to use auto_favorite= or thumbnail_selector=
        # instead. Hint once per client.
        if not auto_favorite and thumbnail_selector is None and not self._gallery_ephemeral_hinted:
            logger.info(
                "[create_image] Generation complete. NOTE: Grok's frontend "
                "now clears the gallery DOM state immediately after the "
                "last image lands (regression observed 2026-05). The "
                "image_url fields in the result remain durable on Grok's "
                "CDN for hours, so post-process flows (download + filter) "
                "still work. But the manual 'browse the gallery in the "
                "browser and click hearts' workflow no longer works — "
                "pass auto_favorite=N to persist the first N images "
                "as posts, or thumbnail_selector=signal_file_selector(...) "
                "for human-in-the-loop. Hint fires once per client."
            )
            self._gallery_ephemeral_hinted = True

        # v0.19.31: build the per-attempt mod-layer trace.
        # v0.19.32: heuristic simplified — image_url presence is the
        # primary discriminator (Grok templates image_url only when
        # ``current_status == "completed"``). Frame count turned out
        # to be unreliable (moderated attempts stream fewer frames
        # than successes as Grok short-circuits after moderation).
        # Strip the internal telemetry keys from the raw job dicts
        # so ``result.images`` stays free of implementation detail
        # (attempts_trace carries the diagnostic).
        from ._internal import classify_mod_layer

        submit_ts_ns = captured_data.get("submit_ts_ns")
        attempts_trace: list[dict[str, Any]] = []
        for index, job in enumerate(captured_data["jobs"].values()):
            first_frame_ns = job.get("first_frame_ts_ns")
            frames = int(job.get("frame_count", 0))
            latency_ms: int | None = None
            if submit_ts_ns and first_frame_ns:
                latency_ms = max(0, (first_frame_ns - submit_ts_ns) // 1_000_000)
            has_url = bool(job.get("image_url"))
            is_moderated = bool(job.get("moderated"))
            is_r_rated = bool(job.get("r_rated"))
            if is_moderated:
                final_verdict = "moderated"
            elif is_r_rated:
                final_verdict = "r_rated"
            elif job.get("progress") == 100 and has_url:
                final_verdict = "success"
            else:
                final_verdict = "incomplete"

            # Layer classification lives in _internal.classify_mod_layer
            # so downstream consumers can reclassify raw traces (e.g.
            # after a heuristic tuning round) without re-running the
            # gen. Rule summary (full docstring on the helper):
            #   not moderated              → None
            #   moderated + no image_url   → prompt_intent
            #   moderated + image_url +    → uncertain
            #     latency < 1500 ms
            #   moderated + image_url +    → vision_output
            #     latency ≥ 1500 ms
            estimated_mod_layer = classify_mod_layer(
                is_moderated=is_moderated,
                has_image_url=has_url,
                latency_ms=latency_ms,
            )

            attempts_trace.append(
                {
                    "index": index,
                    "image_id": job.get("image_id", ""),
                    "submit_to_first_frame_ms": latency_ms,
                    "frames_received": frames,
                    "final_verdict": final_verdict,
                    "image_url": job.get("image_url") or None,
                    "estimated_mod_layer": estimated_mod_layer,
                }
            )

        # Drop internal telemetry keys from the images list — those are
        # implementation detail. attempts_trace carries them.
        clean_images = [
            {k: v for k, v in job.items() if k not in ("first_frame_ts_ns", "frame_count")}
            for job in images
        ]

        return ImageGenerationResult(
            prompt=prompt,
            images=clean_images,
            conversation_id=None,  # Not available via WebSocket
            selected_post_ids=selected_post_ids,
            attempts_trace=attempts_trace,
        )

    # Keyword pools for classifying probe text into typed exceptions.
    # SSOT used by ``_classify_submit_block``; the JS-side KEYWORDS list
    # in ``_probe_submit_state`` is intentionally a superset so the
    # candidate_messages pool never strips text the classifier would
    # have matched.
    _QUOTA_HINTS = (
        "quota",
        "daily limit",
        "subscription",
        "upgrade to",
        "exhausted",
        "已达",
        "上限",
        "超出今日",
        "今日上限",
        "配额",
        "用完",
        "用尽",
    )
    _RATE_HINTS = (
        "rate limit",
        "rate-limit",
        "try again",
        "too many",
        "throttle",
        "wait a moment",
        "wait a few",
        "limit reached",
        "minute",
        "稍后再试",
        "请稍候",
        "请稍后",
        "请等待",
        "频率",
        "频次",
        "太多",
        "限次",
        "稍候",
        "稍后",
        "分钟",
    )

    async def _classify_submit_block(self, *, action: str):
        """Probe submit state + nearby banners; return the most-specific
        typed exception describing why the composer is blocked.

        Returns:
            * :class:`GrokQuotaExceededError` — banner / candidate text
              matches a quota keyword (account is done for the cycle).
            * :class:`GrokRateLimitError` — banner / candidate text
              matches a rate-limit keyword, OR submit is silently
              disabled with NO visible banner / dialog text. The second
              case is critical: as of 2026-06 Grok's hourly anti-abuse
              throttle simply disables the submit button without
              rendering any banner, so the only signal callers get is
              a state change on the button itself. Misclassifying that
              as a generic error invites retry-driven escalation to a
              multi-hour Turnstile hard-flag (see reporter's
              ``rate_limit_escalates_on_retry`` incident pattern), so
              we default to RateLimit and let
              :class:`grok_web.pool.BrowserWorkerPool` early-exit.
            * :class:`GrokAPIError` — never returned; if classification
              cannot find a clear signal we still return RateLimit per
              the safety argument above. (Generic GrokAPIError is the
              caller's fallback when this method returns ``None``.)
            * ``None`` — submit is NOT in a blocked state (button is
              present and enabled). Caller should fall through to its
              own scenario-specific error (e.g. "overlay intercepted
              click", "rendering bug").

        Args:
            action: Name of the calling method (e.g. ``"create_image"``)
                surfaced in the error message so multi-source stacks
                are diagnosable.
        """
        from .exceptions import GrokQuotaExceededError, GrokRateLimitError

        submit_state = await self._probe_submit_state()
        if not submit_state.get("submit_disabled"):
            return None  # submit is enabled — not a server-side block

        banners = submit_state.get("banners") or []
        candidate_messages = submit_state.get("candidate_messages") or []
        combined_text = " | ".join(
            list(banners) + [cm.get("text", "") for cm in candidate_messages]
        ).lower()

        if any(s in combined_text for s in self._QUOTA_HINTS):
            return GrokQuotaExceededError(
                f"{action}: submit button is disabled and the page "
                f"indicates quota exhaustion. Stop generating until "
                f"quota resets. banners={banners!r}, "
                f"candidate_messages={candidate_messages!r}"
            )
        if any(s in combined_text for s in self._RATE_HINTS):
            return GrokRateLimitError(
                f"{action}: submit button is disabled (rate-limited). "
                f"banners={banners!r}, "
                f"candidate_messages={candidate_messages!r}. "
                f"Wait several minutes before retrying."
            )
        # A SUCCESSFUL submit CLEARS the editor (the prompt was sent), so an
        # empty editor can ALSO mean "submit worked but generation is gated" —
        # e.g. Grok's "Weekly limit reached / You have N resets available"
        # alert. Check that BEFORE blaming an empty fill, or a rate-limited-but-
        # successful submit gets mis-typed as a prompt-fill bug (observed while
        # driving a real account near its weekly cap over the extension
        # transport). This alert may not be a submit-adjacent banner, so probe
        # the page directly.
        limit_alert = await self._tab.evaluate(
            "(() => {"
            " const re = /(weekly|daily|hourly)\\s*limit\\s*reached|limit reached|reset available|"
            "已达上限|次数已用完|额度已用完|本周(生成)?已达上限/i;"
            " const els = Array.from(document.querySelectorAll("
            '\'[role="alert"],[role="status"],div,span,p\'));'
            " for (const e of els) { const t = (e.innerText||'');"
            "   if (t && t.length < 140 && re.test(t)) return t.replace(/\\s+/g,' ').slice(0,110); }"
            " return ''; })()"
        )
        if limit_alert:
            return GrokQuotaExceededError(
                f"{action}: submit fired but Grok reports a generation limit "
                f"reached — the account is capped until it resets. Stop "
                f"generating; do not retry. Alert: {limit_alert!r}"
            )
        # BEFORE blaming a throttle: an EMPTY prompt editor disables submit
        # exactly the same way. If the prompt never got typed in, this is a
        # UI-not-ready / prompt-fill failure (e.g. the 2026-08 Image 2.0
        # redesign broke a fill path) — NOT a server-side throttle.
        # Misreporting it as an hourly throttle sends users to wait 24h for
        # nothing (the reported symptom). Type it distinctly + retryable.
        prompt_text = await self._tab.evaluate(
            "((e)=>e?(e.innerText||'').trim():null)("
            "document.querySelector('.tiptap.ProseMirror')"
            "||document.querySelector('[contenteditable=\"true\"]'))",
            await_promise=False,
        )
        if prompt_text is not None and not str(prompt_text).strip():
            return GrokAPIError(
                f"{action}: submit is disabled because the prompt editor is "
                f"EMPTY — the prompt never got typed in (this is NOT a "
                f"throttle). Usually a Grok UI change breaking the prompt-fill "
                f"(e.g. the 2026-08 Image 2.0 redesign). Fix/retry the call — "
                f"do NOT wait out a 24h throttle. Probe: "
                f"submit_aria={submit_state.get('submit_aria')!r}, "
                f"submit_text={submit_state.get('submit_text')!r}."
            )

        # Silently disabled — no banner / dialog text recognised. Most
        # common cause as of 2026-06 is Grok's hourly anti-abuse
        # throttle, which disables the submit button without rendering
        # any banner. Retrying during cooldown ESCALATES to a multi-hour
        # Turnstile hard-flag, so we MUST type this as RateLimit even
        # though the signal is ambiguous (could theoretically be
        # preflight content-mod or account flag). The diagnostic dump
        # below lets a maintainer extend the keyword pools when a
        # genuine non-throttle case surfaces.
        return GrokRateLimitError(
            f"{action}: submit button became disabled with no visible "
            f"banner or dialog text. Almost certainly server-side "
            f"hourly anti-abuse throttle (Grok silently disables submit "
            f"instead of rendering a banner). DO NOT retry — retry "
            f"during cooldown escalates the throttle to a multi-hour "
            f"hard-flag. Stop workers and wait 1+ hour. Probe state: "
            f"submit_aria={submit_state.get('submit_aria')!r}, "
            f"submit_text={submit_state.get('submit_text')!r}, "
            f"rejected_candidates="
            f"{submit_state.get('rejected_candidates')!r}, "
            f"banners={banners!r}, "
            f"candidate_messages={candidate_messages!r}.\n\n"
            f"If you actually saw a banner (rate-limit / quota / wait) "
            f"in the browser, run from the connector repo:\n"
            f"    python -m scripts.dump_grok_banner\n"
            f"and forward workbench/grok_banner_dump.txt to the "
            f"maintainer so the next release can recognise that "
            f"wording explicitly."
        )

    async def _probe_submit_state(self) -> dict:
        """Snapshot the Imagine composer's submit button + nearby banners.

        Used by ``create_image``'s scroll loop to distinguish "Grok is
        rate-limiting but submit still works" (worth backing off) from
        "Grok server-side disabled the submit button" (no new jobs ever
        coming — fail fast).

        Strict-only matcher: the button's aria-label OR innerText must
        be one of {submit, 提交, send, 发送} (case-insensitive, exact).
        ``generate`` / ``生成`` are explicitly NOT matched — those label
        mode-toggle buttons (e.g. 生成视频 = switch-to-video-mode toggle)
        which have independent disabled state from the actual submit
        action. v0.19.16 used a loose regex and got false-matched onto
        the mode toggle, missing the real submit button. If strict
        matching finds nothing, ``submit_found=False`` is returned — the
        caller's backoff path then runs as before (safer than guessing).

        Returns dict with keys:
          - ``submit_found`` (bool)
          - ``submit_disabled`` (bool | None) — None if no candidate found
          - ``submit_aria`` / ``submit_text`` — for diagnostics
          - ``banners`` (list[str]) — visible alert/toast/banner text
          - ``rejected_candidates`` (list) — visible non-submit buttons
            whose label fell into the looser pool, for diagnostics if
            Grok renames the submit button.
        """
        raw = await self._tab.evaluate(
            r"""
            (() => {
                // Strict actual-submit-action names (case-insensitive
                // exact match on aria-label OR innerText). NEVER match
                // "generate"/"生成" — those are mode toggles
                // (e.g. 生成视频 = "switch to video-gen mode"), not the
                // composer's submit action.
                const STRICT = new Set(['submit', '提交', 'send', '发送']);
                const norm = s => (s || '').trim().toLowerCase();
                const buttons = Array.from(document.querySelectorAll('button'));
                const visible = buttons.filter(b => {
                    const r = b.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });
                const isSubmit = b => STRICT.has(norm(b.getAttribute('aria-label')))
                                   || STRICT.has(norm(b.innerText));
                const submit = visible.find(isSubmit) || null;
                // Diagnostic: list visible buttons whose label MIGHT have
                // been a submit candidate under a looser matcher, so we
                // can spot Grok UI renames (e.g. 提交 → 发送提交).
                const looseRe = /submit|提交|send|发送|generate|生成/i;
                const rejected_candidates = visible
                    .filter(b => b !== submit)
                    .filter(b => {
                        const al = b.getAttribute('aria-label') || '';
                        const tx = b.innerText || '';
                        return looseRe.test(al + ' ' + tx);
                    })
                    .map(b => ({
                        aria: (b.getAttribute('aria-label') || '').trim(),
                        text: (b.innerText || '').trim().slice(0, 30),
                        disabled: !!b.disabled,
                    }))
                    .slice(0, 5);

                // Nearby banner / toast / alert text. Grok shows
                // rate-limit / quota messages here. Wide selector net —
                // we can't predict which class/role Grok uses for each
                // type of message, so try every plausible attachment.
                const BANNER_SELECTORS = [
                    '[role="alert"]', '[role="status"]', '[role="tooltip"]',
                    '[role="dialog"]', '[role="banner"]',
                    '[class*="toast" i]', '[class*="banner" i]',
                    '[class*="notification" i]', '[class*="error" i]',
                    '[class*="alert" i]', '[class*="message" i]',
                    '[class*="popover" i]', '[class*="warning" i]',
                    '[class*="hint" i]', '[class*="dialog" i]',
                    '[class*="tooltip" i]',
                ];
                const banners = Array.from(document.querySelectorAll(
                    BANNER_SELECTORS.join(', ')
                ))
                .filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                })
                .map(el => (el.innerText || '').trim())
                .filter(t => t && t.length > 0 && t.length < 300)
                .slice(0, 8);

                // Last-resort wide net: ANY visible text node containing
                // a rate-limit / quota / wait keyword. Catches the case
                // where Grok shows the message via a plain <div> with no
                // semantic class. The match keys here MUST be a strict
                // superset of what the Python side then classifies on,
                // so we never silently miss text the classifier would
                // recognize. Surfaced into GrokAPIError when fail-fast
                // triggers — caller (or maintainer) can read what Grok
                // actually said without separate instrumentation.
                const KEYWORDS = [
                    'rate', 'limit', 'quota', 'try again', 'too many',
                    'wait', 'throttle', 'exhaust', 'exceed', 'retry',
                    'reach', 'maximum', 'upgrade', 'subscription',
                    '稍后', '稍候', '请等', '请稍', '频率', '频次',
                    '限制', '限次', '上限', '已达', '太多', '超出',
                    '用完', '用尽', '配额', '额度', '分钟', '小时',
                    'minute', 'minutes', 'hour', 'hours', 'second',
                ];
                const kw_re = new RegExp(
                    KEYWORDS.map(k =>
                        k.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
                    ).join('|'),
                    'i'
                );
                const candidate_messages = [];
                try {
                    const walker = document.createTreeWalker(
                        document.body,
                        NodeFilter.SHOW_TEXT,
                        null
                    );
                    let n;
                    let count = 0;
                    while ((n = walker.nextNode()) && count < 12) {
                        const t = (n.textContent || '').trim();
                        if (t.length < 4 || t.length > 220) continue;
                        if (!kw_re.test(t)) continue;
                        const parent = n.parentElement;
                        if (!parent) continue;
                        const r = parent.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        candidate_messages.push({
                            text: t.slice(0, 200),
                            tag: parent.tagName,
                            cls: (parent.className || '').toString().slice(0, 60),
                            role: parent.getAttribute('role') || '',
                        });
                        count++;
                    }
                } catch (e) { /* ignore walker errors */ }

                return JSON.stringify({
                    submit_found: !!submit,
                    submit_disabled: submit ? !!submit.disabled : null,
                    submit_aria: submit
                        ? (submit.getAttribute('aria-label') || '').trim()
                        : null,
                    submit_text: submit
                        ? (submit.innerText || '').trim().slice(0, 40)
                        : null,
                    rejected_candidates,
                    banners,
                    candidate_messages,
                });
            })()
            """
        )
        try:
            return json.loads(raw) if isinstance(raw, str) else {}
        except (TypeError, ValueError):
            return {}

    async def _verify_aspect_ratio(self, images, *, requested: str) -> None:
        """Compare returned image dims to the requested aspect ratio.

        Probes the first non-moderated image via in-browser ``Image()``
        loader (no extra fetch — uses Grok's CDN cache), parses the
        requested label (e.g. ``"9:16"``, ``"2:3"``, ``"portrait"``),
        and emits a ``logger.warning`` when the actual ratio diverges
        from requested by more than 5%. No-op on missing images or
        unparsable label.
        """
        # Parse requested ratio into a float (w/h).
        ratio_aliases = {
            "portrait": 2 / 3,
            "landscape": 3 / 2,
            "square": 1.0,
        }
        if requested in ratio_aliases:
            target_ratio = ratio_aliases[requested]
        elif ":" in (requested or ""):
            try:
                w, h = requested.split(":")
                target_ratio = float(w) / float(h)
            except (ValueError, ZeroDivisionError):
                return
        else:
            return  # Unknown / unparsable

        first_url = None
        for img in images:
            if hasattr(img, "moderated") and getattr(img, "moderated", False):
                continue
            if isinstance(img, dict) and img.get("moderated"):
                continue
            url = (
                getattr(img, "image_url", None)
                if hasattr(img, "image_url")
                else img.get("image_url")
                if isinstance(img, dict)
                else None
            )
            if url:
                first_url = url
                break
        if not first_url:
            return

        dims_raw = await self._tab.evaluate(
            r"""
            (async (url) => {
                return new Promise((resolve) => {
                    const img = new Image();
                    img.onload = () => resolve(JSON.stringify({
                        w: img.naturalWidth, h: img.naturalHeight,
                    }));
                    img.onerror = () => resolve(JSON.stringify({}));
                    img.src = url;
                    setTimeout(() => resolve(JSON.stringify({})), 6000);
                })
            })(__URL__)
            """.replace("__URL__", json.dumps(first_url)),
            await_promise=True,
        )
        try:
            dims = json.loads(dims_raw) if isinstance(dims_raw, str) else {}
        except Exception:
            dims = {}
        w, h = dims.get("w"), dims.get("h")
        if not w or not h:
            return
        actual_ratio = w / h
        # 5% tolerance — covers Grok's slight per-pixel rounding without
        # masking real orientation flips (1.49 vs 0.67 is >100% off).
        if abs(actual_ratio - target_ratio) / target_ratio > 0.05:
            actual_orient = (
                "landscape" if actual_ratio > 1 else "portrait" if actual_ratio < 1 else "square"
            )
            req_orient = (
                "landscape" if target_ratio > 1 else "portrait" if target_ratio < 1 else "square"
            )
            logger.warning(
                "[create_image] aspect_ratio mismatch: requested %r "
                "(target ratio=%.3f, %s) but received %dx%d (actual "
                "ratio=%.3f, %s). Common causes: "
                "(1) the aspect-ratio UI button silently failed (check "
                "for earlier '宽高比 not found' warnings); "
                "(2) Grok backend overrode the request (visual-layout-"
                "driven for multi-actor / horizontal-composition prompts). "
                "If (2), Grok may not honor aspect_ratio for this prompt; "
                "rephrase or accept the override. Connector did pass the "
                "requested value via UI; check connector logs above to "
                "confirm UI step succeeded.",
                requested,
                target_ratio,
                req_orient,
                w,
                h,
                actual_ratio,
                actual_orient,
            )

    async def _create_video_from_text(
        self,
        prompt: str,
        aspect_ratio: str = "portrait",
        duration: int = 10,
        resolution: str = "720p",
        audio: bool | None = None,
        timeout: int = 300,
        wait_for_video: bool = True,
    ) -> VideoGenerationResult:
        """
        Generate video from text prompt (txt2vid).

        This navigates to grok.com/imagine with Video mode (default),
        enters the prompt, and waits for the video to finish generating.

        Note: txt2vid creates a SINGLE video post, not a gallery.
        The URL redirects quickly but video takes ~25-30 seconds to render.

        Args:
            prompt: Text description of the video to generate
            aspect_ratio: A Grok menu value ("2:3", "16:9", …) or an alias
                ("portrait" / "landscape" / "square" / "auto")
            duration: Seconds — Grok's menu offers 6 / 10 / 15 (2026-09)
            resolution: "480p" / "720p" / "1080p" (2026-09)
            audio: True/False for the Video audio toggle; None leaves Grok's
                (sticky) current choice alone
            timeout: Max seconds to wait for video generation (default 300).
                    While txt2vid is usually fast (~30s), we use a generous timeout
                    to handle network delays and server-side queueing.
            wait_for_video: DEPRECATED (v0.21.6) — Grok streams the video
                           inline, so the call always waits for the stream;
                           passing False only logs a warning.

        Returns:
            VideoGenerationResult with video_id (the post ID from redirect URL)

        Raises:
            GrokAPIError: If generation fails or times out

        Example:
            >>> result = await client._create_video_from_text("a cat playing with yarn")
            >>> result.video_id  # Generated video post UUID
            >>> result.web_url   # URL to view the video
        """
        import asyncio
        import re

        d = self._ui_delay

        # Navigate to imagine page (default is Video mode)
        await self._tab.get(f"{self.BASE_URL}/imagine")
        await asyncio.sleep(3 * d)

        # Step 1: Video mode + options. Grok's 2026-09 composer REMEMBERS the
        # last choice, so mode / duration / resolution / aspect / audio are all
        # applied and read back through the shared helpers (composer_menu) —
        # the legacy 模型选择 popper walk silently no-op'd on this composer.
        from .actions.imagine_input import set_mode, set_video_options

        await set_mode(self._tab, "video", delay=d)
        await asyncio.sleep(0.5 * d)
        await set_video_options(
            self._tab,
            resolution=resolution,
            duration=duration,
            aspect_ratio=aspect_ratio,
            audio=audio,
            delay=d,
        )

        # Step 2: Fill the prompt — shared robust fill (verifies the text stuck
        # and works on a backgrounded tab / extension transport).
        await self._fill_prompt_robust(prompt)
        await asyncio.sleep(1 * d)

        if not wait_for_video:
            # Say it instead of ignoring it: the 2026-09 composer streams the
            # video inline, and the stream is the only place the video_id
            # appears, so there is nothing to return early with.
            logger.warning(
                "create_video (txt2vid): wait_for_video=False no longer returns early — "
                "Grok streams the video inline, so the call must read the stream to get a "
                "video_id. Waiting for the render; use wait_for_video_completion() on an "
                "in-progress result if you need to hand off."
            )

        # Step 3: Submit and CAPTURE THE STREAM. Grok streams the video inline as
        # NDJSON (same shape every other path parses), so the verdict —
        # moderated / progress / isRootUserUploaded — is real data here too; the
        # old code hardcoded moderated=False. Do NOT poll ``self._tab.target.url``
        # for the redirect: adb's cached target metadata doesn't update over the
        # extension bridge, so that wait timed out while the video generated fine
        # (live ``location.href`` is the fallback below).
        from ._internal import parse_video_ndjson_response
        from .actions.network_monitor import CDPMonitor

        async with CDPMonitor(self._tab, "/app-chat/conversations/", method="POST") as monitor:
            clicked = await self._tab.evaluate(
                "((() => {"
                "  const b = [...document.querySelectorAll('button')].find(x => {"
                "    const r = x.getBoundingClientRect();"
                "    if (!(r.width > 0 && r.height > 0)) return false;"
                "    const al = (x.getAttribute('aria-label') || '').trim();"
                "    return al === '提交' || al === 'Submit' || x.getAttribute('type') === 'submit';"
                "  });"
                "  if (!b) return 'no-submit';"
                "  if (b.disabled || b.getAttribute('aria-disabled') === 'true') return 'disabled';"
                "  const r = b.getBoundingClientRect();"
                "  const o = {bubbles: true, cancelable: true, clientX: r.x + r.width / 2,"
                "             clientY: r.y + r.height / 2, pointerType: 'mouse', button: 0,"
                "             pointerId: 1, isPrimary: true};"
                "  b.dispatchEvent(new PointerEvent('pointerdown', o));"
                "  b.dispatchEvent(new MouseEvent('mousedown', o));"
                "  b.dispatchEvent(new PointerEvent('pointerup', o));"
                "  b.dispatchEvent(new MouseEvent('mouseup', o));"
                "  b.dispatchEvent(new MouseEvent('click', o));"
                "  return 'clicked';"
                "})())"
            )
            if clicked == "no-submit":
                raise GrokAPIError("Could not find 提交/Submit submit button", retryable=False)
            if clicked == "disabled":
                raise GrokAPIError(
                    "txt2vid: the Submit button is disabled — the prompt didn't land "
                    "or Grok is still mounting the composer.",
                    retryable=True,
                )
            if not await monitor.wait_for_request(timeout=20):
                raise GrokAPIError(
                    "txt2vid: clicked Submit but no POST /app-chat/conversations/* "
                    "fired within 20s (composer not ready, or Grok silently "
                    "disabled submit — rate limit).",
                    retryable=True,
                )
            await monitor.wait_for_body(timeout=timeout)

        gen_result = parse_video_ndjson_response(
            monitor.body, parent_post_id="", statsig_id=monitor.statsig_id
        )
        # Rate-limit / quota reclassification (raises on a throttle banner).
        gen_result = await self._reclassify_or_return(gen_result)
        gen_result.mode = "text"

        # Resolve the DURABLE post. Grok's stream sometimes carries a
        # per-stream videoId that never persists; the page it lands on is
        # authoritative, so fall back to live location.href when the streamed
        # id doesn't resolve.
        durable_id = gen_result.video_id
        if durable_id:
            try:
                await self.get_post_details(durable_id)
            except GrokNotFoundError:
                durable_id = None
            except Exception:
                pass
        if not durable_id:
            url = await self._tab.evaluate("location.href")
            match = re.search(r"/imagine/post/([a-f0-9-]{36})", str(url or ""))
            if match:
                durable_id = match.group(1)
        if durable_id:
            gen_result.video_id = durable_id
        # txt2vid has no image source; the video post IS the top-level post.
        gen_result.source_post_id = gen_result.video_id
        gen_result.parent_post_id = gen_result.video_id
        return gen_result

    async def _attach_reference_mention(self, name: str, *, delay: float = 1.0) -> bool:
        """Attach one saved reference to the composer via the ``@`` popup.

        Types ``@`` + the reference name into the ProseMirror editor, waits
        for the mention popup, and clicks the item whose text matches
        ``name`` — creating the mention node that the composer serializes
        into ``mediaGenInput.referenceToVideo.mediaReferences``.

        Returns True if the mention was inserted (verified by the name
        appearing in the editor text), False otherwise.
        """
        import asyncio

        from ai_dev_browser import cdp

        # Focus the editor and type "@" then the name (filters the popup).
        # insert_text sends an InputEvent ProseMirror honors; a raw
        # key-char dispatch does not update its internal model.
        await self._tab.evaluate(
            '(document.querySelector(".tiptap.ProseMirror") || '
            "document.querySelector('[contenteditable=\"true\"]')).focus()",
            await_promise=False,
        )
        await asyncio.sleep(0.2 * delay)
        await self._tab.send(cdp.input_.insert_text(text="@"))
        await asyncio.sleep(0.4 * delay)
        await self._tab.send(cdp.input_.insert_text(text=name))
        await asyncio.sleep(0.6 * delay)

        # Click the popup item matching the name. Scope to the composer
        # region (x > 300) so we never hit the left-rail nav / account row.
        import json as _json

        click_js = (
            "((nm)=>{const vis=el=>{const r=el.getBoundingClientRect();"
            " return r.width>2&&r.height>2&&r.x>300;};"
            " const items=[...document.querySelectorAll('button,[role=option],[role=menuitem],li')].filter(vis);"
            " let it=items.find(e=>(e.textContent||'').trim()===nm);"
            " if(!it)it=items.find(e=>(e.textContent||'').trim().includes(nm)&&(e.textContent||'').trim().length<nm.length+8);"
            " if(!it)return false; it.click(); return true;})(__NAME__)"
        ).replace("__NAME__", _json.dumps(name))
        did_click = False
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < 4:
            if await self._tab.evaluate(click_js, await_promise=False):
                did_click = True
                await asyncio.sleep(0.4 * delay)
                break
            await asyncio.sleep(0.3)
        if not did_click:
            # Never found a popup item — DON'T trust the editor text here: the
            # raw "@name" we typed would still be present as plain text (not a
            # mention node → no mediaReferences). Report failure so the caller
            # raises instead of silently submitting a reference-less gen.
            return False

        # Confirm the mention rendered into the editor.
        editor_text = await self._tab.evaluate(
            "((ed)=>ed?ed.innerText:'')"
            "(document.querySelector('.tiptap.ProseMirror')||document.querySelector('[contenteditable=\"true\"]'))",
            await_promise=False,
        )
        return bool(editor_text and name in str(editor_text))

    async def _create_video_from_reference(
        self,
        reference_ids: list[str],
        prompt: str = "",
        duration: int = 6,
        resolution: str = "720p",
        audio: bool | None = None,
        timeout: int = 600,
    ) -> VideoGenerationResult:
        """Generate a video conditioned on saved reference(s) — the
        ``create_video({"images": ["ref:<id>"], ...})`` path.

        Grok consumes references ONLY in video generation: attaching a saved
        reference forces ``mediaGenInput.referenceToVideo`` (there is no
        reference→image gen). This drives the composer's ``@``-mention popup
        (the reference travels as an ``@<refId>`` mention → ``mediaReferences``
        array), then captures the streamed ``/app-chat/conversations/new``
        NDJSON via CDPMonitor + ``parse_video_ndjson_response`` (reference gen
        streams inline — it does NOT redirect to ``/imagine/post/{id}`` like
        txt2vid). Aspect ratio follows the composer default (2:3) — references
        are portrait-first.
        """
        import asyncio
        import re

        from .actions.imagine_input import click_submit, set_mode, set_prompt, set_video_options

        # Resolve ref ids -> names (the @-popup lists references by name).
        # Fail fast before any UI setup if an id is unknown.
        refs = await self.list_references(limit=100)
        name_by_id = {r.get("reference_id"): r.get("name") for r in refs if r.get("reference_id")}
        missing = [rid for rid in reference_ids if rid not in name_by_id]
        if missing:
            raise GrokAPIError(
                "create_video: reference id(s) not found: "
                f"{missing}. Create one with create_reference() (from an "
                "in-Grok image), or list existing ids with list_references()."
            )

        d = self._ui_delay
        await self._tab.get(f"{self.BASE_URL}/imagine")
        if not await self._wait_for_selector(".tiptap.ProseMirror", timeout=30):
            raise GrokAPIError(
                "Prompt editor (ProseMirror) did not mount within 30s "
                "(Grok /imagine hydration slow or page structure changed)."
            )
        await asyncio.sleep(1.5 * d)

        # Ensure Video mode. References force video anyway, but setting it
        # explicitly surfaces the duration/resolution pills.
        import contextlib

        with contextlib.suppress(Exception):  # mode segmented-control label churn
            await set_mode(self._tab, "Video", delay=d)
        await asyncio.sleep(0.5 * d)
        # 2026-09 composer: duration / resolution / audio are sticky controls —
        # apply and read back through the shared helper (see composer_menu).
        await set_video_options(
            self._tab, resolution=resolution, duration=duration, audio=audio, delay=d
        )

        if prompt:
            await set_prompt(self._tab, prompt, delay=d)
            await asyncio.sleep(0.3 * d)

        # Attach each reference via the @-mention popup.
        for rid in reference_ids:
            ok = await self._attach_reference_mention(name_by_id[rid], delay=d)
            if not ok:
                raise GrokAPIError(
                    f"create_video: could not attach reference @{name_by_id[rid]} "
                    f"({rid}) via the composer @-menu. The reference may still "
                    "be indexing (retry in a few seconds) or its name may be "
                    "ambiguous — rename it via the References panel."
                )

        await asyncio.sleep(0.4 * d)

        # Submit and capture the streamed NDJSON from conversations/new.
        # referenceToVideo does NOT redirect to /imagine/post/{id} like
        # txt2vid — it streams inline (enableImageStreaming / side-by-side).
        # Reuse the proven CDPMonitor + parser the upload2vid path uses;
        # fall back to post-page nav recovery if the SPA aborts the XHR.
        from .actions.network_monitor import CDPMonitor

        post_re = re.compile(r"/imagine/post/([0-9a-f-]{36})")
        async with CDPMonitor(self._tab, "/app-chat/conversations/new") as monitor:
            await click_submit(self._tab, delay=d)
            if not await monitor.wait_for_request(timeout=8):
                raise GrokAPIError(
                    "Submit did not trigger reference-video generation — the "
                    "@-mention may not have registered or the composer rejected "
                    "the submit (prompt/reference moderated)."
                )
            body = None
            nav_video_id = None
            start_time = asyncio.get_event_loop().time()
            while asyncio.get_event_loop().time() - start_time < timeout:
                if monitor.body is not None:
                    body = monitor.body
                    break
                if monitor.failed_reason is not None:
                    raise GrokAPIError(
                        "Reference-video request failed at transport level "
                        f"(CDP: {monitor.failed_reason}) — often Grok anti-abuse "
                        "rate limiting; retry shortly."
                    )
                if nav_video_id is None:
                    try:
                        cur = await asyncio.wait_for(
                            self._tab.evaluate(
                                "window.location.href", await_promise=False, return_by_value=True
                            ),
                            timeout=2.0,
                        )
                    except Exception:  # noqa: BLE001 — transient CDP read
                        cur = ""
                    m = post_re.search(cur) if isinstance(cur, str) else None
                    if m:
                        nav_video_id = m.group(1)
                await asyncio.sleep(1.0)

        if body is not None:
            result = parse_video_ndjson_response(
                body, parent_post_id="", statsig_id=monitor.statsig_id
            )
        elif nav_video_id:
            # SPA aborted the XHR before the body landed — recover via REST.
            try:
                details = await asyncio.wait_for(self.get_post_details(nav_video_id), timeout=15.0)
                raw = details.raw_data.get("post", details.raw_data) if details.raw_data else {}
                result = VideoGenerationResult(
                    video_id=nav_video_id,
                    source_post_id=raw.get("originalPostId") or nav_video_id,
                    parent_post_id=raw.get("originalPostId") or nav_video_id,
                    moderated=False,
                    progress=100,
                    mode="reference",
                    statsig_id=monitor.statsig_id,
                )
            except Exception as e:  # noqa: BLE001
                raise GrokAPIError(
                    f"Reference-video created (id={nav_video_id}) but NDJSON body "
                    f"missing and REST recovery failed: {e}."
                ) from e
        else:
            raise GrokAPIError(
                "Timed out waiting for reference-video response (no NDJSON body "
                "and no post-page navigation). The reference mention may not have "
                "registered, or the prompt/reference was moderated."
            )

        result.mode = "reference"
        return await self._reclassify_or_return(result)

    # =========================================================================
    # Unified Video Generation API (dict-based, SSOT from schema.py)
    # =========================================================================

    async def create_video(self, params: dict, *, _internal: bool = False) -> VideoGenerationResult:
        """Use when: generating video from a text prompt (txt2vid).

        v0.20: prefer the role-explicit methods for the non-text modes —
          * image -> video        -> :meth:`animate` (frame=)
          * saved Reference       -> :meth:`reference_video` (references=)
          * continue a video      -> :meth:`extend_video` (video_id=)
        Passing ``images=`` here still works (mode auto-detected below) but is
        deprecated (removed v0.21) and warns. See docs/API_v0.20_redesign.md.

        Returns a VideoGenerationResult — branch on ``moderation_kind``
        (``"uploaded_source"`` = hard stop for that source, ``"standard"`` =
        retryable) instead of combining flags or calling
        :meth:`check_video_moderated`; add ``verify_final=True`` to fold in the
        post-render verdict. ``duration`` / ``resolution`` / ``audio`` apply on
        every path (Grok's composer remembers the last choice, so they are set
        every call); ``last_frame`` is img2vid-only.

        Mode is auto-detected from params:
        - No images → txt2vid
        - images with 'post:<uuid>' → img2vid (navigate to post, generate video)
        - images with file paths → upload2vid (upload + generate from Imagine homepage)

        Args:
            params: Dict with keys from VIDEO_KEYS (see grok_web.schema).
                The per-key descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT) — edit there.

                <SCHEMA_ARGS>

        Returns:
            VideoGenerationResult with video_id and metadata.
            - result.moderated reflects only the immediate NDJSON verdict
              unless verify_final=True was passed (see below).
            - result.image_file_ids lists the fileMetadataIds of any
              uploaded images; reuse as ['file:<id>', ...] to retry
              generation without re-uploading.

        Moderation (two stages):
            Grok moderates in two passes. The immediate pass checks the
            prompt and reference images; its verdict populates
            result.moderated. The second pass runs AFTER the video
            actually renders — a video can pass the immediate pass and
            still be replaced with a hidden-content placeholder.

            Recommended: pass ``verify_final=True`` whenever you care
            about the final verdict (most callers). An empirical 5x5
            A/B run over borderline content saw the second-stage verdict
            flip moderated=False -> True on 20% of passes; relying on
            the immediate field alone silently accepts those.

            Alternative: call ``client.check_video_moderated(video_id)``
            yourself at whatever point in the flow you need it.

        Transport-drop retries (upload2vid with borderline content):
            When Grok's anti-abuse engages (typically after a prior
            raised moderation error on the same client), the server may
            drop subsequent /app-chat/conversations/new XHRs at the
            transport layer. The connector surfaces this as::

                GrokAPIError("NDJSON body missing and REST recovery
                              failed: ...")

            This is a Grok-side rate limit, not a bug in your code.
            Empirically it fires on roughly half of second attempts
            during degraded periods. Retry the call (fresh client often
            helps, or wait a minute); all defensive timeouts are
            bounded so you get a clear error within ~30s rather than a
            hang.

        Failure:
            * Grok answered in chat mode instead of generating →
              :class:`GrokModerationError` (retryable=False for that source in
              that profile).
            * Throttle banner → :class:`GrokRateLimitError` (retryable=True after
              a global backoff); quota banner → :class:`GrokQuotaExceededError`
              (retryable=False until the reset).
            * Transport drop under anti-abuse (see above) → GrokAPIError
              (retryable=True).
            * Composer option not offered → GrokAPIError (retryable=False).

        Examples:
            # txt2vid
            await client.create_video({"prompt": "a cat dancing"})

            # img2vid from existing post
            await client.create_video({
                "images": ["post:8ddd91f6-..."],
                "prompt": "slow orbit around @1",
            })

            # reference-conditioned video: keep a saved character consistent
            # (mint once with create_reference, then reuse the ref id). Grok
            # consumes references ONLY in video gen — there is no ref→image.
            ref = await client.create_reference({
                "images": ["post:<hero_image_id>"],
                "title": "Hero",
            })
            vid = await client.create_video({
                "images": [f"ref:{ref['reference_id']}"],
                "prompt": "the hero waves hello in a sunny park",
                "duration": "6s",
            })

            # upload2vid with multiple images
            await client.create_video({
                "images": ["./frame1.jpg", "./frame2.jpg"],
                "prompt": "@1 is the main character, zoom into @2",
                "resolution": "720p",
                "duration": "10s",
            })

            # video-extend: generate a continuation of an existing video
            ext = await client.create_video({
                "images": ["video:<video-uuid>"],
                "duration": "6s",
            })
            # ext.video_id is the new continuation; the source video's id
            # is recoverable via
            #   details = await client.get_post_details(post_parent_id)
            #   details.parent_of(ext.video_id)

            # Retry loop that survives both moderation stages
            refs = None
            for _ in range(5):
                params = {"images": refs or ["./a.jpg", "./b.jpg"],
                          "prompt": "zoom @1 @2",
                          "verify_final": True}
                r = await client.create_video(params)
                if not r.moderated:
                    break
                # Reuse uploaded files on the next attempt (no re-upload).
                refs = [f"file:{fid}" for fid in r.image_file_ids]
        """
        from .schema import VIDEO_KEYS, validate_params

        p = validate_params(params, VIDEO_KEYS)

        images = p.get("images", [])
        # v0.20 orthogonal API: create_video is txt2vid. The `images=` slot
        # multiplexed four different operations by string prefix; each now
        # has a single-purpose method. The overload still routes below but
        # warns. Suppressed when animate/reference_video delegate here.
        if images and not _internal:
            import warnings

            warnings.warn(
                "create_video(images=...) is deprecated (removed in v0.21): "
                "use animate({'frame': <id-or-path>, 'prompt': ...}) for "
                "image->video, reference_video({'references': [<id>], ...}) for "
                "a saved Reference, or extend_video({'video_id': <id>}) to "
                "continue a video. create_video is now txt2vid only. "
                "See docs/API_v0.20_redesign.md.",
                DeprecationWarning,
                stacklevel=2,
            )
        prompt = p.get("prompt", "")
        # Video gen defaults to 600s (not the shared schema default of 300).
        # img2vid under NSFW/queue pressure regularly hits progress<100 at
        # 300s, which returned a confusing partial result; 600 absorbs
        # those naturally. Callers that need shorter can still pass
        # ``timeout``; callers still hitting timeouts can use
        # ``wait_for_video_completion({'video_id': ..., 'timeout': ...})`` on
        # the returned ``in_progress`` result to resume without re-submitting.
        timeout = p.get("timeout", 600)

        # Normalize duration to int
        duration = p.get("duration", "10s")
        if isinstance(duration, str):
            duration = int(duration.replace("s", ""))

        resolution = p.get("resolution", "720p")
        audio = p.get("audio", True)
        last_frame = p.get("last_frame")
        preset = p.get("preset", "normal")
        wait_for_video = p.get("wait_for_video", True)
        verify_final = p.get("verify_final", False)
        preserve_fav = p.get("preserve_source_favorite_state", False)

        # aspect_ratio: default "2:3" for txt2vid, None for upload2vid
        # (Grok UI hides aspect ratio dropdown for multi-image uploads)
        if "aspect_ratio" in params:
            aspect_ratio = p["aspect_ratio"]
        else:
            aspect_ratio = "2:3" if not images else None

        if not images:
            # txt2vid — text prompt only
            result = await self._create_video_from_text(
                prompt=prompt,
                aspect_ratio=aspect_ratio,
                duration=duration,
                resolution=resolution,
                audio=audio,
                timeout=timeout,
                wait_for_video=wait_for_video,
            )
        else:
            # Classify image sources
            from .prompt_parser import classify_image_source

            sources = [classify_image_source(img) for img in images]
            types = {s[0] for s in sources}

            if len(types) > 1:
                raise ValueError(
                    "Cannot mix source types in images list — use only one of: "
                    "'post:<uuid>', 'file:<uuid>' (previously uploaded), or local paths."
                )

            kind = next(iter(types))

            if kind == "post":
                # img2vid — use first post source. Explicit
                # select_post + generate_video_from_current composition:
                # select guarantees Grok shows post_id (correcting any
                # SPA redirect to a descendant), then we generate from
                # the currently-selected view. Keeping the wrapper shape
                # matches the rest of the dict API while the underlying
                # primitives stay independently usable.
                post_id = sources[0][1]
                was_favorited = None
                if preserve_fav:
                    was_favorited = await self._get_favorited_state(post_id)
                elif not self._favorite_pollution_hinted:
                    logger.info(
                        "[create_video] Grok auto-favorites the source post "
                        "on each UI-driven img2vid call, which accumulates "
                        "duplicate entries in the user's favorites tab. "
                        "Pass preserve_source_favorite_state=True to have "
                        "the connector snapshot-and-revert the state (only "
                        "when the source was unambiguously not favorited "
                        "pre-call — safe default). Hint fires once per client."
                    )
                    self._favorite_pollution_hinted = True
                await self.select_post({"post_id": post_id})
                if "aspect_ratio" in params:
                    # Say it rather than dropping it: img2vid has no aspect
                    # control (the post page's is an IMAGE edit), so the output
                    # follows the source frame.
                    logger.warning(
                        "create_video (img2vid): aspect_ratio is not applied — this "
                        "composer has no aspect control and the video follows the "
                        "source frame's aspect. Crop/re-frame the source image first, "
                        "or use txt2vid where the composer does offer it."
                    )
                result = await self.generate_video_from_current(
                    source_post_id=post_id,
                    preset=preset,
                    timeout=timeout,
                    adjustment_prompt=prompt if prompt else None,
                    duration=duration,
                    resolution=resolution,
                    audio=audio,
                    last_frame=last_frame,
                )
                if preserve_fav and was_favorited is False:
                    try:
                        await self.unfavorite_post(post_id)
                    except Exception as _e:
                        logger.warning(
                            f"[create_video] could not restore favorite state for {post_id}: {_e}"
                        )
            elif kind == "video":
                # video-extend — generate a continuation from an existing
                # Grok video post. UI flow: navigate to the video page,
                # click 扩展, optionally enter filmstrip mode to select a
                # seed frame, then click 生成视频.
                # Only the first 'video:' ref is used (Grok extends one
                # video at a time).
                if len(sources) > 1:
                    logger.warning(
                        "create_video({'images': ['video:...', 'video:...']}) "
                        "only extends the first video; additional refs ignored."
                    )
                src_vid = sources[0][1]
                # Pass through the original duration string (extend_video
                # expects '6s'/'10s', not the int we normalized earlier).
                orig_duration = params.get("duration")
                extend_res = await self.extend_video(
                    {
                        "video_id": src_vid,
                        "seed_start": p.get("seed_start"),
                        "duration": orig_duration,
                        "prompt": prompt if prompt else None,
                        "timeout": timeout,
                        "preserve_source_favorite_state": preserve_fav,
                    }
                )
                # extend_video returns VideoExtendResult; adapt its fields
                # so callers receive a normal VideoGenerationResult. Seed
                # bookkeeping stays on the VideoExtendResult — callers who
                # need it should call client.extend_video() directly.
                result = VideoGenerationResult(
                    video_id=extend_res.video_id,
                    # For video-extend via dict API, the source post is
                    # the video we extended from (same as parent_post_id).
                    source_post_id=extend_res.source_video_id,
                    parent_post_id=extend_res.parent_post_id,
                    moderated=extend_res.moderated,
                    is_root_user_uploaded=extend_res.is_root_user_uploaded,
                    progress=extend_res.progress,
                    mode=extend_res.mode,
                    model_name=extend_res.model_name,
                    conversation_id=extend_res.conversation_id,
                    statsig_id=extend_res.statsig_id,
                )
            elif kind == "reference":
                # reference-conditioned video — keep a saved character/subject
                # (from create_reference) consistent. Grok consumes references
                # ONLY in video generation (there is no reference→image path):
                # attaching a reference forces mediaGenInput.referenceToVideo.
                reference_ids = [s[1] for s in sources]
                result = await self._create_video_from_reference(
                    reference_ids=reference_ids,
                    prompt=prompt,
                    duration=duration,
                    resolution=resolution,
                    audio=audio,
                    timeout=timeout,
                )
            elif kind == "upload":
                # Previously uploaded file IDs — direct REST path.
                file_ids = [s[1] for s in sources]
                result = await self._create_video_from_file_ids(
                    file_ids=file_ids,
                    prompt=prompt,
                    duration=duration,
                    resolution=resolution,
                    aspect_ratio=aspect_ratio,
                    preset=preset,
                    timeout=timeout,
                )
            else:
                # upload2vid — upload file(s) and generate
                file_paths = [s[1] for s in sources]
                result = await self._create_video_from_upload(
                    image_paths=file_paths,
                    prompt=prompt,
                    timeout=timeout,
                    duration=duration,
                    resolution=resolution,
                    aspect_ratio=aspect_ratio,
                )

        # Optional: confirm post-render moderation verdict via REST. The
        # immediate NDJSON response only reflects prompt/ref moderation; a
        # video can pass that and still be blocked after rendering.
        if verify_final and result.video_id and not result.moderated:
            import asyncio as _asyncio_vf

            logger.info(
                "verify_final: probing /rest/media/post/get for %s (15s cap)",
                result.video_id,
            )
            try:
                # Hard cap at 15s: this is a single REST read, no streaming.
                # If it takes longer than that, Grok is throttling / the
                # video isn't indexed yet / something is wrong — don't let
                # it silently hang the whole create_video() call.
                mod = await _asyncio_vf.wait_for(
                    self.check_video_moderated(result.video_id),
                    timeout=15.0,
                )
                if mod:
                    result.moderated = True
                logger.info(
                    "verify_final: moderated=%s for %s",
                    result.moderated,
                    result.video_id,
                )
            except _asyncio_vf.TimeoutError:
                logger.warning(
                    "verify_final: check_video_moderated(%s) timed out after "
                    "15s — leaving result.moderated=%s. Grok may be rate-"
                    "limiting /rest/media/post/get or the video has not yet "
                    "been indexed.",
                    result.video_id,
                    result.moderated,
                )
            except Exception as e:
                logger.warning(
                    f"verify_final check failed ({e}); leaving result.moderated unchanged"
                )

        # Enrich result with authoritative output duration from Grok's
        # post metadata. Skip when moderated — no durable post exists
        # to look up — or when the underlying path already populated
        # (txt2vid pre-wait can return before the post is indexed, in
        # which case fetch will yield None and we leave it unset).
        if not result.moderated and result.video_id and result.duration_s is None:
            dur_s, _ = await self._fetch_video_duration(result.video_id)
            if dur_s is not None:
                result.duration_s = dur_s

        # is_persisted probe: confirm video_id resolves to a real post.
        # Mainly catches the moderated-NSFW case where Grok's NDJSON
        # streams a videoId that's just a per-stream identifier — no
        # real post is persisted. Without this signal the caller has
        # to discover the bogus id by their own get_post_details call
        # 404'ing. ~150ms cost; best-effort, never hard-fails the result.
        if result.video_id:
            try:
                await self.get_post_details(result.video_id)
                result.is_persisted = True
            except GrokNotFoundError:
                result.is_persisted = False
            except Exception:
                # Network / auth blip — leave None ("unknown"); caller
                # can decide whether to retry the check.
                pass

        return result

    async def generate_video_from_current(
        self,
        source_post_id: str,
        preset: str = "normal",
        timeout: int = 300,
        stable_id: str | None = None,
        adjustment_prompt: str | None = None,
        duration: int = 10,
        resolution: str = "720p",
        audio: bool | None = None,
        last_frame: str | None = None,
        thumbnail_index: int | None = None,
    ) -> VideoGenerationResult:
        """Use when: img2vid from the image post currently selected on the tab.

        Lower-level primitive of :meth:`create_video` (which composes
        ``select_post + generate_video_from_current``). Drives the
        post-page inline 动画 / Animate submenu that Grok added in the
        2026-06 redesign — the legacy 设置 gear + 制作视频 flow no
        longer exists (settings dropdown and 制作视频 button were both
        removed when actions moved out of the "..." menu and into
        inline buttons).

        Submenu routing by ``preset`` + ``adjustment_prompt``:

        * ``preset='spicy'`` → clicks 火辣 (fires immediately; settings
          / prompt args are ignored).
        * ``preset='normal'`` + no prompt + default settings → clicks
          快速动画化 (fast path, no composer step).
        * Otherwise → clicks 添加提示 to open the composer, sets
          duration / resolution / audio via the composer menus, fills
          prompt if given, clicks 生成视频.

        Does NOT navigate. Caller is responsible for selecting the
        source via :meth:`select_post` — ``source_post_id`` is used
        for result metadata and (when ``stable_id`` is set) the
        legacy stable-id injection.

        Args:
            source_post_id: The image post UUID being generated from.
                Surfaced on the result; does not affect the UI walk.
            preset: ``"normal"`` / ``"fun"`` / ``"spicy"``. ``"fun"``
                is treated as ``"normal"`` with a warning — the Fun
                preset menu item was not retained in the 2026-06
                submenu (only Spicy / Quick / Add prompt survive).
            timeout: Max seconds to wait for the NDJSON response.
            stable_id: Optional custom stable_id injected before gen.
            adjustment_prompt: Optional video prompt. Triggers the
                添加提示 (Add prompt) composer path; without it
                ``preset='normal'`` uses 快速动画化 (Quick animate).
            duration: Seconds — Grok's menu offers 6 / 10 / 15 (2026-09).
            resolution: ``"480p"`` / ``"720p"`` / ``"1080p"`` (2026-09).
                Whatever Grok's menu offers; an unoffered value raises.
            audio: True/False for the composer's Video audio toggle;
                None leaves Grok's (sticky) current choice alone.
            last_frame: Local image path to end the video on. It is
                UPLOADED — the generation then runs on Grok's stricter
                uploaded-photo moderation path.
            (no aspect parameter: this composer has none and the output
                follows the source frame — see the note in the body.)
            thumbnail_index: If the source has multiple images, pick
                one by index before generating.

        Returns:
            VideoGenerationResult. ``video_id`` is the new video's
            id; ``source_post_id`` is the caller-supplied source.

        Failure:
            * 动画 inline button absent — typical when the page is on
              a video (not image) view, or the post isn't an image →
              GrokAPIError with visible-button dump.
            * Submenu item missing (label rename) → GrokAPIError with
              available menuitems dumped.
            * Requested duration / resolution not offered by the composer's
              option menu → GrokAPIError listing the offered values.
            * 生成视频 submit absent after composer setup →
              GrokAPIError.
            * Rate-limit / quota reclassification applies (raises
              :class:`GrokRateLimitError` / :class:`GrokQuotaExceededError`
              when a throttle banner / silent-disabled-submit is
              detected).
        """
        import asyncio

        from ._internal import parse_video_ndjson_response
        from .actions.composer_menu import (
            AUDIO_TOGGLE_LABELS,
            DURATION_TRIGGER_LABELS,
            RESOLUTION_TRIGGER_LABELS,
            attach_last_frame,
            select_menu_option,
            toggle_switch,
        )
        from .actions.extend_seed import enable_focus_emulation
        from .actions.network_monitor import CDPMonitor

        if stable_id:
            await self.set_stable_id(stable_id, reload_page=False)
        parent_post_id = source_post_id

        if thumbnail_index is not None:
            from .actions.post_image import select_thumbnail
            from .actions.post_media import switch_to_image_view

            await switch_to_image_view(self._tab, delay=self._ui_delay)
            await select_thumbnail(self._tab, thumbnail_index, delay=self._ui_delay)

        # --- Normalise preset and decide which submenu item to click ---
        preset_str = str(preset).lower()
        if preset_str not in {"normal", "fun", "spicy"}:
            logger.warning(
                f"generate_video_from_current: unknown preset {preset!r}; treating as 'normal'."
            )
            preset_str = "normal"
        if preset_str == "fun":
            logger.warning(
                "generate_video_from_current: preset='fun' is not in the "
                "2026-06 Grok inline submenu (only Spicy / Quick / Add "
                "prompt survive). Falling back to 'normal'."
            )
            preset_str = "normal"

        # Settings worth taking the composer (添加提示) path for.
        non_default_settings = (
            adjustment_prompt is not None
            or duration != 10
            or resolution != "720p"
            or audio is not None
            or bool(last_frame)
        )

        if preset_str == "spicy":
            submenu = ("火辣", "Spicy")
            use_composer = False  # 火辣 fires immediately, ignores settings
        elif non_default_settings:
            # 2026-07: submenu labels went English ("Add Prompt" /
            # "Quick Animate"); keep the older zh / lowercase variants as
            # fallbacks. _click_menuitem matches case-sensitively.
            submenu = ("添加提示", "Add prompt", "Add Prompt")
            use_composer = True
        else:
            submenu = ("快速动画化", "Quick animate", "Quick Animate")
            use_composer = False

        await enable_focus_emulation(self._tab)

        # 2026-07: img2vid-from-post submits to POST
        # /conversations/{id}/responses (append to the source post's
        # existing conversation), NOT /conversations/new — same migration
        # edit_image hit. Match the shared prefix + POST method so we catch
        # the submit without latching onto the same-prefix GET hydration
        # read that fires first on nav. The response HOISTS the video onto
        # result.streamingVideoGenerationResponse (parse handles both).
        async with CDPMonitor(self._tab, "/app-chat/conversations/", method="POST") as monitor:
            await asyncio.sleep(0.5 + random.uniform(0, 0.5))

            # 1. Click 制作视频 (Make Video) → open submenu. 2026-07 renamed
            # this inline entry from 动画 / Animate; keep old labels as
            # fallbacks for UI drift. The submenu (添加提示 / 火辣 / 快速动画化)
            # renders in English as Add Prompt / Spicy / Quick Animate — those
            # variants are already carried in `submenu`.
            await self._click_inline_post_button("制作视频", "Make Video", "动画", "Animate")
            await asyncio.sleep(1.0 * self._ui_delay)

            # 2. Click submenu item
            await self._click_menuitem(*submenu)

            if use_composer:
                # 3. Composer mounted — set duration / resolution / audio
                # / prompt + click the composer's generate button.
                await asyncio.sleep(1.5 * self._ui_delay)

                # Duration / resolution / audio. 2026-09: each is a composer
                # control (视频时长 / Video duration showing "10s", 视频分辨率 /
                # Video resolution showing "480p", a Video audio toggle) and Grok
                # keeps the last choice, so every requested value is applied and
                # read back — a "default" is not a safe no-op. Grok's menu is the
                # source of truth for which values exist (6s/10s/15s,
                # 480p/720p/1080p as of 2026-09): an unoffered one raises with
                # the offered list instead of being silently normalised here.
                # Older composers rendered inline 6s / 720p buttons; fall back.
                duration_label = f"{duration}s" if isinstance(duration, int) else str(duration)
                res_label = str(resolution) if str(resolution).endswith("p") else f"{resolution}p"
                for trigger_labels, value in (
                    (DURATION_TRIGGER_LABELS, duration_label),
                    (RESOLUTION_TRIGGER_LABELS, res_label),
                ):
                    if not await select_menu_option(
                        self._tab, trigger_labels, value, delay=self._ui_delay
                    ):
                        await self._click_inline_post_button(value)
                    await asyncio.sleep(0.3 * self._ui_delay)

                if audio is not None:
                    await toggle_switch(self._tab, AUDIO_TOGGLE_LABELS, audio, delay=self._ui_delay)
                    await asyncio.sleep(0.2 * self._ui_delay)

                # Last frame (uploaded → stricter uploaded-photo moderation).
                if last_frame:
                    if not await attach_last_frame(self._tab, last_frame, delay=self._ui_delay):
                        raise GrokAPIError(
                            "last_frame: this composer has no 'Add last frame' slot "
                            "(Grok shows it on the post-page video composer).",
                            retryable=False,
                        )
                    await asyncio.sleep(0.3 * self._ui_delay)

                # No aspect control here: this composer has none, and the post
                # page's sidebar "Aspect Ratio" is an IMAGE edit (its items read
                # "3:2 Photo Print" … "5:2 Banner", it sits with Crop / Colors /
                # Remove Background, and it is absent on video posts). Clicking
                # it from a video call re-framed the user's stored image.
                # img2vid output follows the source frame.

                # Prompt — robust fill (focus-emul + selection-pinned) so it
                # lands on a BACKGROUNDED tab (extension transport) and the
                # composer's generate button enables.
                if adjustment_prompt:
                    await self._fill_prompt_robust(adjustment_prompt)
                    await asyncio.sleep(1 * self._ui_delay)

                # Submit. The composer's generate button is 生成视频 on the zh
                # UI and "Make video" (lowercase 'v') on the 2026-09 English UI
                # — the latter is DISTINCT from the capital "Make Video" sidebar
                # action button, so the case-sensitive match won't collide.
                await self._click_inline_post_button("生成视频", "Make video", "Generate Video")

            if not await monitor.wait_for_request(timeout=10):
                raise GrokAPIError(
                    "generate_video_from_current: clicked through the "
                    "制作视频 submenu but no POST /conversations/{new,"
                    "<id>/responses} request fired within 10s. Possible "
                    "causes: composer settings raced the submit click, the "
                    "page lost focus (focus emulation should prevent this), "
                    "or Grok silently disabled the submit (rate-limited)."
                )
            await monitor.wait_for_body(timeout=timeout)

        # Same Grok-side bug as edit_image / animate_post: the post-page
        # composer constructs the source-image URL with the wrong CDN
        # subdomain (images-public.x.ai/... instead of imagine-public.x.ai/...)
        # and the server returns a typed GCS error. The REST primary path
        # in create_video constructs the URL correctly via get_post_details,
        # so the workaround is to warm the statsig snitch so we take that
        # path on subsequent calls.
        if monitor.body and '"Failed to download image from GCS"' in monitor.body:
            raise GrokAPIError(
                f"generate_video_from_current({source_post_id!r}): Grok "
                f"server returned 'Failed to download image from GCS' — "
                f"the 2026-06 post-page composer constructs the source-"
                f"image URL with the wrong CDN subdomain (Grok-side bug, "
                f"same one edit_image / animate_post hit). Workaround: "
                f"warm the statsig snitch by running any successful "
                f"create_video / create_image first, then this method's "
                f"REST primary path in create_video will construct the "
                f"URL correctly via get_post_details."
            )

        gen_result = parse_video_ndjson_response(
            monitor.body, parent_post_id, statsig_id=monitor.statsig_id
        )
        return await self._reclassify_or_return(gen_result)

    # =========================================================================
    # Video download
    # =========================================================================

    async def download_video(self, params, *legacy_args, **legacy_kwargs) -> Path:
        """Download a video to local file.

        Canonical shape (v0.19.0+) — dict-style::

            await client.download_video({
                "video_id": "abc-123",
                "output_path": "out.mp4",
                "prefer_hd": True,
            })

        Args:
            params: Dict with keys from DOWNLOAD_KEYS (see grok_web.schema).
                ``video_id`` and ``output_path`` are required. Per-key
                descriptions below are generated from
                ``grok_web.schema.PARAMS`` (SSOT).

                <SCHEMA_ARGS>

        Returns:
            Path to the downloaded file (same as ``output_path``).

        Raises:
            GrokNotFoundError: If video not found.
            GrokAPIError: If all fetch strategies fail (e.g. 403 signed
                URL rejected all credential modes).
            TypeError: If ``params`` is not a dict (or, for the
                deprecated positional form, ``video_id`` + ``output_path``
                strings), or if a required key is missing.

        Legacy form (deprecated v0.19.0, removed v0.20.0)::

            await client.download_video(video_id, output_path,
                                        prefer_hd=True)

        Still works but emits ``DeprecationWarning``. The
        ``parent_post_id`` kwarg is also accepted for backwards
        compatibility but ignored — the direct-lookup path no longer
        needs it.
        """
        import warnings

        from .schema import DOWNLOAD_KEYS, validate_params

        if isinstance(params, str):
            warnings.warn(
                "download_video(video_id, output_path, ...) positional/kwarg "
                "form is deprecated since v0.19.0; use "
                "download_video({'video_id': ..., 'output_path': ...}) for "
                "consistency with create_video / edit_image. Removed in "
                "v0.20.0.",
                DeprecationWarning,
                stacklevel=2,
            )
            normalized = {"video_id": params}
            if legacy_args:
                # First positional after video_id was output_path.
                normalized["output_path"] = legacy_args[0]
                if len(legacy_args) > 1:
                    raise TypeError(
                        "download_video: too many positional args (legacy "
                        f"signature accepts at most 2, got {1 + len(legacy_args)})"
                    )
            # parent_post_id was a deprecated no-op even on the legacy
            # signature; warn-and-drop rather than rejecting the call.
            if "parent_post_id" in legacy_kwargs:
                legacy_kwargs.pop("parent_post_id")
                warnings.warn(
                    "download_video(parent_post_id=...) has been a no-op "
                    "since the direct-lookup path landed; the kwarg is "
                    "ignored and will be removed in v0.20.0.",
                    DeprecationWarning,
                    stacklevel=2,
                )
            normalized.update(legacy_kwargs)
            params = normalized
        elif isinstance(params, dict):
            if legacy_args or legacy_kwargs:
                raise TypeError(
                    "download_video: cannot mix dict params and "
                    "positional/kwargs. Pass everything inside the dict."
                )
        else:
            raise TypeError(
                f"download_video: first arg must be a dict (canonical) or "
                f"a video_id str (deprecated), got {type(params).__name__}"
            )

        p = validate_params(params, DOWNLOAD_KEYS)
        video_id = p.get("video_id")
        output_path = p.get("output_path")
        if not video_id:
            raise TypeError("download_video: 'video_id' is required in params dict")
        if not output_path:
            raise TypeError("download_video: 'output_path' is required in params dict")
        prefer_hd = p.get("prefer_hd", True)

        output_path = Path(output_path)

        video_url: str | None = None

        # Strategy 1: fetch the video post directly. This is the most
        # reliable path — get_post_details(video_id) always returns that
        # post's own mediaUrl / hdMediaUrl when the video exists,
        # regardless of how Grok linked it in the chain.
        try:
            details = await self.get_post_details(video_id)
            candidate = None
            if prefer_hd:
                candidate = details.hd_media_url
            if not candidate:
                candidate = details.media_url
            if candidate:
                video_url = candidate
                logger.debug(
                    "[download_video] direct lookup found URL for %s via get_post_details",
                    video_id,
                )
        except GrokNotFoundError:
            pass

        # Strategy 2: favorites scan (legacy slow path) — only when the
        # direct lookup didn't surface the URL. Iterates the user's
        # favorited parents and looks for video_id among their children.
        if not video_url:
            posts = await self.list_posts(limit=100, source="favorites")
            for post in posts:
                try:
                    details = await self.get_post_details(post.id)
                except GrokNotFoundError:
                    continue
                for child in details.children:
                    if child.id == video_id:
                        candidate = (child.hd_media_url if prefer_hd else None) or child.media_url
                        if candidate:
                            video_url = candidate
                            break
                if video_url:
                    break

        if not video_url:
            raise GrokNotFoundError(f"Video {video_id} not found")

        return await self._download_video_by_url(video_url, output_path)

    # =========================================================================
    # Video thumbnail selection
    # =========================================================================

    async def get_video_thumbnails(self, post_id: str) -> list[dict]:
        """Get video thumbnails on a post page.

        Args:
            post_id: The post UUID

        Returns:
            List of dicts: [{"index": 1, "name": "Thumbnail 1", "ref": "..."}]
        """
        from .actions.navigation import navigate_to_post
        from .actions.post_media import switch_to_video_view
        from .actions.post_video import get_video_thumbnails

        await navigate_to_post(self._tab, post_id, delay=self._ui_delay)
        await switch_to_video_view(self._tab, delay=self._ui_delay)
        return await get_video_thumbnails(self._tab)

    async def select_video_thumbnail(self, post_id: str, index: int) -> bool:
        """Select a video thumbnail by 1-based index.

        Args:
            post_id: The post UUID
            index: 1-based thumbnail index

        Returns:
            True if clicked

        Raises:
            GrokAPIError: If thumbnail not found
        """
        from .actions.navigation import navigate_to_post
        from .actions.post_media import switch_to_video_view
        from .actions.post_video import select_video_thumbnail

        await navigate_to_post(self._tab, post_id, delay=self._ui_delay)
        await switch_to_video_view(self._tab, delay=self._ui_delay)
        return await select_video_thumbnail(self._tab, index, delay=self._ui_delay)

    # =========================================================================
    # Post hierarchy
    # =========================================================================

    async def find_root_post(self, post_id: str) -> PostDetails:
        """Walk up the post tree to find the root post.

        Every post has an original_post_id pointing to its parent.
        This walks up until it reaches a post with no parent (the root).

        Args:
            post_id: Any post UUID (image or video)

        Returns:
            PostDetails of the root post (which contains all descendants
            in its children list).

        Raises:
            GrokNotFoundError: If any post in the chain is not found
        """
        current = await self.get_post_details(post_id)
        # Walk up: max 10 hops as safety against cycles
        for _ in range(10):
            if current.original_post_id is None:
                return current
            current = await self.get_post_details(current.original_post_id)
        raise GrokAPIError(f"Could not find root post after 10 hops from {post_id}")

    # =========================================================================
    # Image-video relationship
    # =========================================================================

    async def get_image_video_map(self, post_id: str) -> list["ImageVideoMapping"]:
        """Get image variants with their child videos for a post.

        Each entry represents a source image (original or edited variant)
        and all videos generated from it.

        Args:
            post_id: The parent post UUID

        Returns:
            List of ImageVideoMapping (post_id, media_url, videos).
        """
        from .models import ImageVideoMapping

        details = await self.get_post_details(post_id)
        groups = details.videos_by_parent_image()

        result = []
        for source_id, videos in groups.items():
            media_url = None
            if source_id == details.id:
                media_url = details.media_url
            else:
                try:
                    source_details = await self.get_post_details(source_id)
                    media_url = source_details.media_url
                except Exception:
                    pass
            result.append(ImageVideoMapping(post_id=source_id, media_url=media_url, videos=videos))

        return result


# =============================================================================
# Docstring SSOT splicing — replaces <SCHEMA_ARGS> markers in method
# docstrings with the Args block generated from schema.PARAMS. Running this
# at module load means `help(GrokClient.create_video)` and IDE tooltips show
# the same per-parameter descriptions that live in schema.py.
#
# Adding a new param is a one-line edit in schema.PARAMS + the relevant
# *_KEYS list — the docstring updates automatically.
# =============================================================================


def _splice_all_docstrings() -> None:
    from .schema import (
        ANIMATE_IMAGE_KEYS,
        COMPOSE_KEYS,
        DOWNLOAD_KEYS,
        EDIT_KEYS,
        EXTEND_KEYS,
        IMAGE_KEYS,
        IMG2IMG_KEYS,
        PRECISE_EDIT_KEYS,
        REFERENCE_KEYS,
        REFERENCE_VIDEO_KEYS,
        SELECT_POST_KEYS,
        UPLOAD_KEYS,
        VIDEO_KEYS,
        WAIT_FOR_COMPLETION_KEYS,
        splice_schema_into_docstring,
    )

    for method_name, keys in [
        ("create_video", VIDEO_KEYS),
        ("extend_video", EXTEND_KEYS),
        ("edit_image", EDIT_KEYS),
        ("create_image", IMAGE_KEYS),
        ("img2img", IMG2IMG_KEYS),
        ("compose", COMPOSE_KEYS),
        ("animate", ANIMATE_IMAGE_KEYS),
        ("reference_video", REFERENCE_VIDEO_KEYS),
        ("upload_images", UPLOAD_KEYS),
        ("download_video", DOWNLOAD_KEYS),
        ("select_post", SELECT_POST_KEYS),
        ("wait_for_video_completion", WAIT_FOR_COMPLETION_KEYS),
        ("create_reference", REFERENCE_KEYS),
        ("precise_edit", PRECISE_EDIT_KEYS),
    ]:
        method = getattr(GrokClient, method_name, None)
        if method is None:
            continue
        method.__doc__ = splice_schema_into_docstring(method.__doc__, keys)


_splice_all_docstrings()
