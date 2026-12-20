"""Security regressions for the http_poll trigger egress."""

from __future__ import annotations

import pytest

from nymeria.core.http_policy import HTTPPolicyViolation
from nymeria.triggers.sources.http_poll_source import HTTPPollSource


def test_http_poll_check_blocks_loopback_url():
    source = HTTPPollSource()

    with pytest.raises(HTTPPolicyViolation):
        source.check({"url": "http://127.0.0.1:8000/status"}, {})


def test_http_poll_check_blocks_metadata_ip():
    source = HTTPPollSource()

    with pytest.raises(HTTPPolicyViolation):
        source.check({"url": "http://169.254.169.254/latest/meta-data/"}, {})


def test_http_poll_validate_config_rejects_private_literal():
    source = HTTPPollSource()

    ok, _msg = source.validate_config({"url": "http://10.0.0.5/health"})
    assert ok is False


def test_http_poll_validate_config_allows_public_url():
    source = HTTPPollSource()

    ok, _msg = source.validate_config({"url": "https://api.example.com/status"})
    assert ok is True


@pytest.mark.parametrize(
    ("url", "reason", "host"),
    [
        ("http://169.254.169.254/latest?token=URLTOKEN123", "metadata_target", "169.254.169.254"),
        ("http://user:URLTOKEN123@10.0.0.5/health?key=x", "private_network", "10.0.0.5"),
    ],
    ids=["metadata-query-token", "private-userinfo-token"],
)
def test_http_poll_refusal_names_the_reason_and_host_never_the_url(url, reason, host):
    """The refusal reaches chat replies (`/triggers create --source http_poll`)
    and REST errors, and a poll URL's query string or userinfo can carry a
    token: the message says why and which host, not what the URL was."""
    ok, message = HTTPPollSource().validate_config({"url": url})

    assert ok is False
    assert f"({reason})" in message
    assert f"host {host}" in message
    assert "URLTOKEN123" not in message
    assert "/latest" not in message and "/health" not in message
