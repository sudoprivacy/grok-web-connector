"""Server rejection parsing and the submit/capture boundary."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_dev_browser import cdp

from grok_web import GrokClient
from grok_web._internal import parse_generation_error
from grok_web.exceptions import GrokAPIError, GrokQuotaExceededError

QUOTA = "You've used up your media generation credits."


@pytest.mark.parametrize(
    "payload",
    [
        {"result": {"response": {"error": {"message": QUOTA}}}},
        {
            "result": {
                "response": {"modelResponse": {"metadata": {"stream_errors": [{"message": QUOTA}]}}}
            }
        },
        {"error": {"message": QUOTA}},
    ],
)
def test_explicit_server_quota_is_terminal(payload):
    error = parse_generation_error(json.dumps(payload))
    assert isinstance(error, GrokQuotaExceededError)
    assert error.retryable is False
    assert QUOTA in str(error)
    assert "Stop this account" in str(error)


def test_quota_wins_over_another_error_in_same_stream():
    body = "\n".join(
        [
            "malformed line",
            json.dumps({"error": {"message": "other failure"}}),
            json.dumps({"result": {"response": {"error": {"message": QUOTA}}}}),
        ]
    )
    assert isinstance(parse_generation_error(body), GrokQuotaExceededError)


def test_pretty_json_response():
    body = json.dumps({"error": {"message": QUOTA}}, indent=2)
    assert isinstance(parse_generation_error(body), GrokQuotaExceededError)


@pytest.mark.parametrize(
    "payload",
    [
        {"result": {"userResponse": {"message": QUOTA}}},
        {"result": {"response": {"modelResponse": {"message": QUOTA}}}},
        {"result": {"response": {"token": QUOTA}}},
        {"result": {"response": {"modelResponse": {"generatedImageUrls": ["image.jpg"]}}}},
        {"result": None},
        {"result": {"response": {"modelResponse": {"metadata": {"stream_errors": "bad shape"}}}}},
        [],
    ],
)
def test_regular_content_does_not_report_quota(payload):
    assert parse_generation_error(json.dumps(payload)) is None


def test_other_server_error_preserves_message_and_unknown_retryability():
    error = parse_generation_error(json.dumps({"error": {"message": "Generation unavailable"}}))
    assert type(error) is GrokAPIError
    assert error.retryable is None
    assert "Generation unavailable" in str(error)


class NetworkTab:
    """Delivers CDP events to the real CDPMonitor (no patched monitor)."""

    def __init__(self, body):
        self.body = body
        self.encoded = False
        self.handlers = {}
        self.body_reads = 0
        self.evaluate = AsyncMock(return_value="")

    def add_handler(self, event_type, handler):
        self.handlers.setdefault(event_type, []).append(handler)

    async def emit(self, event_type, event):
        for handler in self.handlers.get(event_type, []):
            await handler(event)

    async def send(self, command):
        method = next(command)["method"]
        if method == "Network.getResponseBody":
            self.body_reads += 1
            return (
                base64.b64encode(self.body.encode()).decode() if self.encoded else self.body,
                self.encoded,
            )

    async def response(self, method="POST", url="https://grok.com/rest/app-chat/conversations/new"):
        await self.emit(
            cdp.network.RequestWillBeSent,
            SimpleNamespace(
                request_id=cdp.network.RequestId("request"),
                request=SimpleNamespace(url=url, method=method, headers={}),
            ),
        )
        await self.emit(
            cdp.network.LoadingFinished,
            SimpleNamespace(request_id=cdp.network.RequestId("request")),
        )


def client_with_tab(body):
    client = GrokClient.__new__(GrokClient)
    client._tab = NetworkTab(body)
    client._classify_submit_block = AsyncMock(return_value=None)
    return client


@pytest.mark.parametrize("prior_jobs", [{}, {"old": {"progress": 100}}])
@pytest.mark.parametrize("encoded", [False, True])
async def test_capture_armed_before_click_quota_stops_first_and_repeat_batch(prior_jobs, encoded):
    client = client_with_tab(json.dumps({"result": {"response": {"error": {"message": QUOTA}}}}))
    client._tab.encoded = encoded

    async def submit():
        await client._tab.response()
        return {"point": {"x": 10, "y": 10}}

    client._submit_hit_test = AsyncMock(side_effect=submit)
    with pytest.raises(GrokQuotaExceededError) as exc:
        await client._submit_image_and_wait({"jobs": prior_jobs})
    assert exc.value.retryable is False
    client._submit_hit_test.assert_awaited_once()
    client._classify_submit_block.assert_not_awaited()
    client._tab.evaluate.assert_not_awaited()
    assert client._tab.body_reads == 1
    # Even if CDP delivers more events later, the exited capture is inactive.
    await client._tab.response()
    assert client._tab.body_reads == 1


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", "https://grok.com/rest/app-chat/conversations/new"),
        ("POST", "https://grok.com/rest/unrelated"),
    ],
)
async def test_unrelated_responses_cannot_poison_success(method, url):
    client = client_with_tab(json.dumps({"error": {"message": QUOTA}}))
    captured = {"jobs": {}}

    async def submit():
        await client._tab.response(method=method, url=url)
        captured["jobs"]["new"] = {"progress": 1}
        return {"point": {"x": 10, "y": 10}}

    client._submit_hit_test = submit
    await client._submit_image_and_wait(captured)
    assert captured["submit_ts_ns"] > 0
    assert client._tab.body_reads == 0


async def test_old_jobs_do_not_hide_a_repeat_submit_timeout():
    client = client_with_tab("")
    client._submit_hit_test = AsyncMock(return_value={"point": {"x": 10, "y": 10}})
    with pytest.raises(GrokAPIError, match="no new WebSocket") as exc:
        await client._submit_image_and_wait({"jobs": {"old": {"progress": 100}}}, timeout=0)
    assert exc.value.retryable is None


async def test_server_failure_beats_ui_guess():
    client = client_with_tab(json.dumps({"error": {"message": "Generation unavailable"}}))

    async def submit():
        await client._tab.response()
        return {"point": {"x": 10, "y": 10}}

    client._submit_hit_test = submit
    with pytest.raises(GrokAPIError, match="Generation unavailable") as exc:
        await client._submit_image_and_wait({"jobs": {}})
    assert exc.value.retryable is None
    client._classify_submit_block.assert_not_awaited()
