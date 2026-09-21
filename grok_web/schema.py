"""SSOT parameter definitions for Grok Web Connector APIs.

Every parameter description string exists exactly once here.
Docstrings, CLI --help, and error messages all derive from PARAMS.

Update path when Grok changes: edit one entry in PARAMS →
docstrings, --help, validation errors all update automatically.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# =============================================================================
# Layer 1: Parameter definitions (each string written ONCE)
# =============================================================================

PARAMS: dict[str, dict[str, Any]] = {
    "images": {
        "desc": (
            "Image references. Each entry is a local file path, "
            "'post:<uuid>' (an existing Grok image post — connector "
            "downloads the media and re-uploads as a ref), 'video:<uuid>' "
            "(only for create_video → triggers video-extend), "
            "'file:<uuid>' (only for create_video → previously uploaded "
            "via client.upload_images, skips re-upload), or 'ref:<uuid>' "
            "(only for create_video → a saved reference from "
            "create_reference; keeps a character/subject consistent, "
            "in-Grok / low-moderation, no re-upload). \n\n"
            "**Per-method semantics**:\n"
            "  • create_video: post: → img2vid (single source); video: → "
            "video-extend (single source); ref: → reference-conditioned "
            "video (one or more; consistent character, NO starting image); "
            "file:/local paths → upload2vid with @N marker support.\n"
            "  • create_image: Grok-native 'post:<image_id>' (or bare "
            "image_id) refs are in-Grok img2img by id, NO re-upload (low mod). "
            "ONE ref = img2img from it; MULTIPLE all-Grok refs = compose them "
            "(needs a warmed session — do a create_video first, else raises a "
            "warming hint). Local files (or a Grok+local mix) upload as refs; "
            "@N in prompt maps to images[N-1]. Empty/omitted = txt2img. "
            "'ref:<id>' (saved Reference) is rejected — video-only.\n"
            "  • edit_image: images[0] is the post being edited (must be "
            "post:<uuid>); images[1:] are reference images. @1 = source, "
            "@2..@N+1 = refs. 'ref:<id>' is rejected — references are "
            "video-only.\n"
            "  • upload_images: each entry must be a local path."
        ),
        "type": "list[str]",
    },
    # --- v0.20 role-explicit source params (replace the overloaded `images`) ---
    "source": {
        "desc": (
            "ONE source image for img2img / animate — a Grok-native "
            "'post:<image_id>' (or a bare image_id; in-Grok, no re-upload, low "
            "moderation) or a local file path (uploaded)."
        ),
        "type": "str",
    },
    "sources": {
        "desc": (
            "TWO OR MORE Grok-native images to compose into one — each a "
            "'post:<image_id>' or bare image_id. In-Grok (no re-upload)."
        ),
        "type": "list[str]",
    },
    "frame": {
        "desc": (
            "ONE starting image for a video (img2vid) — a Grok-native "
            "'post:<image_id>' (or bare image_id) or a local file path."
        ),
        "type": "str",
    },
    "references": {
        "desc": (
            "Saved Reference id(s) (from create_reference) to condition a video "
            "on — keeps a character/subject consistent. Video-only."
        ),
        "type": "list[str]",
    },
    "prompt": {
        "desc": "Text prompt. Use @1, @2... to reference images by position in 'images' list.",
        "type": "str",
    },
    "resolution": {
        "desc": (
            "Video resolution: '480p', '720p', '1080p'. Grok's composer menu is "
            "the source of truth — an unoffered value raises with the list it does offer."
        ),
        "type": "str",
        "default": "720p",
    },
    "duration": {
        "desc": (
            "Video duration: '6s', '10s', '15s' (video-extend offers '6s' / '10s'). "
            "Grok's composer menu is the source of truth — an unoffered value raises "
            "with the list it does offer."
        ),
        "type": "str",
        "default": "10s",
    },
    "audio": {
        "desc": (
            "Generate the video with audio. Grok's composer defaults to on and "
            "REMEMBERS the last choice, so this is applied on every call; pass "
            "False for a silent video."
        ),
        "type": "bool",
        "default": True,
    },
    "last_frame": {
        "desc": (
            "Local image path to END the video on (img2vid only): Grok's 'Add last "
            "frame' slot. It is UPLOADED, which puts the generation on Grok's "
            "stricter uploaded-photo moderation path (see is_root_user_uploaded)."
        ),
        "type": "str",
    },
    "aspect_ratio": {
        "desc": (
            "Aspect ratio, or an alias ('portrait' / 'landscape' / 'square' / 'auto'). "
            "The offered set is PER COMPOSER and Grok's menu is the source of truth — "
            "an unoffered value raises with the list it does offer (home composer, "
            "2026-09: Auto / 2:3 / 3:2 / 1:1 / 9:16 / 16:9). NOT available on img2vid: "
            "that video follows its source frame."
        ),
        "type": "str",
        "default": "2:3",
    },
    "preset": {
        "desc": "Video style: 'normal', 'fun', 'spicy'.",
        "type": "str",
    },
    "timeout": {
        "desc": (
            "Max seconds to wait for generation. Per-endpoint defaults: "
            "create_image / edit_image = 300 (image gen is fast); "
            "create_video / extend_video = 600 (img2vid under queue "
            "pressure or NSFW routing regularly needs >300s); "
            "select_post = 6.0 (sidebar-correction wait, not page-load). "
            "If create_video / extend_video returns with ``in_progress=True`` "
            "you can resume polling via "
            "``client.wait_for_video_completion({'video_id': ..., 'timeout': N})`` "
            "without re-submitting the job."
        ),
        "type": "int",
        "default": 300,
    },
    "wait_for_video": {
        "desc": (
            "DEPRECATED (v0.21.6, txt2vid only): Grok streams the video inline and the "
            "stream is where video_id comes from, so the call always waits for it. "
            "Passing False only logs a warning."
        ),
        "type": "bool",
        "default": True,
    },
    "verify_final": {
        "desc": (
            "After generation, confirm post-render moderation via REST and "
            "OR the verdict into result.moderated. Grok moderates twice — "
            "once on the prompt/refs (reflected in the immediate response) "
            "and again after the video renders. Adds ~150ms. For finer "
            "control call client.check_video_moderated(video_id) directly."
        ),
        "type": "bool",
        "default": False,
    },
    "min_success": {
        "desc": "Minimum non-moderated images needed.",
        "type": "int",
        "default": 1,
    },
    "quality": {
        "desc": (
            "Generation quality tier: 'speed' (faster, lower quality, default "
            "— the '速度' chip) or 'quality'/'v2' (slower, higher fidelity — the "
            "'质量 (v2.0)' chip, Grok Imagine's 2026-08 Image 2.0 model, its "
            "most powerful). Grok added this toggle in 2026-04 and renamed the "
            "high tier to '(v2.0)' in 2026-08; the connector matches the chip "
            "by label prefix. Unknown values pass through with a warning. "
            "ACCUMULATION DIFFERS BY TIER (handled internally — you always just "
            "set min_success): 'speed' streams into an infinite-scroll gallery; "
            "'quality'/'v2' deliver a FIXED batch (~4) per submit with no "
            "infinite-scroll, so the connector re-submits the prompt per batch "
            "to reach min_success."
        ),
        "type": "str",
        "default": "speed",
    },
    "max_scroll": {
        "desc": (
            "Cap on how many extra 'load-more' rounds to do to reach "
            "min_success. On 'speed' this is the max gallery-scroll attempts; "
            "on 'quality'/'v2' (fixed ~4-image batches, no infinite-scroll) it "
            "is the max number of prompt RE-SUBMITS (each yields one more "
            "batch). Either way the loop stops early once min_success is met."
        ),
        "type": "int",
        "default": 5,
    },
    "auto_favorite": {
        "desc": (
            "Auto-favorite the first N gallery images as persistent "
            "posts on the user's grok.com account. Default 0 — "
            "generated images already come back as ephemeral CDN URLs "
            "(result.images[].image_url, durable) without any account "
            "modification; setting N>=1 ALSO persists the first N as "
            "real favorites so they get a post_id usable in "
            "edit_image / create_video({'images': ['post:<uuid>']}). "
            "WARNING: this mutates grok.com account state — every "
            "favorite is visible in the user's favorites list and "
            "counts toward moderation history. Prefer keeping the "
            "default 0 for batch generation / smoke tests / CI / "
            "NSFW-adjacent exploration; opt in only when you need a "
            "post_id downstream. JSON/CLI equivalent of "
            "thumbnail_selector=auto_favorite_first_n(N)."
        ),
        "type": "int",
        "default": 0,
    },
    "thumbnail_selector": {
        "desc": (
            "ADVANCED / Python-only. Callable hook run after image "
            "generation completes; use for human-in-the-loop flows "
            "(signal_file_selector, timeout_selector) or custom "
            "selection logic. For JSON/CLI batch use, prefer "
            "auto_favorite. When both are set, thumbnail_selector "
            "wins. JSON values (dict/str) are ignored with a warning."
        ),
        "type": "callable",
    },
    "post_id": {
        "desc": "Target post UUID (for edit_image).",
        "type": "str",
    },
    "edit_prompt": {
        "desc": "Edit instruction (e.g., 'add sunglasses').",
        "type": "str",
    },
    "video_id": {
        "desc": "Target video UUID to extend (for extend_video).",
        "type": "str",
    },
    "seed_start": {
        "desc": (
            "Seconds from the start of the source video where the extension "
            "should seed. Video-extend only — requires 'video:<uuid>' ref in "
            "images (dict API) or use of client.extend_video. Grok anchors a "
            "fixed-length seed window at this position and generates "
            "'duration' more seconds after it. **Omitting (None)** pins the "
            "seed at video_id's own chain tail, which makes consecutive "
            "calls on the same video_id produce parallel branches (fanout) "
            "rather than silently walking Grok's chain tail. For serial "
            "extension, pass video_id=previous_result.video_id on each "
            "iteration. The drag is pixel-based so the actual value may "
            "drift slightly — see VideoExtendResult.seed_start_actual for "
            "what landed (UI shows integer seconds; internal precision is "
            "~0.01s). Valid range: 0 to source_video.duration. As of "
            "2026-04 the seed-window length is fixed at '6s' or '10s' per "
            "the 'duration' field; a future Grok revision may extend this "
            "set — the library passes unknown duration values through with "
            "a warning."
        ),
        "type": "float",
    },
    "preserve_source_favorite_state": {
        "desc": (
            "Opt-in cleanup of Grok's silent auto-favoriting on "
            "create_video / extend_video. When the UI click fires "
            "('制作视频' / '扩展'), Grok appends the source post/video "
            "to the user's favorites on each call — batches of N "
            "generations leave N-ish duplicate entries in the "
            "favorites tab. Setting this to True asks the connector "
            "to snapshot the source's favorite state before the call "
            "and revert AFTER (only when the source was confirmed "
            "NOT favorited pre-call — a revert in the other case "
            "risks removing a favorite the user placed themselves). "
            "Defaults to False to satisfy the mutation-opt-in rule: "
            "the connector never writes to the favorites list unless "
            "the caller explicitly asks."
        ),
        "type": "bool",
        "default": False,
    },
    "output_path": {
        "desc": (
            "Local destination path for download_video. Existing files "
            "are overwritten; parent directory must already exist. Accepts "
            "str or pathlib.Path."
        ),
        "type": "str | Path",
    },
    "prefer_hd": {
        "desc": (
            "If True (default), download_video prefers hdMediaUrl when "
            "available, falling back to mediaUrl. Set False to force the "
            "smaller mediaUrl asset."
        ),
        "type": "bool",
        "default": True,
    },
    "poll_interval": {
        "desc": (
            "Seconds between REST polls in wait_for_video_completion. "
            "Default 5.0; lower values poll faster (and burn more quota), "
            "higher values cost more wall-clock latency on the success edge."
        ),
        "type": "float",
        "default": 5.0,
    },
    # --- xAI REST API params (used by XAIClient, not GrokClient) ---
    "model": {
        "desc": (
            "xAI model name. Image: 'grok-imagine-image' ($0.02) or "
            "'grok-imagine-image-quality' ($0.05). Video: 'grok-imagine-video' "
            "($0.05/s) or 'grok-imagine-video-1.5' ($0.08/s)."
        ),
        "type": "str",
    },
    "output_count": {
        "desc": "Number of images to generate per request (1-10).",
        "type": "int",
        "default": 4,
    },
    "response_format": {
        "desc": "Image response format: 'url' (CDN link) or 'b64_json' (base64-encoded).",
        "type": "str",
        "default": "url",
    },
    # --- Agent Mode canvas params (GrokAgentClient canvas tools) ---
    "image_count": {
        "desc": (
            "Number of images to generate on the canvas (1-4). "
            "Maps to the 图像数量 (Image Count) selector in the "
            "canvas generate-image prompt UI."
        ),
        "type": "int",
        "default": 2,
    },
    "canvas_text": {
        "desc": "Text content to place on the canvas via the 文本 (Text) tool.",
        "type": "str",
    },
    "file_path": {
        "desc": (
            "Local file path for canvas_upload_image. The file is "
            "uploaded via the 上传图片 toolbar button's file input."
        ),
        "type": "str",
    },
    # --- Agent Mode params (GrokAgentClient) ---
    "message": {
        "desc": (
            "Text to send to the Agent Mode conversation. This is the "
            "natural-language prompt — equivalent to 'prompt' in other "
            "methods but named 'message' to match Agent Mode's chat UX."
        ),
        "type": "str",
    },
    "session_url": {
        "desc": (
            "Conversation URL to resume (e.g. 'https://grok.com/imagine/"
            "agent/...'). Omit for a new conversation. Returned in "
            "AgentResponse.session_url after each send()."
        ),
        "type": "str",
    },
    "wait_for_images": {
        "desc": (
            "Wait for image generation to complete before returning. "
            "When True (default), send() blocks until all canvas images "
            "stabilize. When False, returns as soon as the text response "
            "is ready — image_urls may be empty or partial."
        ),
        "type": "bool",
        "default": True,
    },
    "agent_model": {
        "desc": (
            "Agent Mode model selection: 'grok-composer-2.5' or 'grok-4.2'. "
            "Omit to use whichever model is currently selected in the UI. "
            "Setting this opens the model dropdown and picks the target."
        ),
        "type": "str",
    },
    # --- 2026-06 inline-button-era params (animate_post / regenerate_post) ---
    "animate_mode": {
        "desc": (
            "Which 动画 / Animate submenu item to click on the source "
            "post page (2026-06 UI). One of:\n"
            "  • 'quick' → 快速动画化 (fastest, normal style, ignores prompt)\n"
            "  • 'spicy' → 火辣 (spicy-mode img2vid, ignores prompt)\n"
            "  • 'add_prompt' → 添加提示 (opens video composer; "
            "uses the 'prompt' field)\n"
            "Omit to auto-infer: 'add_prompt' when prompt is provided, "
            "else 'quick'."
        ),
        "type": "str",
    },
    # --- 2026-08 References (create_reference / list_references) ---
    "title": {
        "desc": (
            "Reference name. This becomes the @handle you mention in prompts "
            "(Grok shows 'Type @<title> to use this reference')."
        ),
        "type": "str",
    },
    "category": {
        "desc": (
            "Reference category: 'character' (default), 'outfit', 'product', "
            "or 'scene'. Maps to Grok's MEDIA_REFERENCE_KIND_<CATEGORY>."
        ),
        "type": "str",
        "default": "character",
    },
    "description": {
        "desc": "Optional free-text description of the reference.",
        "type": "str",
        "default": "",
    },
    # --- 2026-08 precise_edit (region/mask inpaint) ---
    "region": {
        "desc": (
            "The region to edit (masked inpaint). Either a segment dict from "
            "get_segments (its bounding box is used as the region), or a "
            "normalized box [x1, y1, x2, y2] with values in 0-1 (fractions of "
            "image width/height). Only this region changes; the rest of the "
            "image is preserved."
        ),
        "type": "dict | list[float]",
    },
}

# =============================================================================
# Layer 2: API schemas (references to PARAMS keys)
# =============================================================================

VIDEO_KEYS = [
    "images",
    "prompt",
    "resolution",
    "duration",
    "aspect_ratio",
    "preset",
    "seed_start",
    "timeout",
    "wait_for_video",
    "verify_final",
    "preserve_source_favorite_state",
    "audio",
    "last_frame",
]

# Keys accepted by extend_video() — keyword args rather than a dict, but
# the docstring is still generated from this list for SSOT consistency.
EXTEND_KEYS = [
    "video_id",
    "seed_start",
    "duration",
    "prompt",
    "timeout",
    "preserve_source_favorite_state",
]

IMAGE_KEYS = [
    "images",
    "prompt",
    "aspect_ratio",
    "quality",
    "min_success",
    "max_scroll",
    "timeout",
    "auto_favorite",
    "thumbnail_selector",
]

# v0.20 role-explicit generation methods (single-purpose; replace the
# overloaded `images=` on create_image/create_video — see docs/API_v0.20_redesign.md).
IMG2IMG_KEYS = [
    "source",
    "prompt",
    "aspect_ratio",
    "quality",
    "timeout",
]

COMPOSE_KEYS = [
    "sources",
    "prompt",
    "aspect_ratio",
    "quality",
    "timeout",
]

ANIMATE_IMAGE_KEYS = [
    "frame",
    "prompt",
    "resolution",
    "duration",
    "preset",
    "timeout",
    "wait_for_video",
    "verify_final",
    "audio",
    "last_frame",
]

REFERENCE_VIDEO_KEYS = [
    "references",
    "prompt",
    "resolution",
    "duration",
    "aspect_ratio",
    "timeout",
    "audio",
]

EDIT_KEYS = [
    # Canonical (v0.18.0+) — semi-structured prompt + images
    "prompt",
    "images",
    # Legacy aliases (deprecated v0.18.0, removed v0.19.0)
    "post_id",
    "edit_prompt",
    "timeout",
]

UPLOAD_KEYS = [
    "images",
]

# Keys accepted by create_reference({...}). `images` = 1+ subject images,
# each an in-Grok Grok image id ('post:<id>' or a bare image_id/asset id) —
# a Grok image_id IS a valid assetId, so this stays in-Grok (no upload).
REFERENCE_KEYS = [
    "images",
    "title",
    "category",
    "description",
]

# Keys accepted by precise_edit({...}) — region-scoped ("精确编辑") inpaint.
PRECISE_EDIT_KEYS = [
    "images",
    "prompt",
    "region",
    "timeout",
]

# Keys accepted by download_video({...}) — dict-style as of v0.19.0.
DOWNLOAD_KEYS = [
    "video_id",
    "output_path",
    "prefer_hd",
]

# Keys accepted by select_post({...}) — dict-style as of v0.19.0.
SELECT_POST_KEYS = [
    "post_id",
    "timeout",
]

# Keys accepted by animate_post({...}) — img2vid via 2026-06 inline 动画
# submenu. Mirrors create_video's prompt + images (with @N) pattern: the
# source image is images[0] ("post:<uuid>" required), prompt is optional.
ANIMATE_KEYS = [
    "images",
    "prompt",
    "animate_mode",
    "timeout",
]

# Keys accepted by regenerate_post({...}) — re-runs a post's original
# generation params. No prompt input (uses the source's), so dict only
# needs post_id + timeout; dict form is preferred for forward-compat.
REGENERATE_KEYS = [
    "post_id",
    "timeout",
]

# Keys accepted by wait_for_video_completion({...}) — dict-style as of v0.19.0.
# Keys accepted by GrokAgentClient.send({...}) — Agent Mode dialog.
AGENT_KEYS = [
    "message",
    "session_url",
    "timeout",
    "wait_for_images",
    "agent_model",
]

# Keys accepted by GrokAgentClient.canvas_generate_image({...}).
CANVAS_IMAGE_KEYS = [
    "prompt",
    "aspect_ratio",
    "quality",
    "image_count",
    "session_url",
    "timeout",
]

# Keys accepted by GrokAgentClient.canvas_generate_video({...}).
CANVAS_VIDEO_KEYS = [
    "prompt",
    "session_url",
    "timeout",
]

# Keys accepted by GrokAgentClient.canvas_add_text({...}).
CANVAS_TEXT_KEYS = [
    "canvas_text",
    "session_url",
    "timeout",
]

# Keys accepted by GrokAgentClient.canvas_upload_image({...}).
CANVAS_UPLOAD_KEYS = [
    "file_path",
    "session_url",
    "timeout",
]

WAIT_FOR_COMPLETION_KEYS = [
    "video_id",
    "timeout",
    "poll_interval",
]

# --- xAI REST API key groups (used by XAIClient) ---

API_IMAGE_KEYS = [
    "prompt",
    "model",
    "output_count",
    "aspect_ratio",
    "response_format",
    "timeout",
]

API_VIDEO_KEYS = [
    "prompt",
    "model",
    "images",
    "duration",
    "timeout",
    "poll_interval",
]

API_EDIT_KEYS = [
    "prompt",
    "model",
    "images",
    "response_format",
    "timeout",
]

# =============================================================================
# Layer 3: Utilities — everything derived from Layer 1 + 2
# =============================================================================


def get_schema(keys: list[str]) -> dict[str, dict[str, Any]]:
    """Build schema dict from key list.

    Returns:
        Dict mapping param name to its PARAMS entry.

    Raises:
        KeyError: If a key is not defined in PARAMS.
    """
    return {k: PARAMS[k] for k in keys}


def schema_to_docstring(keys: list[str]) -> str:
    """Generate a docstring Args section from PARAMS.

    Example output::

        images (list[str]): Image sources. Local file paths ...
        prompt (str): Text prompt. Use @1, @2...
        resolution (str, default '720p'): Video resolution: '480p', '720p'.
    """
    lines = []
    for key in keys:
        p = PARAMS[key]
        type_str = p.get("type", "Any")
        default = p.get("default")
        if default is not None:
            sig = f"{key} ({type_str}, default {default!r})"
        else:
            sig = f"{key} ({type_str})"
        lines.append(f"{sig}: {p['desc']}")
    return "\n".join(lines)


def schema_to_help(keys: list[str]) -> str:
    """Generate CLI help text from PARAMS.

    Example output::

        Supported parameters (pass via --params JSON):
          images       Image sources. Local file paths ...
          prompt       Text prompt. Use @1, @2...
          resolution   Video resolution: '480p', '720p'. [default: 720p]
    """
    lines = ["Supported parameters (pass via --params JSON):"]
    for key in keys:
        p = PARAMS[key]
        default = p.get("default")
        desc = p["desc"]
        if default is not None:
            desc += f" [default: {default}]"
        lines.append(f"  {key:<20s} {desc}")
    return "\n".join(lines)


def splice_schema_into_docstring(doc: str | None, keys: list[str]) -> str | None:
    """Replace ``<SCHEMA_ARGS>`` marker in a docstring with generated Args.

    The marker must appear on its own line; the leading whitespace of that
    line is used as indentation for the expanded block. Returns the modified
    docstring, or the original if the marker is absent.

    Example input::

        \"\"\"Do a thing.

        Args:
            params: Dict with keys:
                <SCHEMA_ARGS>

        Returns:
            ...
        \"\"\"

    After splicing with ``keys=VIDEO_KEYS``, the marker is replaced by the
    output of :func:`schema_to_docstring` at the same indentation.
    """
    if not doc or "<SCHEMA_ARGS>" not in doc:
        return doc
    lines = doc.split("\n")
    for i, line in enumerate(lines):
        idx = line.find("<SCHEMA_ARGS>")
        if idx == -1:
            continue
        indent = line[:idx]
        block = schema_to_docstring(keys)
        lines[i] = "\n".join(indent + ln for ln in block.split("\n"))
        break
    return "\n".join(lines)


def validate_params(params: dict, keys: list[str]) -> dict:
    """Validate and clean params dict against a schema.

    - Warns on unknown keys (not in schema).
    - Applies defaults from PARAMS for missing keys.
    - Drops ``"callable"``-typed params that aren't actually callable
      (common JSON/CLI footgun — e.g. passing a ``thumbnail_selector``
      string literal from ``--params`` deserializes to ``str`` and
      would crash downstream). Warns the caller so they know to use
      the JSON-friendly alternative instead.
    - Returns cleaned dict with defaults applied.
    """
    cleaned = {}

    # Warn on unknown keys
    valid_keys = set(keys)
    for k in params:
        if k not in valid_keys:
            valid_list = ", ".join(sorted(valid_keys))
            logger.warning(f"Unknown parameter '{k}' (valid: {valid_list})")

    # Apply defaults and copy provided values
    for key in keys:
        if key in params:
            value = params[key]
            expected_type = PARAMS[key].get("type")
            if expected_type == "callable" and value is not None and not callable(value):
                logger.warning(
                    f"Parameter '{key}' expects a Python callable but got "
                    f"{type(value).__name__} — dropping. If you're using "
                    f"the JSON/CLI API, look for a non-callable equivalent "
                    f"in the schema (e.g. auto_favorite instead of "
                    f"thumbnail_selector)."
                )
                if "default" in PARAMS[key]:
                    cleaned[key] = PARAMS[key]["default"]
                continue
            cleaned[key] = value
        elif "default" in PARAMS[key]:
            cleaned[key] = PARAMS[key]["default"]

    return cleaned
