"""Unit tests for Grok's uploaded-source moderation signal (no creds/browser).

One reader (``_internal.root_user_uploaded``) feeds both the PRE-FLIGHT post
metadata (list_posts / get_post_details) and the POST-HOC video results; one
classifier (``models.classify_video_moderation``) turns it into
``moderation_kind``. Payload shapes are trimmed from live 2026-09 captures of
/rest/media/post/list, /rest/media/post/get and the video NDJSON stream.

Also covers the extension-transport chunked evaluate read that lets a >1 MiB
list_posts page survive ai-dev-browser's bridge message cap.

Live end-to-end runs are tests/integration/test_workflows.py::
test_uploaded_source_preflight_filter and
::test_uploaded_source_status_matches_preflight.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from grok_web import GrokClient
from grok_web._internal import parse_video_ndjson_response, root_user_uploaded
from grok_web.models import (
    PostDetails,
    VideoExtendResult,
    VideoGenerationResult,
    classify_video_moderation,
)


def _client() -> GrokClient:
    return GrokClient.__new__(GrokClient)


class TestReader:
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"isRootUserUploaded": True}, True),
            ({"isRootUserUploaded": False}, False),
            ({}, None),
            ({"isRootUserUploaded": "true"}, None),  # non-bool is not a verdict
            (None, None),
        ],
    )
    def test_root_user_uploaded(self, payload, expected):
        assert root_user_uploaded(payload) is expected


class TestPreflightPostMetadata:
    def test_list_summary_carries_flag(self):
        c = _client()
        image = "MEDIA_POST_TYPE_IMAGE"
        flagged = c._parse_post_summary({"id": "a", "mediaType": image, "isRootUserUploaded": True})
        clean = c._parse_post_summary({"id": "b", "mediaType": image, "isRootUserUploaded": False})
        absent = c._parse_post_summary({"id": "c", "mediaType": image})
        assert flagged.is_root_user_uploaded is True
        assert clean.is_root_user_uploaded is False
        assert absent.is_root_user_uploaded is None  # unknown, not "clean"

    def test_details_flag_is_per_post(self):
        """Live 2026-09 shape: a VIDEO post is flagged while its source IMAGE is
        not — the verdict is per post, so each child keeps its own."""
        c = _client()
        data = {
            "id": "vid",
            "mediaType": "MEDIA_POST_TYPE_VIDEO",
            "isRootUserUploaded": True,
            "originalPostId": "img",
            "images": [
                {"id": "img", "mediaType": "MEDIA_POST_TYPE_IMAGE", "isRootUserUploaded": False}
            ],
            "videos": [
                {"id": "vid", "mediaType": "MEDIA_POST_TYPE_VIDEO", "isRootUserUploaded": True},
                {"id": "vid2", "mediaType": "MEDIA_POST_TYPE_VIDEO", "isRootUserUploaded": True},
            ],
        }
        d = c._parse_post_details(data, "vid")
        assert d.is_root_user_uploaded is True
        assert {ch.id: ch.is_root_user_uploaded for ch in d.children} == {
            "img": False,
            "vid2": True,
        }

    def test_all_images_root_keeps_flag(self):
        d = PostDetails(
            id="root",
            mode="unknown",
            media_type="MEDIA_POST_TYPE_IMAGE",
            is_root_user_uploaded=True,
        )
        assert d.all_images[0].is_root_user_uploaded is True


class TestModerationKind:
    @pytest.mark.parametrize(
        ("moderated", "uploaded", "expected"),
        [
            (False, False, None),
            (False, True, None),  # strict path but it passed — nothing to classify
            (True, True, "uploaded_source"),
            (True, False, "standard"),
            (True, None, "standard"),
        ],
    )
    def test_classifier(self, moderated, uploaded, expected):
        assert classify_video_moderation(moderated, uploaded) == expected

    def test_ndjson_to_status(self):
        """Live 2026-09 NDJSON shape: moderated + isRootUserUploaded → the hard
        stop, with no caller-side flag combination."""
        body = json.dumps(
            {
                "result": {
                    "streamingVideoGenerationResponse": {
                        "videoId": "v",
                        "progress": 100,
                        "moderated": True,
                        "isRootUserUploaded": True,
                    }
                }
            }
        )
        r = parse_video_ndjson_response(body, parent_post_id="p", statsig_id="s")
        assert r.moderation_kind == "uploaded_source"
        # serialized too — pool / JSON consumers read model_dump()
        assert r.model_dump()["moderation_kind"] == "uploaded_source"

    def test_tracks_verify_final_update(self):
        r = VideoGenerationResult(video_id="v", parent_post_id="p", is_root_user_uploaded=True)
        assert r.moderation_kind is None
        r.moderated = True  # what verify_final does on a post-render verdict
        assert r.moderation_kind == "uploaded_source"

    def test_extend_result(self):
        r = VideoExtendResult(video_id="v", source_video_id="s", parent_post_id="s", moderated=True)
        assert r.moderation_kind == "standard"


class _FakePage:
    """Python stand-in for the page side of GrokClient._evaluate_large_result:
    the stash call stores the response; slice calls answer '<end>:<slice>'."""

    _STASH = re.compile(r'window\["(__gwc_result_\w+)"\] = s;')
    _SLICE = re.compile(r'\}\)\("(__gwc_result_\w+)", (\d+), (\d+)\)$')
    _DELETE = re.compile(r'delete window\["(__gwc_result_\w+)"\]')

    def __init__(self, response_text: str):
        self.response_text = response_text
        self.stash: dict[str, str] = {}
        self.slice_calls = 0

    async def evaluate(self, js: str, **kwargs):
        if "localStorage" in js:  # _api_request's statsig lookup
            return ""
        if m := self._STASH.search(js):
            self.stash[m.group(1)] = self.response_text
            return str(len(self.response_text))
        if m := self._SLICE.search(js):
            self.slice_calls += 1
            s, a, n = self.stash[m.group(1)], int(m.group(2)), int(m.group(3))
            e = min(a + n, len(s))
            return f"{e}:{s[a:e]}"
        if m := self._DELETE.fullmatch(js):
            self.stash.pop(m.group(1), None)
            return True
        raise AssertionError(f"unexpected evaluate: {js[:120]}")


class TestExtensionChunkedRead:
    def test_list_posts_over_extension_reassembles_large_page(self):
        """A list page far larger than one slice (the live one is >1 MiB) comes
        back intact and parsed — flags included — over the extension transport."""
        posts = [
            {
                "id": f"p{i}",
                "mediaType": "MEDIA_POST_TYPE_IMAGE",
                "isRootUserUploaded": i % 3 == 0,
                "prompt": '雪山 "snow" \\ 🏔️ ' * 5,
            }
            for i in range(40)
        ]
        body = json.dumps({"posts": posts, "nextCursor": ""}, ensure_ascii=False)
        page = _FakePage(json.dumps({"status": 200, "body": body}, ensure_ascii=False))
        c = _client()
        c._tab = page
        c._extension_mode = True
        c._EXTENSION_EVAL_CHUNK_CHARS = 257

        out = asyncio.run(c.list_posts(limit=40, source="favorites"))

        assert [p.id for p in out] == [f"p{i}" for i in range(40)]
        assert [p.is_root_user_uploaded for p in out] == [i % 3 == 0 for i in range(40)]
        assert out[0].prompt_preview.startswith('雪山 "snow" \\ 🏔️')
        assert page.slice_calls > 1  # really chunked
        assert page.stash == {}  # page-side stash released

    def test_evaluate_string_routes_every_page_read(self):
        """v0.21.6: ONE wrapper decides chunked-vs-one-shot, so the download and
        ref-upload paths survive the bridge cap too (a video's base64 is MBs)."""
        page = _FakePage('{"ok": true, "b64": "AAAA"}')
        c = _client()
        c._tab = page
        c._extension_mode = True
        c._EXTENSION_EVAL_CHUNK_CHARS = 8

        out = asyncio.run(c._evaluate_string("(async () => 'x')()"))

        assert out == '{"ok": true, "b64": "AAAA"}'
        assert page.slice_calls > 1  # sliced, not handed over in one message
        assert page.stash == {}

    def test_evaluate_string_is_one_shot_on_cdp(self):
        calls: list[str] = []

        class _Tab:
            async def evaluate(self, js, **kwargs):
                calls.append(js)
                return '{"ok": true}'

        c = _client()
        c._tab = _Tab()
        assert asyncio.run(c._evaluate_string("(async () => 'x')()")) == '{"ok": true}'
        assert len(calls) == 1 and "__gwc_result_" not in calls[0]

    def test_cdp_transport_stays_one_shot(self):
        """The default CDP transport keeps its single evaluate (no stash/slices)."""
        calls: list[str] = []

        class _Tab:
            async def evaluate(self, js, **kwargs):
                calls.append(js)
                if "localStorage" in js:
                    return ""
                posts = [{"id": "p", "isRootUserUploaded": True}]
                return json.dumps({"status": 200, "body": json.dumps({"posts": posts})})

        c = _client()
        c._tab = _Tab()
        out = asyncio.run(c.list_posts(limit=1, source="favorites"))
        assert out[0].is_root_user_uploaded is True
        assert not any("__gwc_result_" in js for js in calls)
