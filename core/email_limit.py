"""Daily cap on outbound mail.

One database row, locked, for the UTC day. The reservation is kept only
when the send succeeds. A failed send puts it back. This is the backstop
for a wave that gets past the form checks.

``EMAIL_DAILY_SEND_LIMIT`` defaults to 100. A negative or non-integer
value fails closed and sends nothing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)


def utc_today():
    return datetime.now(dt_timezone.utc).date()


def daily_limit():
    """Return the cap, or None when the setting is unusable."""
    raw = getattr(settings, "EMAIL_DAILY_SEND_LIMIT", 100)
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    return int(text)


def reserve_daily_send(count: int = 1) -> bool:
    """Reserve ``count`` sends for today. False means do not send."""
    if count < 1:
        return False
    limit = daily_limit()
    if limit is None:
        logger.error("EMAIL_DAILY_SEND_LIMIT is invalid; not sending mail")
        return False
    today = utc_today()
    with transaction.atomic():
        row = _locked(today)
        if row.sent_count + count > limit:
            return False
        row.sent_count += count
        row.save(update_fields=["day", "sent_count"])
    return True


def release_daily_send(count: int = 1) -> None:
    """Give back a reservation after a send fails.

    A reservation from the previous UTC day is not taken off today's count.
    """
    if count < 1:
        return
    today = utc_today()
    with transaction.atomic():
        row, _created = _get(today)
        if row.day != today:
            row.day = today
            row.sent_count = 0
        else:
            row.sent_count = max(0, row.sent_count - count)
        row.save(update_fields=["day", "sent_count"])


def sent_today() -> int:
    from .models import EmailDailyCounter

    row = EmailDailyCounter.objects.filter(pk=1).first()
    if row is None or row.day != utc_today():
        return 0
    return row.sent_count


def _locked(today):
    row, _created = _get(today)
    if row.day != today:
        row.day = today
        row.sent_count = 0
    return row


def _get(today):
    from .models import EmailDailyCounter

    return EmailDailyCounter.objects.select_for_update().get_or_create(
        pk=1,
        defaults={"day": today, "sent_count": 0},
    )
