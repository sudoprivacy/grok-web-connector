# Grok Web Connector

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Python client for [Grok Imagine](https://grok.com/imagine) — browser automation powered by [ai-dev-browser](https://github.com/sudoprivacy/ai-dev-browser).

> **Note**: This is an unofficial community project. It is not affiliated with or endorsed by xAI.

## Features

- **Image generation** — txt2img, image editing
- **Video generation** — txt2vid, img2vid, upload2vid, extend, upgrade
- **Post management** — list, read, favorite, delete
- **Batch processing** — parallel workers via `BrowserWorkerPool`
- **Auto-auth** — browser-driven login, cookie persistence
- **Moderation detection** — rate-limit & quota banner recognition
- **xAI REST API backend** — direct API access without a browser via `XAIClient`

## Requirements

- Python 3.10+
- Chrome / Chromium browser
- A [Grok](https://grok.com) account

## Install

```bash
pip install git+https://github.com/sudoprivacy/grok-web-connector.git
```

## Quick Start

```python
from grok_web import get_client

async with get_client() as client:
    # Read
    posts = await client.list_posts(limit=10)
    details = await client.get_post_details(post_id)

    # Video (mode auto-detected from images)
    await client.create_video({"prompt": "a cat dancing"})  # txt2vid
    await client.create_video({"images": ["post:" + pid], "prompt": "zoom in"})  # img2vid
    await client.create_video({"images": ["./frame.jpg"], "prompt": "orbit @1"})  # upload2vid

    # Extend / upgrade existing video
    await client.extend_video({"video_id": vid, "prompt": "continue the motion"})
    await client.upgrade_video(vid)  # upscale to HD

    # Image
    await client.create_image({"prompt": "sunset over mountains"})
    await client.edit_image({"post_id": pid, "edit_prompt": "add wings"})
```

## Uploaded-source moderation (hard stop)

Grok routes some sources through stricter "uploaded photo" moderation — even when nothing was uploaded. The verdict is on the post itself, so filter **before** a batch and branch on the classified status after:

```python
posts = await client.list_posts(limit=200)
sources = [p for p in posts if not p.is_root_user_uploaded]  # skip strict-path sources

result = await client.animate({"frame": f"post:{sources[0].id}", "prompt": "slow zoom"})
if result.moderation_kind == "uploaded_source":
    ...  # hard stop: retrying this source won't help
elif result.moderation_kind == "standard":
    ...  # ordinary (noisy) moderation: a retry can pass
```

## Errors

Every exception subclasses `GrokError` and carries `retryable` (`True` / `False` / `None` = unknown). Branch on it, not on the message:

```python
from grok_web.exceptions import GrokError, GrokAuthError, GrokQuotaExceededError

try:
    result = await client.animate({"frame": f"post:{pid}", "prompt": "slow zoom"})
except (GrokQuotaExceededError, GrokAuthError):
    raise  # stop the account's batch; restore credits or authentication first
except GrokError as e:
    if e.retryable is False:
        ...  # change the input or stop: the same call won't succeed
```

`create_image` also detects exhausted media credits in the server's generation
response, including when no quota banner appears. Catch `GrokQuotaExceededError`
before its parent `GrokRateLimitError`; quota exhaustion stops the account's batch,
while a transient rate limit requires a global backoff. `retryable=None` means
the cause is unknown and needs inspection before another attempt.

## Auth

Automatic. First run opens browser for login, cookies saved to `~/.grok-config.json`. Subsequent runs reuse cookies.

```bash
python -m grok_web.auth_manager status   # check
python -m grok_web.auth_manager clear    # reset
```

## API

All public methods are on `GrokClient` (`grok_web/client.py`). Key ones:

| Category | Methods |
|----------|---------|
| Read | `list_posts`, `get_post_details`, `get_asset_file_size`, `validate_auth`, `match_local_video` |
| Video | `create_video(params)`, `extend_video`, `upgrade_video`, `download_video`, `delete_video` |
| Image | `create_image(params)`, `edit_image(params)`, `get_thumbnails`, `select_thumbnail` |
| Social | `favorite_post`, `unfavorite_post`, `like_post`, `dislike_post` |
| Navigation | `find_root_post`, `get_image_video_map`, `get_video_thumbnails` |

Generation methods take a `params: dict` — see `grok_web/schema.py` for available keys (`VIDEO_KEYS`, `IMAGE_KEYS`, `EDIT_KEYS`).

## Batch Processing

```python
from grok_web import BrowserWorkerPool

async with BrowserWorkerPool(num_workers=3) as pool:
    job_id = await pool.submit("create_video", {"images": ["post:" + pid], "prompt": "orbit"})
    results = await pool.wait()
```

## REST API Backend

For direct API access without a browser (requires [xAI API key](https://console.x.ai)):

```python
from grok_web import get_api_client

async with get_api_client() as client:
    result = await client.create_image(
        {
            "prompt": "a cat",
            "model": "grok-imagine-image",
        }
    )
    video = await client.create_video(
        {
            "prompt": "a cat dancing",
            "model": "grok-imagine-video",
        }
    )
```

Set `XAI_API_KEY` as an environment variable, or add `"xai_api_key"` to `~/.grok-config.json`.

Both backends return the same result types, enabling A/B comparison:

```python
async with get_client() as browser, get_api_client() as api:
    b = await browser.create_image({"prompt": p})
    a = await api.create_image({"prompt": p, "model": "grok-imagine-image"})
    print(f"Browser moderated: {b.moderated_count}, API moderated: {a.moderated_count}")
```

## Project Structure

```
grok_web/
    client.py          # GrokClient — browser-based API methods
    xai_client.py      # XAIClient — xAI REST API backend (no browser)
    schema.py          # SSOT param definitions (add new Grok params here)
    prompt_parser.py   # @N image reference parsing
    models.py          # Pydantic response models
    exceptions.py      # GrokError hierarchy (auth, rate-limit, quota, etc.)
    actions/           # Atomic UI operations (ax_tree-first)
    pool/              # BrowserWorkerPool
```

## Contributing

```bash
git clone https://github.com/sudoprivacy/grok-web-connector.git
cd grok-web-connector
pip install -e ".[dev]"
pre-commit install
pytest
```

## License

MIT
