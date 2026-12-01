"""Cloudflare Turnstile step-up for public forms.

``screen_public_post`` calls :func:`turnstile_failure` only after the
honeypot, rate limit, and time trap would allow the post. The widget does
not replace those checks. A CAPTCHA farm can solve it.

The browser posts ``cf-turnstile-response``. This module sends that token
to Siteverify. The client callback is not evidence. A token is accepted
only when ``success`` is boolean true, ``error-codes`` is empty, ``action``
matches the form scope, ``hostname`` is one this deployment serves, and
``challenge_ts`` is within 300 seconds (5 seconds of future skew allowed).

Tokens are single-use. The SHA-256 is claimed in the cache before
Siteverify. A replay does not call Siteverify again. A transport failure
drops the claim and still rejects.

``TURNSTILE_SITE_KEY`` is public. ``TURNSTILE_SECRET_KEY`` stays on the
server. Neither is committed. Either key set means the check is on. A
deployed host with either key missing or invalid fails closed. Local
runserver with both unset skips the widget and the check. There is no
switch that turns the check off in production.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

TURNSTILE_FIELD = "cf-turnstile-response"
SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
REASON_TURNSTILE = "turnstile"

SIGNUP_ACTION = "signup"
RESEND_ACTION = "resend"
RESET_ACTION = "reset"
ADD_EMAIL_ACTION = "add_email"
KNOWN_ACTIONS = frozenset(
    {SIGNUP_ACTION, RESEND_ACTION, RESET_ACTION, ADD_EMAIL_ACTION}
)

_TOKEN_TTL_SECONDS = 300
_CLOCK_SKEW_SECONDS = 5
_TIMEOUT_SECONDS = 10
_MAX_RESPONSE_BYTES = 65536
_MAX_TOKEN_LENGTH = 2048
_DEPLOY_MARKER = Path("/data/django-apps/opentd")
_DEPLOY_ENVS = frozenset({"stage", "prod", "production"})
_SITE_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the secret is not sent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def turnstile_widget_site_key() -> str:
    """Public site key, or empty when the widget stays off."""
    if not _secret() or not _site_key_safe():
        return ""
    return _site_key_safe()


def turnstile_enforced() -> bool:
    """True when a missing or bad token must be rejected."""
    if _secret() or _site_key():
        return True
    return _deployed()


def warn_if_unconfigured() -> None:
    """Log once at startup when a deployed host cannot verify tokens."""
    if _deployed() and not (_secret() and _site_key_safe()):
        _log_misconfigured()


def turnstile_failure(request, *, action: str, now=None) -> str:
    """Return ``turnstile`` when the token must be rejected, else ``""``.

    Does nothing when the check is off. An unknown action fails closed.
    """
    if not turnstile_enforced():
        return ""
    if action not in KNOWN_ACTIONS:
        logger.warning("Turnstile rejected: bad-action")
        return REASON_TURNSTILE
    if not _secret() or not _site_key_safe():
        _log_misconfigured()
        return REASON_TURNSTILE
    token = _token(request.POST.get(TURNSTILE_FIELD))
    if token is None:
        logger.warning("Turnstile rejected: missing-token")
        return REASON_TURNSTILE
    if not _claim(token):
        logger.warning("Turnstile rejected: duplicate")
        return REASON_TURNSTILE
    payload = _post_siteverify(token, _client_ip(request))
    if payload is None:
        _release(token)
        logger.warning("Turnstile rejected: siteverify-error")
        return REASON_TURNSTILE
    reason = _payload_failure(payload, action=action, now=now)
    if reason:
        logger.warning("Turnstile rejected: %s", reason)
        return REASON_TURNSTILE
    return ""


def _payload_failure(payload, *, action: str, now) -> str:
    if payload.get("success") is not True or _error_codes(payload):
        return "siteverify-false"
    if payload.get("action") != action:
        return "action"
    if not _hostname_ok(payload.get("hostname")):
        return "hostname"
    if not _age_ok(payload.get("challenge_ts"), now):
        return "expired"
    return ""


def _post_siteverify(token: str, remoteip: str | None) -> dict | None:
    body = {"secret": _secret(), "response": token}
    if remoteip:
        body["remoteip"] = remoteip
    request = urllib.request.Request(
        SITEVERIFY_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "opentd-turnstile",
        },
        method="POST",
    )
    try:
        with _open(request) as response:
            status = getattr(response, "status", None) or response.getcode()
            if status != 200:
                return None
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    if len(raw) > _MAX_RESPONSE_BYTES:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _open(request):
    opener = urllib.request.build_opener(_NoRedirect)
    return opener.open(request, timeout=_TIMEOUT_SECONDS)


def _secret() -> str:
    return str(getattr(settings, "TURNSTILE_SECRET_KEY", "") or "").strip()


def _site_key() -> str:
    return str(getattr(settings, "TURNSTILE_SITE_KEY", "") or "").strip()


def _site_key_safe() -> str:
    key = _site_key()
    if _SITE_KEY_RE.fullmatch(key):
        return key
    return ""


def _deployed() -> bool:
    env = str(getattr(settings, "TBYE_DEPLOY_ENV", "") or "").strip().lower()
    if env in _DEPLOY_ENVS:
        return True
    if _running_tests():
        return False
    return _DEPLOY_MARKER.is_dir()


def _running_tests() -> bool:
    import sys

    return "test" in sys.argv


def _token(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    if not token or len(token) > _MAX_TOKEN_LENGTH or "\x00" in token:
        return None
    return token


def _token_key(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"turnstile:used:{digest}"


def _claim(token: str) -> bool:
    try:
        return bool(cache.add(_token_key(token), 1, timeout=_TOKEN_TTL_SECONDS))
    except Exception:
        logger.exception("Turnstile token cache error")
        return False


def _release(token: str) -> None:
    try:
        cache.delete(_token_key(token))
    except Exception:
        logger.exception("Turnstile token cache release failed")


def _client_ip(request) -> str | None:
    from .antispam import client_ip

    return client_ip(request)


def _hostname_ok(value) -> bool:
    if not isinstance(value, str):
        return False
    host = value.strip().lower().rstrip(".")
    if not host or host not in _allowed_hostnames():
        return False
    return True


def _allowed_hostnames() -> frozenset[str]:
    names = set()
    domain = str(getattr(settings, "SITE_DOMAIN", "") or "").strip().lower().rstrip(".")
    if domain:
        names.add(domain)
    public = str(getattr(settings, "PUBLIC_BASE_URL", "") or "").strip()
    host = (urlparse(public).hostname or "").lower().rstrip(".")
    if host:
        names.add(host)
    for name in list(names):
        if name and not name.startswith("www."):
            names.add("www." + name)
    if not _deployed():
        names.update({"localhost", "127.0.0.1", "::1"})
    return frozenset(names)


def _age_ok(value, now) -> bool:
    age = _challenge_age(value, now)
    if age is None:
        return False
    return -_CLOCK_SKEW_SECONDS <= age <= _TOKEN_TTL_SECONDS


def _challenge_age(value, now) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        solved = datetime.fromisoformat(text)
    except ValueError:
        return None
    if solved.tzinfo is None:
        return None
    current = time.time() if now is None else float(now)
    moment = datetime.fromtimestamp(current, tz=timezone.utc)
    return (moment - solved.astimezone(timezone.utc)).total_seconds()


def _error_codes(payload) -> list[str]:
    raw = payload.get("error-codes", [])
    if raw is None:
        return []
    if not isinstance(raw, list):
        return ["bad-error-codes"]
    return [str(item).strip() for item in raw if str(item).strip()]


def _log_misconfigured() -> None:
    logger.error(
        "Turnstile keys are missing or invalid. Public forms fail closed "
        "until TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY are both set."
    )
