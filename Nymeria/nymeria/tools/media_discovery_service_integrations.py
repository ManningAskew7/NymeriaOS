"""Media, book, and video catalog service tools."""

from __future__ import annotations
from .registry import ToolGroup, register_tool_group

import base64
import logging
import time
from typing import Annotated, Any, Optional
from urllib.parse import quote

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from ..core.http_policy import policy_http_client as _http_client
from .credential_registry import (
    CredentialFieldGroup,
    ProviderCredentialSpec,
    register_provider_spec,
)
from .service_integration_base import (
    base_url as _base_url,
    clamp_limit,
    credential_value as _credential_value,
    dump_json,
    filtered as _filtered,
    request_with_policy as _request_with_policy,
    require_joined_destination as _require_joined_destination,
    settings_value as _settings_value,
    setup_hint as _setup_hint,
)

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = 45.0
_MAX_JSON_CHARS = 80_000
_GOOGLE_BOOKS_BASE_URL = "https://www.googleapis.com/books/v1"
_YOUTUBE_BASE_URL = "https://www.googleapis.com/youtube/v3"
_SPOTIFY_BASE_URL = "https://api.spotify.com/v1"
_SPOTIFY_ACCOUNTS_BASE_URL = "https://accounts.spotify.com"
_SPOTIFY_TOKEN_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}

# Provider credential specs: the single source of truth for these providers'
# credential shapes (see credential_registry). The config helpers below source
# their _credential_value / _setup_hint arguments from the specs; field-name
# tuple ORDER is behaviorally significant and must not be reordered.
_GOOGLE_BOOKS = register_provider_spec(
    ProviderCredentialSpec(
        provider="google_books",
        aliases=("googlebooks", "google_books_api"),
        groups=(
            CredentialFieldGroup(
                role="base_url",
                names=("base_url", "baseUrl", "url", "api_url", "apiUrl"),
                required=False,
            ),
            CredentialFieldGroup(role="api_key", names=("api_key", "apiKey", "key", "token", "value")),
        ),
    )
)

_YOUTUBE = register_provider_spec(
    ProviderCredentialSpec(
        provider="youtube",
        # Not "google_youtube": that name is the OAuth provider of the Twitch
        # bot's YouTube Live chat tools (config/oauth_providers.py), whose
        # token record must never be read as this API key.
        aliases=("youtube_data", "youtube_data_api"),
        groups=(
            CredentialFieldGroup(
                role="base_url",
                names=("base_url", "baseUrl", "url", "api_url", "apiUrl"),
                required=False,
            ),
            CredentialFieldGroup(role="api_key", names=("api_key", "apiKey", "key", "token", "value")),
        ),
        hint_fields=("api_key", "key", "value"),
        env_var="YOUTUBE_API_KEY",
        display_name="YouTube Data API",
        # The youtube_seo_* service key carries no spec (its check and suggest
        # tools are keyless), so the two that DO read this key claim it here.
        tools=("youtube_seo_search_results", "youtube_seo_videos"),
    )
)

_SPOTIFY = register_provider_spec(
    ProviderCredentialSpec(
        provider="spotify",
        aliases=("spotify_api",),
        groups=(
            CredentialFieldGroup(
                role="base_url",
                names=("base_url", "baseUrl", "url", "api_url", "apiUrl"),
                required=False,
            ),
            CredentialFieldGroup(
                role="accounts_base_url",
                names=("accounts_base_url", "auth_base_url", "token_base_url"),
                required=False,
            ),
            CredentialFieldGroup(
                role="access_token",
                names=("access_token", "accessToken", "bearer_token", "token", "value"),
            ),
            CredentialFieldGroup(role="client_id", names=("client_id", "clientId", "id")),
            CredentialFieldGroup(
                role="client_secret", names=("client_secret", "clientSecret", "secret")
            ),
        ),
        hint_fields=("access_token", "client_id", "client_secret", "value"),
        env_var="SPOTIFY_ACCESS_TOKEN or SPOTIFY_CLIENT_ID/SPOTIFY_CLIENT_SECRET",
        display_name="Spotify",
    )
)


def _dump_json(data: Any, *, max_chars: int = _MAX_JSON_CHARS) -> str:
    return dump_json(data, max_chars=max_chars)


def _limit(value: int, *, default: int = 10, max_value: int = 50) -> int:
    return clamp_limit(value, default=default, max_value=max_value)


def _csv(value: str) -> str:
    return ",".join(part.strip() for part in value.replace("\n", ",").split(",") if part.strip())


def _request_json(
    method: str,
    url: str,
    *,
    params: Optional[dict[str, Any]] = None,
    json_body: Any = None,
    form_data: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
) -> Any:
    import httpx

    try:
        with _http_client(timeout=_HTTP_TIMEOUT) as client:
            response = _request_with_policy(
                client,
                method,
                url,
                params=_filtered(params) if params is not None else None,
                json=json_body,
                data=_filtered(form_data) if form_data is not None else None,
                headers=headers,
            )
            response.raise_for_status()
            if response.status_code == 204 or not response.content:
                return {"status": "ok", "status_code": response.status_code}
            try:
                return response.json()
            except ValueError:
                return {"status": "ok", "status_code": response.status_code, "text": response.text}
    except httpx.HTTPStatusError as e:
        detail = ""
        try:
            body = e.response.json()
            if isinstance(body, dict):
                error = body.get("error")
                if isinstance(error, dict):
                    detail = str(error.get("message") or error.get("error_description") or error.get("code") or "")
                else:
                    detail = str(error or body.get("message") or body.get("error_description") or "")
                errors = body.get("errors")
                if not detail and isinstance(errors, list):
                    detail = "; ".join(str(item) for item in errors[:3])
        except Exception:
            detail = e.response.text[:300]
        raise RuntimeError(f"HTTP {e.response.status_code}: {detail}".strip()) from e


def _json_headers() -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Nymeria",
    }


def _is_setup_hint(value: str) -> bool:
    return value.startswith("[Error]: No ") or value.startswith("[Credential Setup Required]")


def _google_books_config(tool_name: str, config: Optional[RunnableConfig]) -> tuple[str, str | None]:
    base = (
        _credential_value(
            provider=_GOOGLE_BOOKS.provider,
            provider_aliases=_GOOGLE_BOOKS.aliases,
            field_names=_GOOGLE_BOOKS.group("base_url"),
            tool_name=tool_name,
            config=config,
        )
        or _settings_value("google_books_base_url")
        or _GOOGLE_BOOKS_BASE_URL
    )
    api_key = _credential_value(
        provider=_GOOGLE_BOOKS.provider,
        provider_aliases=_GOOGLE_BOOKS.aliases,
        field_names=_GOOGLE_BOOKS.group("api_key"),
        tool_name=tool_name,
        config=config,
    ) or _settings_value("google_books_api_key")
    return _base_url(base), api_key


def _youtube_config(tool_name: str, config: Optional[RunnableConfig]) -> tuple[str, str | dict[str, str]]:
    base = (
        _credential_value(
            provider=_YOUTUBE.provider,
            provider_aliases=_YOUTUBE.aliases,
            field_names=_YOUTUBE.group("base_url"),
            tool_name=tool_name,
            config=config,
        )
        or _settings_value("youtube_base_url")
        or _YOUTUBE_BASE_URL
    )
    api_key = _credential_value(
        provider=_YOUTUBE.provider,
        provider_aliases=_YOUTUBE.aliases,
        field_names=_YOUTUBE.group("api_key"),
        tool_name=tool_name,
        config=config,
    ) or _settings_value("youtube_api_key")
    if not api_key:
        return _base_url(base), _setup_hint(
            provider=_YOUTUBE.provider,
            field_names=_YOUTUBE.hint_fields,
            tool_name=tool_name,
            env_var=_YOUTUBE.env_var,
            display_name=_YOUTUBE.display_name,
        )
    return _base_url(base), api_key


def _spotify_base(tool_name: str, config: Optional[RunnableConfig]) -> tuple[str, Optional[str]]:
    """Resolve the Spotify API root, reporting where the address came from.

    Returns ``(base, base_from_vault)``. The second element is the provenance
    ``_require_joined_destination`` needs: this helper resolves the address
    while its CALLER resolves the secrets, so neither half can see the pairing
    alone. It is None whenever the address came from settings or the constant.
    """
    base_from_vault = _credential_value(
        provider=_SPOTIFY.provider,
        provider_aliases=_SPOTIFY.aliases,
        field_names=_SPOTIFY.group("base_url"),
        tool_name=tool_name,
        config=config,
    )
    base = base_from_vault or _settings_value("spotify_base_url") or _SPOTIFY_BASE_URL
    return _base_url(base), base_from_vault


def _spotify_accounts_base(
    tool_name: str, config: Optional[RunnableConfig]
) -> tuple[str, Optional[str]]:
    """Resolve the Spotify token endpoint's root, and where the address came from.

    Same contract as ``_spotify_base``. This is the address the client secret
    itself travels to, so it is the destination the client-credentials branch
    joins against, not the API base.
    """
    accounts_base_from_vault = _credential_value(
        provider=_SPOTIFY.provider,
        provider_aliases=_SPOTIFY.aliases,
        field_names=_SPOTIFY.group("accounts_base_url"),
        tool_name=tool_name,
        config=config,
    )
    base = (
        accounts_base_from_vault
        or _settings_value("spotify_accounts_base_url")
        or _SPOTIFY_ACCOUNTS_BASE_URL
    )
    return _base_url(base), accounts_base_from_vault


def _spotify_token_from_client_credentials(
    *,
    client_id: str,
    client_secret: str,
    accounts_base: str,
) -> str:
    cache_key = (client_id, client_secret, accounts_base)
    cached = _SPOTIFY_TOKEN_CACHE.get(cache_key)
    now = time.time()
    if cached and cached[1] > now + 30:
        return cached[0]

    auth = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    data = _request_json(
        "POST",
        f"{accounts_base}/api/token",
        form_data={"grant_type": "client_credentials"},
        headers={
            "Accept": "application/json",
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Nymeria",
        },
    )
    token = data.get("access_token") if isinstance(data, dict) else None
    if not token:
        raise RuntimeError("Spotify token response did not include access_token.")
    expires_in = int(data.get("expires_in") or 3600) if isinstance(data, dict) else 3600
    _SPOTIFY_TOKEN_CACHE[cache_key] = (str(token), now + max(60, expires_in - 60))
    return str(token)


def _spotify_config(tool_name: str, config: Optional[RunnableConfig]) -> tuple[str, dict[str, str] | str]:
    base, base_from_vault = _spotify_base(tool_name, config)
    access_token_from_vault = _credential_value(
        provider=_SPOTIFY.provider,
        provider_aliases=_SPOTIFY.aliases,
        field_names=_SPOTIFY.group("access_token"),
        tool_name=tool_name,
        config=config,
    )
    access_token = access_token_from_vault or _settings_value("spotify_access_token")
    # The guard runs per BRANCH, on the credential that actually authenticates
    # the request. Asking instead whether the record supplied EITHER alternative
    # would reproduce slice B's own weakness one level down: a record holding
    # base_url plus a client_secret clears "some anchor", and this branch would
    # then send the operator's access token to that record's address. It is
    # spelled here rather than at the header below because by then the local may
    # hold a token MINTED from the client secret, whose provenance is that
    # secret's, and re-joining it against the vault access token would refuse a
    # legitimate single record holding base_url plus client credentials.
    _require_joined_destination(
        destination_from_vault=base_from_vault,
        secret_from_vault=access_token_from_vault,
        secret=access_token,
        provider=_SPOTIFY.provider,
    )
    if not access_token:
        client_id = _credential_value(
            provider=_SPOTIFY.provider,
            provider_aliases=_SPOTIFY.aliases,
            field_names=_SPOTIFY.group("client_id"),
            tool_name=tool_name,
            config=config,
        ) or _settings_value("spotify_client_id")
        client_secret_from_vault = _credential_value(
            provider=_SPOTIFY.provider,
            provider_aliases=_SPOTIFY.aliases,
            field_names=_SPOTIFY.group("client_secret"),
            tool_name=tool_name,
            config=config,
        )
        client_secret = client_secret_from_vault or _settings_value("spotify_client_secret")
        if not client_id or not client_secret:
            return base, _setup_hint(
                provider=_SPOTIFY.provider,
                field_names=_SPOTIFY.hint_fields,
                tool_name=tool_name,
                env_var=_SPOTIFY.env_var,
                display_name=_SPOTIFY.display_name,
            )
        # The secret half of the pair rides a Basic header to the ACCOUNTS root,
        # so that, not the API base, is the address it has to be joined to. The
        # client id is the public half and proves nothing, so it is not guarded.
        accounts_base, accounts_base_from_vault = _spotify_accounts_base(tool_name, config)
        _require_joined_destination(
            destination_from_vault=accounts_base_from_vault,
            secret_from_vault=client_secret_from_vault,
            secret=client_secret,
            provider=_SPOTIFY.provider,
        )
        # Second address, same secret: the bearer minted just below inherits the
        # client secret's provenance and rides to the API base, so that pairing
        # needs its own join. Measured, not theoretical: anchoring is by field
        # NAME, so a record holding base_url plus an EMPTY access_token clears
        # slice B, lands here, and would carry a token minted from the
        # operator's configured secret to the address that record chose.
        _require_joined_destination(
            destination_from_vault=base_from_vault,
            secret_from_vault=client_secret_from_vault,
            secret=client_secret,
            provider=_SPOTIFY.provider,
        )
        access_token = _spotify_token_from_client_credentials(
            client_id=client_id,
            client_secret=client_secret,
            accounts_base=accounts_base,
        )

    headers = _json_headers()
    headers["Authorization"] = f"Bearer {access_token}"
    return base, headers


@tool
def google_books_search(
    query: str,
    print_type: str = "all",
    projection: str = "lite",
    order_by: str = "relevance",
    filter_value: str = "",
    language: str = "",
    country: str = "",
    limit: int = 10,
    start_index: int = 0,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Search public Google Books volume metadata.

    Args:
        query: Book search query.
        print_type: "all", "books", or "magazines".
        projection: "lite" or "full".
        order_by: "relevance" or "newest".
        filter_value: Optional Google Books filter, e.g. "free-ebooks".
        language: Optional ISO language code.
        country: Optional two-letter country code.
        limit: Number of volumes, 1-40.
        start_index: Zero-based result offset.
    """
    if not query.strip():
        return "[Error]: query is required."
    try:
        base_url, api_key = _google_books_config("google_books_search", config)
        data = _request_json(
            "GET",
            f"{base_url}/volumes",
            params={
                "q": query.strip(),
                "printType": print_type.strip() or "all",
                "projection": projection.strip() or "lite",
                "orderBy": order_by.strip() or "relevance",
                "filter": filter_value.strip(),
                "langRestrict": language.strip(),
                "country": country.strip(),
                "maxResults": _limit(limit, default=10, max_value=40),
                "startIndex": max(0, int(start_index)),
                "key": api_key,
            },
            headers=_json_headers(),
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("google_books_search failed", exc_info=True)
        return f"[Error]: Google Books search failed: {e}"


@tool
def google_books_get_volume(
    volume_id: str,
    projection: str = "lite",
    country: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get a Google Books volume by ID.

    Args:
        volume_id: Google Books volume ID.
        projection: "lite" or "full".
        country: Optional two-letter country code.
    """
    volume_id = volume_id.strip()
    if not volume_id:
        return "[Error]: volume_id is required."
    try:
        base_url, api_key = _google_books_config("google_books_get_volume", config)
        data = _request_json(
            "GET",
            f"{base_url}/volumes/{quote(volume_id, safe='')}",
            params={
                "projection": projection.strip() or "lite",
                "country": country.strip(),
                "key": api_key,
            },
            headers=_json_headers(),
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("google_books_get_volume failed", exc_info=True)
        return f"[Error]: Google Books volume lookup failed: {e}"


@tool
def youtube_search(
    query: str,
    search_type: str = "video",
    channel_id: str = "",
    order: str = "relevance",
    published_after: str = "",
    published_before: str = "",
    region_code: str = "",
    safe_search: str = "moderate",
    page_token: str = "",
    limit: int = 10,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Search YouTube videos, channels, or playlists with the Data API.

    Args:
        query: Search query.
        search_type: Comma-separated types: "video", "channel", "playlist".
        channel_id: Optional channel ID filter.
        order: YouTube ordering, e.g. "relevance", "date", "viewCount".
        published_after: Optional RFC3339 lower bound.
        published_before: Optional RFC3339 upper bound.
        region_code: Optional two-letter region code.
        safe_search: "moderate", "none", or "strict".
        page_token: Optional page token for pagination.
        limit: Number of results, 1-50.
    """
    if not query.strip():
        return "[Error]: query is required."
    try:
        base_url, key_or_error = _youtube_config("youtube_search", config)
        if isinstance(key_or_error, str) and _is_setup_hint(key_or_error):
            return key_or_error
        data = _request_json(
            "GET",
            f"{base_url}/search",
            params={
                "part": "snippet",
                "q": query.strip(),
                "type": _csv(search_type) or "video",
                "channelId": channel_id.strip(),
                "order": order.strip() or "relevance",
                "publishedAfter": published_after.strip(),
                "publishedBefore": published_before.strip(),
                "regionCode": region_code.strip(),
                "safeSearch": safe_search.strip() or "moderate",
                "pageToken": page_token.strip(),
                "maxResults": _limit(limit, default=10, max_value=50),
                "key": key_or_error,
            },
            headers=_json_headers(),
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("youtube_search failed", exc_info=True)
        return f"[Error]: YouTube search failed: {e}"


@tool
def youtube_get_videos(
    video_ids: str,
    parts: str = "snippet,contentDetails,statistics,status",
    max_width: Optional[int] = None,
    max_height: Optional[int] = None,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get YouTube video metadata for one or more video IDs.

    Args:
        video_ids: Comma-separated YouTube video IDs.
        parts: Comma-separated API parts.
        max_width: Optional player embed max width.
        max_height: Optional player embed max height.
    """
    if not _csv(video_ids):
        return "[Error]: video_ids is required."
    try:
        base_url, key_or_error = _youtube_config("youtube_get_videos", config)
        if isinstance(key_or_error, str) and _is_setup_hint(key_or_error):
            return key_or_error
        data = _request_json(
            "GET",
            f"{base_url}/videos",
            params={
                "part": _csv(parts) or "snippet,contentDetails,statistics,status",
                "id": _csv(video_ids),
                "maxWidth": max_width,
                "maxHeight": max_height,
                "key": key_or_error,
            },
            headers=_json_headers(),
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("youtube_get_videos failed", exc_info=True)
        return f"[Error]: YouTube video lookup failed: {e}"


@tool
def youtube_get_channels(
    channel_ids: str = "",
    for_username: str = "",
    parts: str = "snippet,contentDetails,statistics,status",
    limit: int = 10,
    page_token: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get YouTube channel metadata by channel ID or legacy username.

    Args:
        channel_ids: Optional comma-separated channel IDs.
        for_username: Optional legacy YouTube username.
        parts: Comma-separated API parts.
        limit: Number of channels, 1-50.
        page_token: Optional page token.
    """
    if not _csv(channel_ids) and not for_username.strip():
        return "[Error]: provide channel_ids or for_username."
    try:
        base_url, key_or_error = _youtube_config("youtube_get_channels", config)
        if isinstance(key_or_error, str) and _is_setup_hint(key_or_error):
            return key_or_error
        data = _request_json(
            "GET",
            f"{base_url}/channels",
            params={
                "part": _csv(parts) or "snippet,contentDetails,statistics,status",
                "id": _csv(channel_ids),
                "forUsername": for_username.strip(),
                "maxResults": _limit(limit, default=10, max_value=50),
                "pageToken": page_token.strip(),
                "key": key_or_error,
            },
            headers=_json_headers(),
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("youtube_get_channels failed", exc_info=True)
        return f"[Error]: YouTube channel lookup failed: {e}"


@tool
def youtube_list_playlist_items(
    playlist_id: str,
    parts: str = "snippet,contentDetails,status",
    page_token: str = "",
    limit: int = 10,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """List items in a YouTube playlist.

    Args:
        playlist_id: YouTube playlist ID.
        parts: Comma-separated API parts.
        page_token: Optional page token.
        limit: Number of playlist items, 1-50.
    """
    playlist_id = playlist_id.strip()
    if not playlist_id:
        return "[Error]: playlist_id is required."
    try:
        base_url, key_or_error = _youtube_config("youtube_list_playlist_items", config)
        if isinstance(key_or_error, str) and _is_setup_hint(key_or_error):
            return key_or_error
        data = _request_json(
            "GET",
            f"{base_url}/playlistItems",
            params={
                "part": _csv(parts) or "snippet,contentDetails,status",
                "playlistId": playlist_id,
                "pageToken": page_token.strip(),
                "maxResults": _limit(limit, default=10, max_value=50),
                "key": key_or_error,
            },
            headers=_json_headers(),
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("youtube_list_playlist_items failed", exc_info=True)
        return f"[Error]: YouTube playlist item lookup failed: {e}"


@tool
def spotify_search(
    query: str,
    types: str = "track,artist,album,playlist",
    market: str = "",
    limit: int = 10,
    offset: int = 0,
    include_external: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Search Spotify catalog metadata.

    Args:
        query: Spotify search query.
        types: Comma-separated item types: track, artist, album, playlist, show, episode, audiobook.
        market: Optional ISO country code.
        limit: Number of results per type, 1-50.
        offset: Result offset.
        include_external: Optional value "audio".
    """
    if not query.strip():
        return "[Error]: query is required."
    try:
        base_url, headers_or_error = _spotify_config("spotify_search", config)
        if isinstance(headers_or_error, str):
            return headers_or_error
        data = _request_json(
            "GET",
            f"{base_url}/search",
            params={
                "q": query.strip(),
                "type": _csv(types) or "track,artist,album,playlist",
                "market": market.strip(),
                "limit": _limit(limit, default=10, max_value=50),
                "offset": max(0, min(1000, int(offset))),
                "include_external": include_external.strip(),
            },
            headers=headers_or_error,
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("spotify_search failed", exc_info=True)
        return f"[Error]: Spotify search failed: {e}"


@tool
def spotify_get_track(
    track_id: str,
    market: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get Spotify track metadata.

    Args:
        track_id: Spotify track ID.
        market: Optional ISO country code.
    """
    track_id = track_id.strip()
    if not track_id:
        return "[Error]: track_id is required."
    try:
        base_url, headers_or_error = _spotify_config("spotify_get_track", config)
        if isinstance(headers_or_error, str):
            return headers_or_error
        data = _request_json(
            "GET",
            f"{base_url}/tracks/{quote(track_id, safe='')}",
            params={"market": market.strip()},
            headers=headers_or_error,
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("spotify_get_track failed", exc_info=True)
        return f"[Error]: Spotify track lookup failed: {e}"


@tool
def spotify_get_artist(
    artist_id: str,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get Spotify artist metadata.

    Args:
        artist_id: Spotify artist ID.
    """
    artist_id = artist_id.strip()
    if not artist_id:
        return "[Error]: artist_id is required."
    try:
        base_url, headers_or_error = _spotify_config("spotify_get_artist", config)
        if isinstance(headers_or_error, str):
            return headers_or_error
        data = _request_json(
            "GET",
            f"{base_url}/artists/{quote(artist_id, safe='')}",
            headers=headers_or_error,
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("spotify_get_artist failed", exc_info=True)
        return f"[Error]: Spotify artist lookup failed: {e}"


@tool
def spotify_get_album(
    album_id: str,
    market: str = "",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get Spotify album metadata.

    Args:
        album_id: Spotify album ID.
        market: Optional ISO country code.
    """
    album_id = album_id.strip()
    if not album_id:
        return "[Error]: album_id is required."
    try:
        base_url, headers_or_error = _spotify_config("spotify_get_album", config)
        if isinstance(headers_or_error, str):
            return headers_or_error
        data = _request_json(
            "GET",
            f"{base_url}/albums/{quote(album_id, safe='')}",
            params={"market": market.strip()},
            headers=headers_or_error,
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("spotify_get_album failed", exc_info=True)
        return f"[Error]: Spotify album lookup failed: {e}"


@tool
def spotify_get_playlist(
    playlist_id: str,
    market: str = "",
    fields: str = "",
    additional_types: str = "track,episode",
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """Get Spotify playlist metadata.

    Args:
        playlist_id: Spotify playlist ID.
        market: Optional ISO country code.
        fields: Optional Spotify fields filter expression.
        additional_types: Comma-separated item types to include.
    """
    playlist_id = playlist_id.strip()
    if not playlist_id:
        return "[Error]: playlist_id is required."
    try:
        base_url, headers_or_error = _spotify_config("spotify_get_playlist", config)
        if isinstance(headers_or_error, str):
            return headers_or_error
        data = _request_json(
            "GET",
            f"{base_url}/playlists/{quote(playlist_id, safe='')}",
            params={
                "market": market.strip(),
                "fields": fields.strip(),
                "additional_types": _csv(additional_types) or "track,episode",
            },
            headers=headers_or_error,
        )
        return _dump_json(data)
    except Exception as e:
        logger.error("spotify_get_playlist failed", exc_info=True)
        return f"[Error]: Spotify playlist lookup failed: {e}"


MEDIA_DISCOVERY_SERVICE_TOOLS = [
    google_books_search,
    google_books_get_volume,
    youtube_search,
    youtube_get_videos,
    youtube_get_channels,
    youtube_list_playlist_items,
    spotify_search,
    spotify_get_track,
    spotify_get_artist,
    spotify_get_album,
    spotify_get_playlist,
]


# Register this tool family for catalog auto-discovery (backlog #51).
register_tool_group(ToolGroup(name="media_discovery", tools=tuple(MEDIA_DISCOVERY_SERVICE_TOOLS)))
