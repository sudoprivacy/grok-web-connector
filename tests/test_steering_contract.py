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
import logging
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


class TestTxt2vidIgnoredOptionsWarn:
    def _client(self):
        c = GrokClient.__new__(GrokClient)
        c._create_video_from_text = AsyncMock(
            return_value=VideoGenerationResult(video_id="v", parent_post_id="v", duration_s=10)
        )
        c.get_post_details = AsyncMock(return_value=PostDetails(id="v", mode="unknown"))
        return c

    def test_warns_when_duration_or_resolution_passed(self, caplog):
        c = self._client()
        with caplog.at_level(logging.WARNING):
            asyncio.run(c.create_video({"prompt": "a cat", "duration": "6s", "resolution": "480p"}))
        assert "duration, resolution not applied on the text-only path" in caplog.text

    def test_silent_when_not_passed(self, caplog):
        c = self._client()
        with caplog.at_level(logging.WARNING):
            asyncio.run(c.create_video({"prompt": "a cat"}))
        assert "not applied on the text-only path" not in caplog.text
