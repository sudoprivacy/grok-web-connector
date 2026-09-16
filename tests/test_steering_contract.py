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

    def test_menu_is_the_source_of_truth_for_values(self):
        """15s / 1080p exist in Grok's 2026-09 menus: the connector must not
        normalise an unknown value away — select_menu_option raises with the
        offered list instead."""
        import inspect

        src = inspect.getsource(GrokClient.generate_video_from_current)
        assert "not in (6, 10)" not in src and 'not in ("480p", "720p")' not in src
