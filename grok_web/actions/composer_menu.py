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


async def _read_trigger(tab, labels_json: str) -> str | None:
    raw = await tab.evaluate(_READ_TRIGGER_JS + f"({labels_json})")
    return json.loads(raw) if isinstance(raw, str) else None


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
