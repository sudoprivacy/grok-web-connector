"""cli-steering-engineering contract for the uploaded-source workflow surface
(no creds/browser).

Locks what the v0.21.5 audit fixed: failures carry a machine-readable
``retryable`` (Rule 7 / 5b), decision-time advisories sit in the opening
paragraph where they are read (Rule 4a / 5a), the per-post flag is defined once
(Rule 4 SSOT), and txt2vid no longer silently ignores duration / resolution
(Rule 6). ``Use when:`` + ``Failure:`` for these methods is locked in
tests/test_workflows.py::test_docstring_has_use_when_and_failure.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from unittest.mock import AsyncMock

import pytest

from grok_web import GrokClient, models
from grok_web.exceptions import (
    GrokAPIError,
    GrokAuthError,
    GrokConfigError,
    GrokError,
    GrokGenerationFailedError,
    GrokModerationError,
    GrokNotFoundError,
    GrokQuotaExceededError,
    GrokRateLimitError,
)
from grok_web.models import PostDetails, VideoGenerationResult


class TestRetryable:
    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            (GrokError("x"), None),
            (GrokAPIError("x"), None),
            (GrokAuthError("x"), False),
            (GrokNotFoundError("x"), False),
            (GrokConfigError("x"), False),
            (GrokModerationError("x"), False),
            (GrokGenerationFailedError("x"), True),
            (GrokRateLimitError("x"), True),
            (GrokQuotaExceededError("x"), False),  # overrides its rate-limit parent
        ],
    )
    def test_class_defaults(self, exc, expected):
        assert exc.retryable is expected

    def test_raise_site_can_decide(self):
        assert GrokAPIError("drop", retryable=True).retryable is True
        assert GrokAPIError("bad option", retryable=False).retryable is False
        assert GrokAPIError("x", 500).status_code == 500  # positional status_code intact


def _opening(method) -> str:
    """Text before Args: / Failure: — what an LLM reads at decision time."""
    doc = inspect.getdoc(method) or ""
    for marker in ("Args:", "Failure:", "Returns:", "Examples:"):
        doc = doc.split(marker)[0]
    return doc


class TestDecisionTimeAdvisories:
    def test_create_image_result_and_account_stop_guidance(self):
        opening = _opening(GrokClient.create_image)
        assert "success_count" in opening and "follow-up status call" in opening
        failure = inspect.getdoc(GrokClient.create_image).split("Failure:")[1]
        assert "GrokQuotaExceededError (retryable=False)" in failure
        assert "Stop the whole" in failure and "account's batch" in failure
        assert "retryable=None means unknown" in failure

    @pytest.mark.parametrize("name", ["animate", "extend_video", "create_video", "reference_video"])
    def test_generation_methods_point_at_moderation_kind(self, name):
        assert "moderation_kind" in _opening(getattr(GrokClient, name))

    @pytest.mark.parametrize("name", ["animate", "extend_video", "list_posts"])
    def test_batch_prefilter_advisory(self, name):
        assert "is_root_user_uploaded" in _opening(getattr(GrokClient, name))

    def test_list_posts_states_scope_limits(self):
        opening = _opening(GrokClient.list_posts)
        assert "limit=None" in opening
        assert "list_generations" in opening

    def test_check_video_moderated_states_asymmetry(self):
        opening = _opening(GrokClient.check_video_moderated)
        assert "verify_final=True" in opening and "moderation_kind" in opening

    def test_get_post_details_documents_not_found(self):
        doc = inspect.getdoc(GrokClient.get_post_details) or ""
        assert "GrokNotFoundError" in doc.split("Failure:")[1]


class TestSingleDefinition:
    def test_post_models_share_one_flag_description(self):
        docs = {
            cls.model_fields["is_root_user_uploaded"].description
            for cls in (models.PostSummary, models.PostDetails, models.ChildPost)
        }
        assert docs == {models._ROOT_USER_UPLOADED_POST_DOC}

    def test_result_fields_defer_to_moderation_kind(self):
        for cls in (models.VideoGenerationResult, models.VideoExtendResult):
            desc = cls.model_fields["is_root_user_uploaded"].description
            assert desc.startswith("Raw signal behind moderation_kind")


class TestVideoOptionsReachEveryPath:
    """v0.21.6: duration / resolution / audio are applied on every composer path
    (they used to be silently dropped on txt2vid and reference video), and
    last_frame reaches the img2vid composer."""

    def _client(self, **mocks):
        c = GrokClient.__new__(GrokClient)
        c.get_post_details = AsyncMock(return_value=PostDetails(id="v", mode="unknown"))
        for name, mock in mocks.items():
            setattr(c, name, mock)
        return c

    def test_txt2vid_forwards_duration_resolution_audio(self):
        gen = AsyncMock(
            return_value=VideoGenerationResult(video_id="v", parent_post_id="v", duration_s=6)
        )
        c = self._client(_create_video_from_text=gen)
        asyncio.run(
            c.create_video(
                {"prompt": "a cat", "duration": "6s", "resolution": "480p", "audio": False}
            )
        )
        kwargs = gen.await_args.kwargs
        assert (kwargs["duration"], kwargs["resolution"], kwargs["audio"]) == (6, "480p", False)

    def test_reference_video_forwards_audio(self):
        gen = AsyncMock(
            return_value=VideoGenerationResult(video_id="v", parent_post_id="v", duration_s=6)
        )
        c = self._client(
            _create_video_from_reference=gen, list_references=AsyncMock(return_value=[])
        )
        asyncio.run(c.reference_video({"references": ["r1"], "prompt": "hi", "audio": False}))
        assert gen.await_args.kwargs["audio"] is False

    def test_animate_forwards_audio_and_last_frame(self):
        c = GrokClient.__new__(GrokClient)
        c.create_video = AsyncMock(
            return_value=VideoGenerationResult(video_id="v", parent_post_id="v")
        )
        asyncio.run(c.animate({"frame": "post:p1", "audio": False, "last_frame": "C:/tmp/end.png"}))
        inner = c.create_video.await_args.args[0]
        assert inner["audio"] is False
        assert inner["last_frame"] == "C:/tmp/end.png"

    @pytest.mark.parametrize("key", ["audio", "last_frame"])
    def test_schema_exposes_new_video_params(self, key):
        from grok_web.schema import ANIMATE_IMAGE_KEYS, PARAMS, VIDEO_KEYS

        assert key in PARAMS and key in VIDEO_KEYS and key in ANIMATE_IMAGE_KEYS

    def test_wait_for_video_is_deprecated_not_ignored(self):
        """The 2026-09 composer streams the video inline, so the parameter can't
        short-circuit any more — it must warn, not sit inert."""
        import inspect

        from grok_web.schema import PARAMS

        src = inspect.getsource(GrokClient._create_video_from_text)
        assert "if not wait_for_video:" in src and "logger.warning" in src
        assert "DEPRECATED" in PARAMS["wait_for_video"]["desc"]

    def test_txt2vid_reads_the_stream_for_its_verdict(self):
        """It used to hardcode moderated=False and poll a cached target URL that
        never updates over the extension bridge."""
        import inspect

        src = inspect.getsource(GrokClient._create_video_from_text)
        # Assert about CODE: the comments name the old behaviour ("used to
        # hardcode moderated=False"), so strip the docstring and comments first.
        body = src.split('"""')[-1]
        code = " ".join(
            line.split("#")[0] for line in body.splitlines() if not line.strip().startswith("#")
        )
        assert "parse_video_ndjson_response" in code
        assert "moderated=False" not in code
        assert "target.url" not in code

    def test_img2vid_aspect_ratio_warns_instead_of_reframing_the_image(self, caplog):
        """v0.21.7: img2vid has no aspect control, and the post page's one is an
        IMAGE edit — passing aspect_ratio must warn and must never reach the
        composer (it used to re-frame the user's stored image)."""
        import logging as _logging

        c = GrokClient.__new__(GrokClient)
        c._favorite_pollution_hinted = True
        c.select_post = AsyncMock()
        c.get_post_details = AsyncMock(return_value=PostDetails(id="v", mode="unknown"))
        c.generate_video_from_current = AsyncMock(
            return_value=VideoGenerationResult(video_id="v", parent_post_id="p", duration_s=6)
        )
        with caplog.at_level(_logging.WARNING):
            asyncio.run(
                c.create_video(
                    {"images": ["post:p1"], "prompt": "zoom", "aspect_ratio": "16:9"},
                    _internal=True,
                )
            )
        assert "aspect_ratio is not applied" in caplog.text
        assert "aspect_ratio" not in c.generate_video_from_current.await_args.kwargs

    def test_submit_hit_test_clicks_the_free_point(self):
        """v0.21.8: create_image clicks submit with real CDP mouse (the button
        rejects JS clicks), so the point is hit-tested first."""
        sent: list = []

        class _Tab:
            async def evaluate(self, js, **kwargs):
                return json.dumps({"found": True, "point": {"x": 100, "y": 200}, "blocker": None})

            async def send(self, cmd):
                sent.append(cmd)

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        c._ui_delay = 0
        out = asyncio.run(c._submit_hit_test())
        assert out["point"] == {"x": 100, "y": 200}
        assert len(sent) == 3  # move, press, release

    def test_submit_hit_test_dismisses_a_covering_dialog(self):
        """An onboarding popup over the button is dismissed via its close
        control, then the freed point is clicked."""
        sent: list = []

        class _Tab:
            def __init__(self):
                self.calls = 0

            async def evaluate(self, js, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return json.dumps(
                        {
                            "found": True,
                            "point": None,
                            "blocker": {"tag": "DIV", "text": "Text Edit BETA", "z": "60"},
                            "dismissed": True,
                            "retry": True,
                        }
                    )
                return json.dumps({"found": True, "point": {"x": 10, "y": 20}})

            async def send(self, cmd):
                sent.append(cmd)

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        c._ui_delay = 0
        out = asyncio.run(c._submit_hit_test())
        assert out["dismissed"] is True and out["point"] == {"x": 10, "y": 20}
        assert len(sent) == 3

    def test_submit_hit_test_dismisses_a_backdrop_modal(self):
        """v0.21.9: Grok's announcement modals ("Meet Grok Bot.") paint a
        full-screen backdrop that is a SIBLING of the dialog, so closest() from
        the blocker finds nothing — the dialog is searched for document-wide."""
        sent: list = []

        class _Tab:
            def __init__(self):
                self.calls = 0

            async def evaluate(self, js, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return json.dumps(
                        {
                            "found": True,
                            "point": None,
                            "blocker": {
                                "tag": "DIV",
                                "cls": "fixed inset-0 bg-overlay backdrop-blur-[2px]",
                                "z": "auto",
                                "text": "",
                            },
                            "dismissed": True,
                            "dialogText": "关闭 Meet Grok Bot.",
                            "retry": True,
                        }
                    )
                return json.dumps({"found": True, "point": {"x": 1261, "y": 324}})

            async def send(self, cmd):
                sent.append(cmd)

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        c._ui_delay = 0
        out = asyncio.run(c._submit_hit_test())
        assert out["dismissed"] is True
        assert "Meet Grok Bot" in out["dialogText"]
        assert out["point"] == {"x": 1261, "y": 324}
        assert len(sent) == 3

    def test_submit_hit_test_error_names_the_class_and_dialog(self):
        """The reporter's error said only {'tag': 'DIV', 'z': 'auto', 'text': ''}
        — useless. Class and dialog text make it actionable."""

        class _Tab:
            async def evaluate(self, js, **kwargs):
                return json.dumps(
                    {
                        "found": True,
                        "point": None,
                        "blocker": {"tag": "DIV", "cls": "fixed inset-0 bg-overlay", "text": ""},
                        "dismissed": False,
                        "dialogText": None,
                        "retry": True,
                    }
                )

            async def send(self, cmd):  # pragma: no cover
                raise AssertionError("must not click while covered")

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        c._ui_delay = 0
        with pytest.raises(GrokAPIError, match="fixed inset-0") as exc:
            asyncio.run(c._submit_hit_test())
        assert "No dialog with a close control" in str(exc.value)
        assert exc.value.retryable is False

    def test_submit_hit_test_raises_naming_the_blocker(self):
        """Still covered after dismissal → fail immediately with the element,
        instead of hanging 30s on a guess."""

        class _Tab:
            async def evaluate(self, js, **kwargs):
                return json.dumps(
                    {
                        "found": True,
                        "point": None,
                        "blocker": {"tag": "DIV", "text": "Text Edit BETA"},
                        "dismissed": False,
                        "retry": True,
                    }
                )

            async def send(self, cmd):  # pragma: no cover - must not be reached
                raise AssertionError("must not click while covered")

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        c._ui_delay = 0
        with pytest.raises(GrokAPIError, match="Text Edit BETA") as exc:
            asyncio.run(c._submit_hit_test())
        assert exc.value.retryable is False

    def test_submit_hit_test_missing_button(self):
        class _Tab:
            async def evaluate(self, js, **kwargs):
                return json.dumps({"found": False})

            async def send(self, cmd):  # pragma: no cover
                raise AssertionError("no button, no click")

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        c._ui_delay = 0
        with pytest.raises(GrokAPIError, match="Could not find"):
            asyncio.run(c._submit_hit_test())

    def test_no_frames_error_reports_evidence_not_a_guess(self):
        """The old message blamed an overlay and pointed at the __aenter__
        OneTrust kill — misleading, since these popups appear mid-session."""
        import inspect

        src = inspect.getsource(GrokClient._submit_image_and_wait)
        # NB: assert on a phrase that lives in ONE literal — the message is
        # built from adjacent f-strings, so longer phrases span line breaks.
        assert "Hit-test at click" in src
        assert "OneTrust" not in src

    def test_select_post_waits_for_an_actionable_page(self):
        """v0.21.7: select_post returned as soon as the URL matched, so callers
        clicked an empty DOM ("Visible inline labels: []"). Every exit now waits
        for the action buttons."""
        import inspect

        src = inspect.getsource(GrokClient.select_post)
        code = " ".join(
            line.split("#")[0] for line in src.splitlines() if not line.strip().startswith("#")
        )
        assert code.count("_wait_for_post_actions") == 3, "all three exits must wait"

    def test_post_actions_wait_is_non_fatal(self):
        """Some pages render a reduced action set — the probe must not raise,
        so the caller's own error stays the clearer one."""

        class _Tab:
            def __init__(self):
                self.calls = 0

            async def evaluate(self, js, **kwargs):
                self.calls += 1
                return False

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        assert asyncio.run(c._wait_for_post_actions(timeout=0.4)) is False
        assert c._tab.calls > 0

    def test_post_actions_wait_returns_once_rendered(self):
        class _Tab:
            def __init__(self):
                self.calls = 0

            async def evaluate(self, js, **kwargs):
                self.calls += 1
                return self.calls >= 2  # not ready, then ready

        c = GrokClient.__new__(GrokClient)
        c._tab = _Tab()
        assert asyncio.run(c._wait_for_post_actions(timeout=5)) is True
        assert c._tab.calls == 2

    def test_no_inert_mode_param(self):
        """v0.21.7: `mode` was accepted by create_video and never read — every
        `mode` in the codebase is Grok's RESPONSE field. Gone, so it warns as
        unknown instead of pretending to switch anything."""
        from grok_web.schema import PARAMS, VIDEO_KEYS

        assert "mode" not in VIDEO_KEYS
        assert "mode" not in PARAMS

    def test_img2vid_never_drives_the_image_aspect_control(self):
        """v0.21.7: the post page's sidebar 'Aspect Ratio' is an IMAGE edit
        (items read '3:2 Photo Print' … '5:2 Banner', it sits with Crop /
        Colors / Remove Background, and it is absent on video posts). Driving it
        from a video param would silently re-frame the user's stored image."""
        import inspect

        src = inspect.getsource(GrokClient.generate_video_from_current)
        assert "宽高比" not in src, "img2vid must not click the image aspect control"
        assert "valid_aspects" not in src, "stale aspect allow-list must be gone"
        assert (
            "aspect_ratio"
            not in inspect.signature(GrokClient.generate_video_from_current).parameters
        )

    def test_animate_rejects_aspect_ratio(self):
        """img2vid output follows the source frame — the param can't work here,
        so it must not be advertised."""
        from grok_web.schema import ANIMATE_IMAGE_KEYS, VIDEO_KEYS

        assert "aspect_ratio" not in ANIMATE_IMAGE_KEYS
        assert "aspect_ratio" in VIDEO_KEYS  # txt2vid / upload2vid still use it

    @pytest.mark.parametrize(
        ("name", "needle"),
        [
            ("animate", "last_frame"),
            ("extend_video", "audio"),
            ("reference_video", "last_frame"),
        ],
    )
    def test_sibling_capability_asymmetry_is_stated(self, name, needle):
        """Rule 4a: say up front which knob a sibling does NOT have."""
        assert needle in _opening(getattr(GrokClient, name))

    def test_animate_documents_new_failure_paths(self):
        doc = inspect.getdoc(GrokClient.animate) or ""
        failure = doc.split("Failure:")[1]
        assert "not offered" in failure and "last_frame" in failure

    def test_menu_is_the_source_of_truth_for_values(self):
        """15s / 1080p exist in Grok's 2026-09 menus: the connector must not
        normalise an unknown value away — select_menu_option raises with the
        offered list instead."""
        import inspect

        src = inspect.getsource(GrokClient.generate_video_from_current)
        assert "not in (6, 10)" not in src and 'not in ("480p", "720p")' not in src
