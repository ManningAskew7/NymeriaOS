"""Image generation helpers and per-provider byte producers.

Holds the OpenAI GPT Image and Gemini (Nano Banana) byte producers plus the
shared workspace-write / artifact-build helpers (``finalize_image``,
``download_image_bytes``) used by every ``image_gen_<provider>`` tool in
``image_gen_integrations.py``.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from langchain_core.runnables import RunnableConfig

from ..config import get_settings
from ..core.generated_image_context import build_native_image_artifact
from ..core.http_policy import (
    HTTPPolicyRedirectLimit,
    HTTPPolicyViolation,
    httpx_request_with_policy,
)
from .utils import get_user_id

logger = logging.getLogger(__name__)

_DEFAULT_CONFIG: dict[str, Any] = {
    "provider": "openai",
    "native_context_enabled": True,
    "openai_model": "gpt-image-2",
    "openai_size": "auto",
    "openai_quality": "auto",
    "openai_output_format": "png",
    "openai_moderation": "auto",
    "gemini_model": "gemini-3-pro-image-preview",
    "gemini_aspect_ratio": "1:1",
    "gemini_image_size": "auto",
}

_OPENAI_MODELS = {
    "gpt-image-2",
    "gpt-image-1.5",
    "gpt-image-1",
    "gpt-image-1-mini",
}
_OPENAI_SIZES = {
    "auto",
    "1024x1024",
    "1536x1024",
    "1024x1536",
    "2048x2048",
    "2048x1152",
    "3840x2160",
    "2160x3840",
}
_OPENAI_QUALITIES = {"auto", "low", "medium", "high"}
_OPENAI_OUTPUT_FORMATS = {"png", "jpeg", "webp"}
_OPENAI_MODERATION = {"auto", "low"}
_GEMINI_MODELS = {
    "gemini-3-pro-image-preview",
    "gemini-3.1-flash-image-preview",
    "gemini-2.5-flash-image",
}
_GEMINI_ASPECT_RATIOS = {"1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9"}
_GEMINI_IMAGE_SIZES = {"auto", "1K", "2K", "4K"}
_GEMINI_MODELS_WITH_IMAGE_SIZE = {
    "gemini-3-pro-image-preview",
    "gemini-3.1-flash-image-preview",
}

def _workspace_dir() -> Path:
    return Path(os.environ.get("NYMERIA_WORKSPACE_DIR", "/workspace")).resolve()


def _safe_slug(value: str, *, fallback: str = "image", max_chars: int = 48) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-._").lower()
    if not slug:
        slug = fallback
    return slug[:max_chars].strip("-._") or fallback


def _safe_user_id(value: str) -> str:
    return _safe_slug(value, fallback="default", max_chars=64)


def _choice(config: dict[str, Any], key: str, allowed: set[str]) -> str:
    value = str(config.get(key, _DEFAULT_CONFIG[key]) or _DEFAULT_CONFIG[key])
    if value not in allowed:
        return str(_DEFAULT_CONFIG[key])
    return value


def generated_image_dir(user_id: str) -> Path:
    """Per-user workspace directory where generated images are written.

    Single source of truth for the layout, reused by the workspace download
    endpoint to scope non-admin users to their own generated images. Lives
    under ``<workspace>/images/`` alongside ``prompt-attached/`` (user-attached
    images) so the agent can browse and re-view both with file_read/bash.
    """
    return _workspace_dir() / "images" / "generated" / _safe_user_id(user_id)


def screenshot_dir(user_id: str) -> Path:
    """Per-user workspace directory where browser screenshots are written.

    A sibling of :func:`generated_image_dir` under ``<workspace>/images/`` so the
    agent can browse and re-view screenshots with file_read/bash, kept separate
    from AI-generated images.
    """
    return _workspace_dir() / "images" / "screenshots" / _safe_user_id(user_id)


def _write_image_file(
    *,
    user_id: str,
    raw: bytes,
    mime_type: str,
    output_name: Optional[str],
    prompt: str,
    output_dir: Optional[Path] = None,
) -> Path:
    extension = mimetypes.guess_extension(mime_type) or ".png"
    if extension == ".jpe":
        extension = ".jpg"

    name_source = output_name or prompt
    slug = _safe_slug(name_source)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"{timestamp}-{slug}-{uuid4().hex[:8]}{extension}"

    output_dir = output_dir or generated_image_dir(user_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = (output_dir / filename).resolve()

    workspace = _workspace_dir()
    if not path.is_relative_to(workspace):
        raise RuntimeError("Resolved output path escaped the workspace")

    path.write_bytes(raw)
    return path


def _openai_key() -> str | None:
    # The direct-call resolver, never OPENAI_API_KEY raw: on a CLIProxy codex
    # (or gemini-cli, kimi, grok) route that slot holds the proxy's
    # gatekeeper, which this call would hand to OpenAI (#428).
    return get_settings().openai_media_api_key


def _gemini_key() -> str | None:
    # The direct-call resolver, never GEMINI_API_KEY raw: on a CLIProxy
    # antigravity route that slot holds the proxy's gatekeeper, which this
    # call would hand to Google (Settings.gemini_media_api_key).
    return get_settings().gemini_media_api_key


def download_image_bytes(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 120.0,
) -> tuple[bytes, str]:
    """Fetch image bytes from an http(s) URL or a ``data:`` URI.

    Returns ``(raw_bytes, mime_type)``. HTTP fetches go through the SSRF egress
    policy; the MIME type comes from the response Content-Type, falling back to
    the URL extension. Used by providers that return a hosted/signed image URL
    (Black Forest Labs, Replicate, fal.ai) rather than inline bytes.
    """
    if url.startswith("data:"):
        header, _, encoded = url.partition(",")
        mime_type = header[len("data:"):].split(";", 1)[0].strip() or "image/png"
        return base64.b64decode(encoded), mime_type

    try:
        response, _redirect_chain, _policy = httpx_request_with_policy(
            "GET",
            url,
            timeout=timeout,
            follow_redirects=True,
            headers=headers or {},
        )
    except (HTTPPolicyViolation, HTTPPolicyRedirectLimit) as exc:
        raise RuntimeError(f"Image URL blocked by HTTP egress policy: {exc}") from exc
    response.raise_for_status()
    content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip()
    mime_type = content_type or mimetypes.guess_type(url)[0] or "image/png"
    return response.content, mime_type


def _read_openai_image_bytes(image_item: Any) -> bytes:
    b64_json = getattr(image_item, "b64_json", None)
    if not b64_json and isinstance(image_item, dict):
        b64_json = image_item.get("b64_json")
    if isinstance(b64_json, str) and b64_json:
        return base64.b64decode(b64_json)

    image_url = getattr(image_item, "url", None)
    if not image_url and isinstance(image_item, dict):
        image_url = image_item.get("url")
    if isinstance(image_url, str) and image_url:
        raw, _mime_type = download_image_bytes(image_url)
        return raw

    raise RuntimeError("OpenAI returned no image bytes or image URL")


def _generate_openai(
    prompt: str, config: dict[str, Any], *, api_key: Optional[str] = None
) -> tuple[bytes, str, str]:
    api_key = api_key or _openai_key()
    if not api_key:
        raise RuntimeError(f"No OpenAI API key: set {get_settings().openai_media_key_hint()}.")

    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("The openai package is not installed.") from exc

    model = _choice(config, "openai_model", _OPENAI_MODELS)
    output_format = _choice(config, "openai_output_format", _OPENAI_OUTPUT_FORMATS)
    params: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "n": 1,
        "size": _choice(config, "openai_size", _OPENAI_SIZES),
        "quality": _choice(config, "openai_quality", _OPENAI_QUALITIES),
        "output_format": output_format,
        "moderation": _choice(config, "openai_moderation", _OPENAI_MODERATION),
        "response_format": "b64_json",
    }

    client = OpenAI(api_key=api_key)
    result = client.images.generate(**params)
    data = getattr(result, "data", None)
    if not data:
        raise RuntimeError("OpenAI returned an empty image response.")

    mime_type = f"image/{'jpeg' if output_format == 'jpeg' else output_format}"
    return _read_openai_image_bytes(data[0]), mime_type, model


def _iter_gemini_parts(response: Any) -> list[Any]:
    parts = getattr(response, "parts", None)
    if parts:
        return list(parts)

    candidates = getattr(response, "candidates", None) or []
    found: list[Any] = []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        candidate_parts = getattr(content, "parts", None)
        if candidate_parts:
            found.extend(candidate_parts)
    return found


def _inline_data_bytes(inline_data: Any) -> tuple[bytes, str]:
    data = getattr(inline_data, "data", None)
    if data is None and isinstance(inline_data, dict):
        data = inline_data.get("data")

    mime_type = getattr(inline_data, "mime_type", None)
    if mime_type is None:
        mime_type = getattr(inline_data, "mimeType", None)
    if mime_type is None and isinstance(inline_data, dict):
        mime_type = inline_data.get("mime_type") or inline_data.get("mimeType")
    if not isinstance(mime_type, str) or not mime_type:
        mime_type = "image/png"

    if isinstance(data, bytes):
        return data, mime_type
    if isinstance(data, str):
        return base64.b64decode(data), mime_type
    raise RuntimeError("Gemini returned image metadata without image bytes.")


def _generate_gemini(
    prompt: str, config: dict[str, Any], *, api_key: Optional[str] = None
) -> tuple[bytes, str, str]:
    api_key = api_key or _gemini_key()
    if not api_key:
        raise RuntimeError(
            f"No Google API key for Gemini: set {get_settings().gemini_media_key_hint()}."
        )

    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise RuntimeError("The google-genai package is not installed.") from exc

    model = _choice(config, "gemini_model", _GEMINI_MODELS)
    image_config_kwargs: dict[str, Any] = {
        "aspectRatio": _choice(config, "gemini_aspect_ratio", _GEMINI_ASPECT_RATIOS),
    }
    image_size = _choice(config, "gemini_image_size", _GEMINI_IMAGE_SIZES)
    if image_size != "auto" and model in _GEMINI_MODELS_WITH_IMAGE_SIZE:
        image_config_kwargs["imageSize"] = image_size

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        # pyrefly: ignore[bad-argument-type]  # genai contents= union; list[str] is valid
        contents=[prompt],
        config=types.GenerateContentConfig(
            # pyrefly: ignore[unexpected-keyword]
            imageConfig=types.ImageConfig(**image_config_kwargs),
        ),
    )

    text_parts: list[str] = []
    for part in _iter_gemini_parts(response):
        inline_data = getattr(part, "inline_data", None)
        if inline_data is None:
            inline_data = getattr(part, "inlineData", None)
        if inline_data is not None:
            raw, mime_type = _inline_data_bytes(inline_data)
            return raw, mime_type, model

        text = getattr(part, "text", None)
        if isinstance(text, str) and text:
            text_parts.append(text)

    detail = f" Response text: {' '.join(text_parts)[:500]}" if text_parts else ""
    raise RuntimeError(f"Gemini returned no image data.{detail}")


def _native_artifact(
    *,
    path: Path,
    prompt: str,
    provider: str,
    model: str,
    mime_type: str,
    native_context_enabled: bool,
) -> dict[str, Any]:
    return build_native_image_artifact(
        path,
        mime_type,
        source="image_gen",
        prompt=prompt,
        provider=provider,
        model=model,
        native_context_enabled=native_context_enabled,
    )


def finalize_image(
    *,
    raw: bytes,
    mime_type: str,
    provider: str,
    model: str,
    prompt: str,
    output_name: Optional[str],
    config: Optional[RunnableConfig],
    native_context_enabled: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Write image bytes to the workspace and build the (content, artifact) return.

    Shared by every ``image_gen_<provider>`` tool: resolves the calling user from
    the injected config, writes the file under the workspace, embeds an
    ``[attach:<path>]`` marker so the image surfaces to the chat (and chat-platform
    bots), and attaches the native-vision artifact so vision-capable models can
    inspect the result on the next reasoning step. Raises on write failure; callers
    wrap the call and return an ``[Error]: ...`` string.

    Note: the native-vision replay path only re-feeds png/jpeg/webp/gif images
    within the active model's ``max_image_bytes`` cap (see
    core/generated_image_context.py). Larger 4K outputs still attach to the chat
    but are not replayed to the model.
    """
    user_id = get_user_id(config)
    path = _write_image_file(
        user_id=user_id,
        raw=raw,
        mime_type=mime_type,
        output_name=output_name,
        prompt=prompt,
    )
    content = (
        f"Generated image via {provider} ({model}) and saved it to {path}.\n"
        f"Prompt used: {prompt}\n"
        f"[attach:{path}]"
    )
    artifact = _native_artifact(
        path=path,
        prompt=prompt,
        provider=provider,
        model=model,
        mime_type=mime_type,
        native_context_enabled=native_context_enabled,
    )
    return content, artifact


def finalize_captured_image(
    *,
    raw: bytes,
    mime_type: str,
    config: Optional[RunnableConfig],
    summary: str,
    label: str,
    source: str,
    provider: str,
    model: str,
    output_name: str = "capture",
    native_context_enabled: bool = True,
    attach: bool = True,
    view_line: Optional[str] = None,
) -> tuple[str, dict[str, Any]]:
    """Write captured image bytes (a screenshot, a stream frame) and build the return.

    The capture analogue of :func:`finalize_image`: resolves the calling user
    from the injected config, writes the bytes under the per-user
    ``images/screenshots/`` workspace dir, embeds an ``[attach:<path>]`` marker
    so the image surfaces to the chat, and attaches the native-vision artifact
    tagged with ``source`` (any tag but ``file_read`` stays workspace-confined)
    so vision-capable models can see it on the next reasoning step. ``summary``
    is the first sentence of the tool text, ending in a period. Raises on write
    failure; callers wrap the call and return an ``[Error]: ...`` string.

    ``attach=False`` leaves the marker out: the artifact and the path are
    returned as usual, but nothing is posted to the chat (``screen_capture``:
    a picture of the user's desktop goes to a chat platform only when the
    agent deliberately delivers the file).

    ``view_line`` replaces the default "attached for you to view (when the
    active model supports image input)" sentence, for a caller that has
    already checked whether this model gets the picture and can say so
    plainly either way.

    Subject to the same per-model image cap as generated images (see
    core/generated_image_context.py): an oversized capture still attaches to
    the chat (when ``attach`` is on) but is not replayed to the model.
    """
    user_id = get_user_id(config)
    path = _write_image_file(
        user_id=user_id,
        raw=raw,
        mime_type=mime_type,
        output_name=output_name,
        prompt=label,
        output_dir=screenshot_dir(user_id),
    )
    content = f"{summary} Saved to {path}.\n" + (
        view_line
        or "It is attached for you to view (when the active model supports image input)."
    )
    if attach:
        content += f"\n[attach:{path}]"
    artifact = build_native_image_artifact(
        path,
        mime_type,
        source=source,
        prompt=label,
        provider=provider,
        model=model,
        native_context_enabled=native_context_enabled,
    )
    return content, artifact


def finalize_screenshot(
    *,
    raw: bytes,
    config: Optional[RunnableConfig],
    page_url: str = "",
    native_context_enabled: bool = True,
    model: str = "playwright",
) -> tuple[str, dict[str, Any]]:
    """Write screenshot PNG bytes to the workspace and build the (content, artifact) return.

    :func:`finalize_captured_image` with the browser-screenshot wording and
    ``source="browser_screenshot"``.
    """
    where = f" of {page_url}" if page_url else ""
    return finalize_captured_image(
        raw=raw,
        mime_type="image/png",
        config=config,
        summary=f"Captured a browser screenshot{where}.",
        label=page_url or "browser screenshot",
        source="browser_screenshot",
        provider="browser",
        model=model,
        output_name="screenshot",
        native_context_enabled=native_context_enabled,
    )
