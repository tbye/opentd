"""Public-form abuse checks for signup, password reset, and add-email.

Call :func:`screen_public_post` once, before creating a row or sending mail.
CSRF stays on. It shows the client loaded a form from this site. A program
that loaded the form can still post it. These checks are the next layer.

Order: honeypot, rate limit, time trap, then Turnstile. A denial uses the
success response. Nothing is created and nothing is sent. The reason is
logged here and is not shown to the client.

Client IP is ``REMOTE_ADDR``. ``X-Forwarded-For`` is read only when that
peer is listed in ``ANTISPAM_TRUSTED_PROXIES``. ``X-Real-IP`` and
``CF-Connecting-IP`` are never read.

Counters use Django's default cache. This project does not set ``CACHES``,
so the backend is the per-process local-memory cache. Gunicorn runs three
workers, and each worker has its own counters until ``CACHES`` points at a
shared backend. A cache error fails closed.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import time
from dataclasses import dataclass

from django import forms
from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, Signer, TimestampSigner, b62_decode

from .turnstile import KNOWN_ACTIONS, REASON_TURNSTILE, turnstile_failure

logger = logging.getLogger(__name__)

HONEYPOT_FIELD = "fax_number"
TIME_TRAP_FIELD = "form_opened"
ANTISPAM_FIELD_NAMES = (HONEYPOT_FIELD, TIME_TRAP_FIELD)

REASON_HONEYPOT = "honeypot"
REASON_MISSING = "missing"
REASON_INVALID = "invalid"
REASON_TOO_FAST = "too_fast"
REASON_EXPIRED = "expired"
REASON_RATE_LIMITED = "rate_limited"

SIGNUP_SCOPE = "signup"
RESEND_SCOPE = "resend"
RESET_SCOPE = "reset"
ADD_EMAIL_SCOPE = "add_email"

_DEFAULT_SIGNUP_IP_LIMIT = 5
_DEFAULT_SIGNUP_EMAIL_LIMIT = 5
_DEFAULT_RESEND_IP_LIMIT = 10
_DEFAULT_RESEND_EMAIL_LIMIT = 3
_DEFAULT_RESEND_COOLDOWN_SECONDS = 5 * 60
_UNSET = object()

_TIME_TRAP_SALT = "core.antispam.time_trap"
_TIME_TRAP_VALUE = "1"
_SCOPE_RE = re.compile(r"[a-z0-9_-]{1,32}\Z")
HONEYPOT_STYLE = (
    "position:absolute;left:-10000px;top:auto;width:1px;height:1px;overflow:hidden;"
)


@dataclass(frozen=True)
class AntispamDecision:
    """Outcome of a public-form check. ``reason`` is empty when allowed."""

    allowed: bool
    reason: str = ""


class HoneypotWidget(forms.TextInput):
    """CSS-hidden text input. The type stays ``text``."""

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        widget = context["widget"]
        widget["type"] = "text"
        widget["attrs"]["tabindex"] = "-1"
        widget["attrs"]["autocomplete"] = "off"
        widget["attrs"]["aria-hidden"] = "true"
        widget["attrs"]["style"] = HONEYPOT_STYLE
        return context


class HoneypotField(forms.CharField):
    def __init__(self, **kwargs):
        kwargs["required"] = False
        kwargs["label"] = ""
        kwargs["widget"] = HoneypotWidget()
        super().__init__(**kwargs)


def attach_antispam_fields(form) -> None:
    """Add the honeypot and signed time trap if they are not already there.

    Calling this twice keeps the token already on the form.
    """
    if HONEYPOT_FIELD not in form.fields:
        form.fields[HONEYPOT_FIELD] = HoneypotField()
    if TIME_TRAP_FIELD not in form.fields:
        form.fields[TIME_TRAP_FIELD] = forms.CharField(
            required=False,
            label="",
            widget=forms.HiddenInput,
            initial=issue_time_trap(),
        )


class AntispamFormMixin:
    """Attach the honeypot and time trap after the form builds its fields.

    Put this mixin first. The view calls :func:`screen_public_post`.
    """

    def __init__(self, *args, **kwargs):
        kwargs.pop("request", None)
        super().__init__(*args, **kwargs)
        attach_antispam_fields(self)


def honeypot_tripped(data) -> bool:
    """True when the honeypot has a non-whitespace value. Whitespace does not trip."""
    if not data:
        return False
    if hasattr(data, "getlist"):
        values = data.getlist(HONEYPOT_FIELD)
    else:
        value = data.get(HONEYPOT_FIELD)
        if value is None:
            return False
        values = value if isinstance(value, (list, tuple)) else [value]
    return any(str(item).strip() for item in values)


def issue_time_trap() -> str:
    """Signed token whose timestamp is the moment the form was rendered."""
    return TimestampSigner(salt=_TIME_TRAP_SALT).sign(_TIME_TRAP_VALUE)


def time_trap_failure(token, *, now=None) -> str | None:
    """Return a reason code, or None when the token is old enough to accept.

    Missing, forged, tampered, future-dated, too-fast, and expired tokens
    fail closed. They do not raise.
    """
    if token is None or not isinstance(token, str) or token.strip() == "":
        if token is None or (isinstance(token, str) and token.strip() == ""):
            return REASON_MISSING
        return REASON_INVALID
    signer = TimestampSigner(salt=_TIME_TRAP_SALT)
    try:
        signed_value = Signer.unsign(signer, token)
        value, ts_text = signed_value.rsplit(signer.sep, 1)
        issued = b62_decode(ts_text)
    except (BadSignature, ValueError, TypeError):
        return REASON_INVALID
    if value != _TIME_TRAP_VALUE:
        return REASON_INVALID
    current = time.time() if now is None else float(now)
    age = current - issued
    if age < -_clock_skew():
        return REASON_INVALID
    if age < _min_seconds():
        return REASON_TOO_FAST
    if age > _max_age():
        return REASON_EXPIRED
    return None


def normalize_email(email) -> str:
    return str(email or "").strip().lower()


def client_ip(request) -> str | None:
    """Client IP, or None when the address is missing or the proxy header is bad."""
    peer = _canonical_ip(request.META.get("REMOTE_ADDR"))
    if peer is None:
        return None
    trusted = _trusted_proxies()
    if peer not in trusted:
        return peer
    return _forwarded_client(request.META.get("HTTP_X_FORWARDED_FOR"), trusted)


def rate_limit_blocks(
    request,
    *,
    email=None,
    scope="public",
    ip_limit=_UNSET,
    email_limit=_UNSET,
    cooldown_seconds=0,
) -> bool:
    """Count this attempt and return True when the IP, email, or cooldown blocks it.

    A missing client IP fails closed. The email bucket is still counted, so
    a caller with no address cannot hammer one mailbox for free. A cache
    error fails closed.
    """
    if not _valid_scope(scope):
        return True
    resolved_ip = _resolve_limit(ip_limit, "ANTISPAM_IP_LIMIT", 10)
    resolved_email = _resolve_limit(email_limit, "ANTISPAM_EMAIL_LIMIT", 5)
    ip = client_ip(request)
    blocked = ip is None
    if ip is not None and not _hit(
        f"antispam:{scope}:ip:{ip}",
        resolved_ip,
        _window("ANTISPAM_IP_WINDOW_SECONDS", 3600),
    ):
        blocked = True
    normalized = normalize_email(email)
    if normalized and not _hit(
        f"antispam:{scope}:email:{_email_digest(normalized)}",
        resolved_email,
        _window("ANTISPAM_EMAIL_WINDOW_SECONDS", 3600),
    ):
        blocked = True
    if _cooldown_blocks(scope, normalized, cooldown_seconds):
        blocked = True
    return blocked


def check_request(
    request,
    *,
    email=None,
    scope="public",
    now=None,
    ip_limit=_UNSET,
    email_limit=_UNSET,
    cooldown_seconds=0,
) -> AntispamDecision:
    """Honeypot, then rate limit, then time trap.

    A non-POST is rejected and does not count. The rate limit still counts
    a honeypot submit. Honeypot wins over the other reasons.
    """
    if request.method != "POST":
        return AntispamDecision(False, REASON_INVALID)
    tripped = honeypot_tripped(request.POST)
    blocked = rate_limit_blocks(
        request,
        email=email,
        scope=scope,
        ip_limit=ip_limit,
        email_limit=email_limit,
        cooldown_seconds=cooldown_seconds,
    )
    trap = time_trap_failure(request.POST.get(TIME_TRAP_FIELD), now=now)
    if tripped:
        return AntispamDecision(False, REASON_HONEYPOT)
    if blocked:
        return AntispamDecision(False, REASON_RATE_LIMITED)
    if trap:
        return AntispamDecision(False, trap)
    return AntispamDecision(True, "")


def screen_public_post(request, *, email=None, scope, now=None) -> AntispamDecision:
    """Run the public-form checks once, before any create, mail, or staff notify.

    Signup and resend use their own limits. Password reset and add-email use
    the generic public limits. An unknown scope is rejected and does not count.
    Turnstile runs only when the earlier checks would allow the post.
    """
    if scope not in KNOWN_ACTIONS:
        decision = AntispamDecision(False, REASON_INVALID)
        _log_denial(scope, decision)
        return decision
    if scope == SIGNUP_SCOPE:
        decision = check_request(
            request,
            email=email,
            scope=scope,
            now=now,
            ip_limit=_limit("ANTISPAM_SIGNUP_IP_LIMIT", _DEFAULT_SIGNUP_IP_LIMIT),
            email_limit=_limit(
                "ANTISPAM_SIGNUP_EMAIL_LIMIT",
                _DEFAULT_SIGNUP_EMAIL_LIMIT,
            ),
        )
    elif scope == RESEND_SCOPE:
        decision = check_request(
            request,
            email=email,
            scope=scope,
            now=now,
            ip_limit=_limit("ANTISPAM_RESEND_IP_LIMIT", _DEFAULT_RESEND_IP_LIMIT),
            email_limit=_limit(
                "ANTISPAM_RESEND_EMAIL_LIMIT",
                _DEFAULT_RESEND_EMAIL_LIMIT,
            ),
            cooldown_seconds=_resend_cooldown_seconds(),
        )
    else:
        decision = check_request(
            request,
            email=email,
            scope=scope,
            now=now,
        )
    if decision.allowed and turnstile_failure(request, action=scope, now=now):
        decision = AntispamDecision(False, REASON_TURNSTILE)
    if not decision.allowed:
        _log_denial(scope, decision)
    return decision


def _log_denial(scope, decision: AntispamDecision) -> None:
    logger.warning("antispam denied scope=%s reason=%s", scope, decision.reason)


def _canonical_ip(raw) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _trusted_proxies() -> set[str]:
    raw = getattr(settings, "ANTISPAM_TRUSTED_PROXIES", ()) or ()
    found = set()
    for item in raw:
        ip = _canonical_ip(item)
        if ip:
            found.add(ip)
    return found


def _forwarded_client(header, trusted: set[str]) -> str | None:
    """Rightmost forwarded address that is not itself a trusted proxy."""
    if not header or not str(header).strip():
        return None
    parts = [part.strip() for part in str(header).split(",") if part.strip()]
    if not parts:
        return None
    for part in reversed(parts):
        ip = _canonical_ip(part)
        if ip is None:
            return None
        if ip in trusted:
            continue
        return ip
    return None


def _clock_skew() -> float:
    return _non_negative("ANTISPAM_CLOCK_SKEW_SECONDS", 5)


def _min_seconds() -> float:
    return _non_negative("ANTISPAM_MIN_SUBMIT_SECONDS", 3)


def _max_age() -> float:
    return _non_negative("ANTISPAM_MAX_AGE_SECONDS", 2 * 60 * 60)


def _non_negative(name: str, default: float) -> float:
    try:
        value = float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return float(default)
    if value < 0:
        return float(default)
    return value


def _limit(name: str, default: int):
    try:
        value = int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return None
    if value < 1:
        return None
    return value


def _resolve_limit(explicit, setting: str, default: int):
    if explicit is _UNSET:
        return _limit(setting, default)
    try:
        value = int(explicit)
    except (TypeError, ValueError):
        return None
    if value < 1:
        return None
    return value


def _resend_cooldown_seconds():
    """Zero disables the cooldown. A negative or non-integer value fails closed."""
    try:
        value = int(
            getattr(
                settings,
                "ANTISPAM_RESEND_COOLDOWN_SECONDS",
                _DEFAULT_RESEND_COOLDOWN_SECONDS,
            )
        )
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return value


def _cooldown_blocks(scope: str, normalized: str, seconds) -> bool:
    if not normalized:
        return False
    if seconds is None:
        return True
    try:
        window = int(seconds)
    except (TypeError, ValueError):
        return True
    if window < 1:
        return False
    key = f"antispam:{scope}:cooldown:{_email_digest(normalized)}"
    try:
        added = cache.add(key, 1, timeout=window)
    except Exception:
        logger.exception("Antispam cooldown cache error")
        return True
    return not added


def _window(name: str, default: int):
    try:
        value = int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return None
    if value < 1:
        return None
    return value


def _valid_scope(scope) -> bool:
    return isinstance(scope, str) and _SCOPE_RE.fullmatch(scope) is not None


def _email_digest(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _hit(key: str, limit, window) -> bool:
    """Return True when this hit is still inside the fixed window."""
    if limit is None or window is None:
        return False
    try:
        added = cache.add(key, 1, timeout=window)
        if added:
            return True
        try:
            count = cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=window)
            return True
    except Exception:
        logger.exception("Antispam rate limit cache error")
        return False
    return count <= limit
