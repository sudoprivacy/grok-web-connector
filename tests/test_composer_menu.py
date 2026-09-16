"""Unit tests for the 2026-09 composer menu-trigger helper (no browser).

A fake page plays Grok's composer: the read call reports the trigger's current
text, the pick call opens the menu and "clicks" an option. The live guard is
tests/integration/test_workflows.py::test_uploaded_source_status_matches_preflight
(animate with 6s / 480p over the real English composer).
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from grok_web.actions.composer_menu import (
    ASPECT_ALIASES,
    AUDIO_TOGGLE_LABELS,
    DURATION_TRIGGER_LABELS,
    select_menu_option,
    toggle_switch,
)
from grok_web.actions.extend_seed import select_duration
from grok_web.exceptions import GrokAPIError


class _Page:
    def __init__(self, current, options=("6s", "10s"), sticks=True):
        self.current = current
        self.options = list(options)
        self.sticks = sticks
        self.picks: list[str] = []

    async def evaluate(self, js, **kwargs):
        if "(async (labels, value)" in js:
            value = json.loads(re.search(r', ("[^"]*")\)$', js).group(1))
            if self.current is None:
                return json.dumps({"ok": False, "reason": "no-trigger"})
            self.picks.append(value)
            if value not in self.options:
                return json.dumps({"ok": False, "reason": "no-option", "available": self.options})
            if self.sticks:
                self.current = value
            return json.dumps({"ok": True})
        return json.dumps(self.current)


def _select(page, value):
    return asyncio.run(select_menu_option(page, DURATION_TRIGGER_LABELS, value, delay=0))


class TestSelectMenuOption:
    def test_no_trigger_returns_false_for_legacy_fallback(self):
        page = _Page(current=None)
        assert _select(page, "6s") is False
        assert page.picks == []

    def test_already_selected_is_a_no_op(self):
        page = _Page(current="6s")
        assert _select(page, "6s") is True
        assert page.picks == []  # no click

    def test_sticky_other_value_is_changed_and_read_back(self):
        page = _Page(current="10s")  # Grok kept a previous session's choice
        assert _select(page, "6s") is True
        assert page.picks == ["6s"]
        assert page.current == "6s"

    def test_unoffered_value_lists_available(self):
        page = _Page(current="480p", options=("480p", "720p", "1080p"))
        with pytest.raises(GrokAPIError, match=r"available: \['480p', '720p', '1080p'\]") as exc:
            _select(page, "4k")
        assert exc.value.retryable is False  # pick a listed value, don't retry

    def test_selection_that_does_not_stick_raises(self):
        page = _Page(current="10s", sticks=False)
        with pytest.raises(GrokAPIError, match="still shows '10s'"):
            _select(page, "6s")


class _TogglePage:
    """Fake page for the aria-pressed composer toggles ('Video audio')."""

    def __init__(self, pressed: bool | None, flips: bool = True):
        self.pressed = pressed
        self.flips = flips
        self.clicks = 0

    async def evaluate(self, js, **kwargs):
        clicked = js.rstrip().endswith("true)")
        if self.pressed is None:
            return json.dumps({"found": False})
        if clicked:
            self.clicks += 1
            if self.flips:
                self.pressed = not self.pressed
        return json.dumps({"found": True, "pressed": self.pressed})


class TestToggleSwitch:
    def test_no_control_returns_false(self):
        page = _TogglePage(pressed=None)
        assert asyncio.run(toggle_switch(page, AUDIO_TOGGLE_LABELS, False, delay=0)) is False

    def test_already_in_state_is_a_no_op(self):
        page = _TogglePage(pressed=True)
        assert asyncio.run(toggle_switch(page, AUDIO_TOGGLE_LABELS, True, delay=0)) is True
        assert page.clicks == 0

    def test_flips_and_reads_back(self):
        page = _TogglePage(pressed=True)  # Grok's sticky default: audio on
        assert asyncio.run(toggle_switch(page, AUDIO_TOGGLE_LABELS, False, delay=0)) is True
        assert page.clicks == 1 and page.pressed is False

    def test_stuck_toggle_raises(self):
        page = _TogglePage(pressed=True, flips=False)
        with pytest.raises(GrokAPIError, match="still reads") as exc:
            asyncio.run(toggle_switch(page, AUDIO_TOGGLE_LABELS, False, delay=0))
        assert exc.value.retryable is False


class TestAspectAliases:
    @pytest.mark.parametrize(
        ("alias", "menu_value"),
        [("portrait", "2:3"), ("landscape", "16:9"), ("square", "1:1"), ("auto", "Auto")],
    )
    def test_alias_maps_to_menu_label(self, alias, menu_value):
        assert ASPECT_ALIASES[alias] == menu_value


class TestExtendSelectDuration:
    @pytest.mark.parametrize("requested", ["10s", "+10s", " +10s "])
    def test_accepts_plain_and_displayed_forms(self, requested):
        """The extend menu renders '+6s' / '+10s'; callers may pass either the
        API form ('10s') or what the trigger shows ('+10s')."""
        page = _Page(current="+6s", options=("+6s", "+10s"))
        assert asyncio.run(select_duration(page, requested)) is True
        assert page.picks == ["+10s"]
