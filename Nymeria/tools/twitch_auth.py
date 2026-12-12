#!/usr/bin/env python3
"""Twitch OAuth helper: generates auth URLs and exchanges codes for tokens.

Every authorize URL carries force_verify=true, so Twitch always shows its
consent screen naming the account being authorised. Without it Twitch
silently authorises whichever account the browser is logged into.

Usage:
    python tools/twitch_auth.py url                    # Print both OAuth URLs (moderator bot)
    python tools/twitch_auth.py url --role chatter     # One URL, chat scopes only (viewer bot)
    python tools/twitch_auth.py exchange CODE          # Exchange auth code for tokens
    python tools/twitch_auth.py validate TOKEN         # Check if a token is valid

Environment variables (or reads from .env.docker):
    TWITCH_CLIENT_ID       Twitch application Client ID
    TWITCH_CLIENT_SECRET   Twitch application Client Secret
"""

import argparse
import json
import os
import sys

try:
    import httpx
except ImportError:
    print("httpx not installed. Run: pip install httpx")
    sys.exit(1)

# All scopes needed for the bot account (moderator in the channel)
BOT_SCOPES = [
    "user:read:chat",
    "user:write:chat",
    "user:bot",
    "channel:bot",
    "moderator:manage:banned_users",
    "moderator:manage:chat_messages",
    "moderator:manage:announcements",
    "moderator:manage:shoutouts",
    "moderator:manage:warnings",
    "moderator:read:warnings",
    "moderator:manage:automod",
    "moderator:read:chatters",
    "moderator:read:banned_users",
    # channel.moderate v2 (the unified mod-event subscription) requires the
    # full moderator read set; without every one of these the subscription is
    # rejected and the bot falls back to per-event subscriptions.
    "moderator:read:blocked_terms",
    "moderator:read:chat_settings",
    "moderator:read:unban_requests",
    "moderator:read:moderators",
    "moderator:read:vips",
    "clips:edit",
    # Staff whispers (TWITCH_WHISPERS_ENABLED): receive whispers over EventSub
    # and answer them. Sending also needs a verified phone number on the bot
    # account, which no scope grants.
    "user:manage:whispers",
]

# Scopes for a CHATTER bot: a plain viewer account in any channel. Reading
# chat over EventSub needs user:read:chat, sending needs user:write:chat,
# user:bot lets the account be treated as a bot, clips:edit serves !clip.
# Nothing here needs the streamer's cooperation.
CHATTER_SCOPES = [
    "user:read:chat",
    "user:write:chat",
    "user:bot",
    "clips:edit",
]

# Scopes needed for the broadcaster (channel owner)
BROADCASTER_SCOPES = [
    "channel:bot",
    "channel:manage:polls",
    "channel:manage:predictions",
    "channel:manage:broadcast",
    "channel:read:subscriptions",
    "moderation:read",  # Get Banned Users: broadcaster_id must match the token's user
    # Needed for the channel.ban/channel.unban EventSub fallback the bot
    # subscribes with the broadcaster token when channel.moderate v2 fails.
    "channel:moderate",
]

REDIRECT_URI = "http://localhost:3000"


def load_env(key: str) -> str:
    """Load a value from environment or .env.docker file."""
    val = os.environ.get(key)
    if val:
        return val

    # Try reading from .env.docker
    env_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env.docker")
    if not os.path.exists(env_file):
        env_file = os.path.join(os.path.dirname(__file__), "..", ".env.docker")

    if os.path.exists(env_file):
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")

    return ""


def _authorize_url(client_id: str, scopes: list[str]) -> str:
    # force_verify: see the module docstring.
    return (
        f"https://id.twitch.tv/oauth2/authorize?response_type=code&force_verify=true"
        f"&client_id={client_id}&redirect_uri={REDIRECT_URI}"
        f"&scope={'+'.join(scopes)}"
    )


def _print_next_steps() -> None:
    print("-" * 60)
    print("Twitch shows a consent screen naming the account being authorised.")
    print("Check it is the account named above before clicking Authorize; if not,")
    print("use 'Not you?' on that screen, or a private window logged in as it.")
    print("After authorising, the page won't load (nothing on localhost:3000).")
    print("Copy the 'code' parameter from the browser URL bar, then run:")
    print("  python tools/twitch_auth.py exchange THE_CODE")
    print("and confirm the account with: python tools/twitch_auth.py validate TOKEN")


def cmd_url_chatter(client_id: str) -> None:
    """Print the single OAuth URL a chatter (viewer) bot needs."""
    print("=" * 60)
    print("CHATTER BOT TOKEN: log in as the bot account (a plain Twitch account)")
    print("=" * 60)
    print(f"\nScopes ({len(CHATTER_SCOPES)}):")
    for s in CHATTER_SCOPES:
        print(f"  - {s}")
    print(f"\nURL:\n{_authorize_url(client_id, CHATTER_SCOPES)}\n")
    print("No broadcaster token is needed: a chatter bot works in any channel")
    print("without anything from the streamer. Set TWITCH_BOT_ROLE=chatter.")
    _print_next_steps()


def cmd_url(client_id: str) -> None:
    """Print OAuth URLs for both bot and broadcaster."""
    print("=" * 60)
    print("BOT TOKEN: log in as the bot account (e.g. novabot). The bot's")
    print("moderator scopes need only the bot account, never the channel owner.")
    print("=" * 60)
    print(f"\nScopes ({len(BOT_SCOPES)}):")
    for s in BOT_SCOPES:
        print(f"  - {s}")
    print(f"\nURL:\n{_authorize_url(client_id, BOT_SCOPES)}\n")

    print("=" * 60)
    print("BROADCASTER TOKEN: log in as the channel owner (e.g. nova)")
    print("=" * 60)
    print(f"\nScopes ({len(BROADCASTER_SCOPES)}):")
    for s in BROADCASTER_SCOPES:
        print(f"  - {s}")
    print(f"\nURL:\n{_authorize_url(client_id, BROADCASTER_SCOPES)}\n")

    _print_next_steps()


def cmd_exchange(client_id: str, client_secret: str, code: str) -> None:
    """Exchange an authorization code for access + refresh tokens."""
    if not client_secret:
        print("Error: TWITCH_CLIENT_SECRET not set.")
        sys.exit(1)

    resp = httpx.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        },
    )

    data = resp.json()
    if "access_token" in data:
        print("Success! Add these to your .env.docker:\n")
        print(f"  ACCESS_TOKEN={data['access_token']}")
        print(f"  REFRESH_TOKEN={data['refresh_token']}")
        print(f"\n  Scopes: {' '.join(data.get('scope', []))}")
        print(f"  Token type: {data.get('token_type')}")
        print(f"  Expires in: {data.get('expires_in')}s")
    else:
        print(f"Error: {json.dumps(data, indent=2)}")


def cmd_validate(token: str) -> None:
    """Validate a token and show its scopes."""
    resp = httpx.get(
        "https://id.twitch.tv/oauth2/validate",
        headers={"Authorization": f"OAuth {token}"},
    )
    data = resp.json()
    if "login" in data:
        print(f"Valid! User: {data['login']} (ID: {data['user_id']})")
        print(f"Scopes ({len(data.get('scopes', []))}):")
        for s in data.get("scopes", []):
            print(f"  - {s}")
        print(f"Expires in: {data.get('expires_in', '?')}s")
    else:
        print(f"Invalid: {json.dumps(data, indent=2)}")


def main():
    parser = argparse.ArgumentParser(description="Twitch OAuth helper for Nymeria")
    sub = parser.add_subparsers(dest="command")

    url = sub.add_parser("url", help="Print OAuth URLs for bot and broadcaster")
    url.add_argument(
        "--role",
        choices=["moderator", "chatter"],
        default="moderator",
        help="moderator: bot + broadcaster URLs (default); chatter: one chat-only URL",
    )

    ex = sub.add_parser("exchange", help="Exchange auth code for tokens")
    ex.add_argument("code", help="Authorization code from redirect URL")

    val = sub.add_parser("validate", help="Validate a token")
    val.add_argument("token", help="Access token to validate")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    client_id = load_env("TWITCH_CLIENT_ID")
    if not client_id:
        print("Error: TWITCH_CLIENT_ID not set in environment or .env.docker")
        sys.exit(1)

    if args.command == "url":
        if args.role == "chatter":
            cmd_url_chatter(client_id)
        else:
            cmd_url(client_id)
    elif args.command == "exchange":
        client_secret = load_env("TWITCH_CLIENT_SECRET")
        cmd_exchange(client_id, client_secret, args.code)
    elif args.command == "validate":
        cmd_validate(args.token)


if __name__ == "__main__":
    main()
