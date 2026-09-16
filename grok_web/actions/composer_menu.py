"""Composer option menus (2026-09 Grok UI).

Grok's video composers — the post page's Make Video → Add Prompt composer, the
Imagine home composer in Video mode, and the extend overlay — render each
option as a MENU TRIGGER: a ``button[aria-haspopup="menu"]`` whose aria-label
names the option (视频时长 / "Video duration", 视频分辨率 / "Video resolution",
宽高比 / "Aspect Ratio") and whose text is the CURRENT value ("10s", "480p",
"+6s", "2:3"). Clicking it opens a Radix ``[role=menu]`` of
``[role=menuitemradio]`` values. The choice is sticky across sessions, so a
"default" value is never a safe no-op — always select what the caller asked for.
"""

import asyncio
import json

from ..exceptions import GrokAPIError

DURATION_TRIGGER_LABELS = ("视频时长", "Video duration")
RESOLUTION_TRIGGER_LABELS = ("视频分辨率", "Video resolution")
ASPECT_TRIGGER_LABELS = ("宽高比", "Aspect Ratio", "Aspect ratio")
AUDIO_TOGGLE_LABELS = ("视频音频", "Video audio")

# Aspect words the API accepts → the label Grok's menu renders ("2:3 Tall",
# "16:9 Widescreen" … — select_menu_option matches the first line).
ASPECT_ALIASES = {"portrait": "2:3", "landscape": "16:9", "square": "1:1", "auto": "Auto"}

# Current value shown on the trigger, or null when no such trigger is visible.
_READ_TRIGGER_JS = r"""
((labels) => {
  const trigger = [...document.querySelectorAll('button[aria-haspopup="menu"]')].find(b => {
    const r = b.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && labels.includes((b.getAttribute('aria-label') || '').trim());
  });
  return JSON.stringify(trigger ? (trigger.innerText || '').trim() : null);
})
"""

# Open the trigger's menu (pointer-sequence click), wait for its items, click
# the one whose text is `value`.
_OPEN_AND_PICK_JS = r"""
(async (labels, value) => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const tap = el => {
    const r = el.getBoundingClientRect();
    const o = {bubbles: true, cancelable: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2,
               pointerType: 'mouse', button: 0, pointerId: 1, isPrimary: true};
    el.dispatchEvent(new PointerEvent('pointerdown', o));
    el.dispatchEvent(new MouseEvent('mousedown', o));
    el.dispatchEvent(new PointerEvent('pointerup', o));
    el.dispatchEvent(new MouseEvent('mouseup', o));
    el.dispatchEvent(new MouseEvent('click', o));
  };
  const trigger = [...document.querySelectorAll('button[aria-haspopup="menu"]')]
    .find(b => visible(b) && labels.includes((b.getAttribute('aria-label') || '').trim()));
  if (!trigger) return JSON.stringify({ok: false, reason: 'no-trigger'});
  tap(trigger);
  const text = el => (el.innerText || '').trim().split('\n')[0];
  let items = [];
  for (let i = 0; i < 20 && !items.length; i++) {
    await new Promise(r => setTimeout(r, 100));
    items = [...document.querySelectorAll(
      '[role="menu"] [role="menuitemradio"], [role="menu"] [role="menuitem"]')].filter(visible);
  }
  const item = items.find(el => text(el) === value);
  if (!item) return JSON.stringify({ok: false, reason: 'no-option', available: items.map(text)});
  tap(item);
  return JSON.stringify({ok: true});
})
"""


# ON/OFF控件 (2026-09: "Video audio") — a button carrying aria-pressed, not a
# menu. Matched by aria-label, falling back to an audio/音频 substring so a
# locale we haven't captured still resolves.
_TOGGLE_JS = r"""
((labels, click) => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const button = [...document.querySelectorAll('button')].find(b => {
    if (!visible(b)) return false;
    const label = (b.getAttribute('aria-label') || '').trim();
    return labels.includes(label) || /audio|音频/i.test(label);
  });
  if (!button) return JSON.stringify({found: false});
  if (click) {
    const r = button.getBoundingClientRect();
    const o = {bubbles: true, cancelable: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2,
               pointerType: 'mouse', button: 0, pointerId: 1, isPrimary: true};
    button.dispatchEvent(new PointerEvent('pointerdown', o));
    button.dispatchEvent(new MouseEvent('mousedown', o));
    button.dispatchEvent(new PointerEvent('pointerup', o));
    button.dispatchEvent(new MouseEvent('mouseup', o));
    button.dispatchEvent(new MouseEvent('click', o));
  }
  return JSON.stringify({found: true, pressed: button.getAttribute('aria-pressed') === 'true'});
})
"""


async def _read_trigger(tab, labels_json: str) -> str | None:
    raw = await tab.evaluate(_READ_TRIGGER_JS + f"({labels_json})")
    return json.loads(raw) if isinstance(raw, str) else None


async def _toggle_state(tab, labels_json: str, click: bool) -> dict:
    raw = await tab.evaluate(_TOGGLE_JS + f"({labels_json}, {json.dumps(click)})")
    return json.loads(raw) if isinstance(raw, str) else {"found": False}


async def toggle_switch(
    tab,
    trigger_labels: tuple[str, ...],
    enabled: bool,
    *,
    delay: float = 1.0,
) -> bool:
    """Use when: setting a composer ON/OFF control — 2026-09's ``Video audio``
    button, whose state lives in ``aria-pressed``.

    Returns True once the control reads ``enabled`` (a no-op, no click, when it
    already does) and False when the control isn't on the page, so the caller
    can treat it as unsupported. Like the option menus, the state is sticky
    across sessions, so pass what you want every time.

    Failure:
        GrokAPIError (``retryable=False``) when the click didn't flip the
        state — Grok probably changed the control.
    """
    labels_json = json.dumps(list(trigger_labels))
    state = await _toggle_state(tab, labels_json, click=False)
    if not state.get("found"):
        return False
    if state.get("pressed") is enabled:
        return True

    await _toggle_state(tab, labels_json, click=True)
    for _ in range(10):
        await asyncio.sleep(0.2 * delay)
        state = await _toggle_state(tab, labels_json, click=False)
        if state.get("pressed") is enabled:
            return True
    raise GrokAPIError(
        f"Toggled {trigger_labels[-1]!r} but aria-pressed still reads "
        f"{state.get('pressed')!r} instead of {enabled!r}.",
        retryable=False,
    )


_LAST_FRAME_STATE_JS = r"""
JSON.stringify((() => {
  const b = [...document.querySelectorAll('button')].find(
    x => /last frame|末帧|尾帧/i.test(x.getAttribute('aria-label') || ''));
  if (!b) return {found: false};
  const r = b.getBoundingClientRect();
  return {found: true, width: Math.round(r.width)};
})())
"""

_CLICK_LAST_FRAME_JS = r"""
(() => {
  const b = [...document.querySelectorAll('button')].find(
    x => /last frame|末帧|尾帧/i.test(x.getAttribute('aria-label') || ''));
  if (!b) return false;
  const r = b.getBoundingClientRect();
  const o = {bubbles: true, cancelable: true, clientX: r.x + r.width / 2, clientY: r.y + r.height / 2,
             pointerType: 'mouse', button: 0, pointerId: 1, isPrimary: true};
  b.dispatchEvent(new PointerEvent('pointerdown', o));
  b.dispatchEvent(new MouseEvent('mousedown', o));
  b.dispatchEvent(new PointerEvent('pointerup', o));
  b.dispatchEvent(new MouseEvent('mouseup', o));
  b.dispatchEvent(new MouseEvent('click', o));
  return true;
})()
"""

_FRAME_CHIP_COUNT_JS = (
    "document.querySelectorAll("
    '\'button[aria-label="Remove image"],button[aria-label="移除图片"]\').length'
)


async def attach_last_frame(tab, image_path, *, delay: float = 1.0, timeout: float = 20.0) -> bool:
    """Use when: ending an img2vid on a specific image — Grok's "Add last frame"
    slot on the post composer (2026-09).

    Returns True once a second frame chip is attached, or False when this
    composer has no last-frame slot (the caller decides whether that's fatal).
    The image is UPLOADED, so the generation then runs on Grok's stricter
    uploaded-photo moderation path — expect ``moderation_kind ==
    "uploaded_source"`` on borderline content.

    Mechanics: the control renders collapsed (width 0) and only opens a file
    picker on a SECOND click, so the dialog is intercepted via CDP
    (``Page.setInterceptFileChooserDialog``) and the file is handed straight to
    the input node named by the interception event — no native dialog opens.

    Failure:
        GrokAPIError (``retryable=False``) when the file is missing, the picker
        never opens, or the chip never appears — the message says which step
        stalled.
    """
    import contextlib
    from pathlib import Path

    from ai_dev_browser import cdp

    path = Path(image_path)
    if not path.exists():
        raise GrokAPIError(f"attach_last_frame: image not found: {path}", retryable=False)

    raw = await tab.evaluate(_LAST_FRAME_STATE_JS)
    state = json.loads(raw) if isinstance(raw, str) else {}
    if not state.get("found"):
        return False
    if state.get("width", 0) < 10:
        # Collapsed: the first click only expands the control.
        await tab.evaluate(_CLICK_LAST_FRAME_JS)
        await asyncio.sleep(0.8 * delay)

    before = int(await tab.evaluate(_FRAME_CHIP_COUNT_JS) or 0)
    chooser: list = []
    await tab.send(cdp.page.set_intercept_file_chooser_dialog(enabled=True))
    try:
        tab.add_handler(cdp.page.FileChooserOpened, lambda ev: chooser.append(ev))
        await tab.evaluate(_CLICK_LAST_FRAME_JS)

        deadline = asyncio.get_event_loop().time() + timeout
        while not chooser and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.2)
        if not chooser:
            raise GrokAPIError(
                "attach_last_frame: clicked Grok's last-frame control but it never "
                "opened a file picker — the composer may have changed.",
                retryable=False,
            )
        node_id = getattr(chooser[0], "backend_node_id", None)
        if node_id is None:
            raise GrokAPIError(
                "attach_last_frame: the file-chooser event carried no input node.",
                retryable=False,
            )
        await tab.send(
            cdp.dom.set_file_input_files([str(path.absolute())], backend_node_id=node_id)
        )

        while asyncio.get_event_loop().time() < deadline:
            if int(await tab.evaluate(_FRAME_CHIP_COUNT_JS) or 0) > before:
                return True
            await asyncio.sleep(0.3)
        raise GrokAPIError(
            f"attach_last_frame: handed {path.name} to Grok's picker but no second "
            "frame appeared on the composer (upload rejected, or moderated).",
            retryable=False,
        )
    finally:
        with contextlib.suppress(Exception):
            await tab.send(cdp.page.set_intercept_file_chooser_dialog(enabled=False))


async def select_menu_option(
    tab,
    trigger_labels: tuple[str, ...],
    value: str,
    *,
    delay: float = 1.0,
) -> bool:
    """Use when: setting a 2026-09 composer option rendered as a menu trigger.

    Returns True once the trigger shows ``value`` — a no-op (no click) when it
    already does — and False when no such trigger is on the page, so the
    caller can fall back to a legacy layout. True is read back from the
    trigger text, i.e. the observable state the next submit will use.

    Args:
        tab: browser Tab instance.
        trigger_labels: Multi-locale aria-labels of the trigger, e.g.
            :data:`DURATION_TRIGGER_LABELS`.
        value: Option text exactly as Grok renders it ("6s", "720p", "+10s",
            "16:9").
        delay: UI delay multiplier for the read-back polling.

    Failure:
        GrokAPIError (``retryable=False``) when the trigger exists but ``value``
        is not among its options (the message lists what IS offered) or the
        selection did not stick. Pick a listed value; don't retry the same one.
    """
    labels_json = json.dumps(list(trigger_labels))
    current = await _read_trigger(tab, labels_json)
    if current is None:
        return False
    if current == value:
        return True

    raw = await tab.evaluate(
        _OPEN_AND_PICK_JS + f"({labels_json}, {json.dumps(value)})", await_promise=True
    )
    result = json.loads(raw) if isinstance(raw, str) else {}
    if not result.get("ok"):
        if result.get("reason") == "no-trigger":
            return False
        raise GrokAPIError(
            f"Composer option {value!r} is not offered by the {trigger_labels[-1]!r} "
            f"menu (currently {current!r}); available: {result.get('available')}.",
            retryable=False,
        )

    for _ in range(10):
        await asyncio.sleep(0.2 * delay)
        current = await _read_trigger(tab, labels_json)
        if current == value:
            return True
    raise GrokAPIError(
        f"Picked {value!r} in the {trigger_labels[-1]!r} menu but the trigger still "
        f"shows {current!r} — Grok may have changed the composer menu.",
        retryable=False,
    )
