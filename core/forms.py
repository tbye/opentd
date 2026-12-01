"""Auth forms for the public signup, password reset, and add-email posts."""

from __future__ import annotations

import re
import unicodedata

from allauth.account.forms import AddEmailForm, ResetPasswordForm, SignupForm
from django import forms
from django.core.exceptions import ValidationError

from .antispam import AntispamFormMixin
from .turnstile import turnstile_widget_site_key

_MAX_NAME_WORDS = 4
_MAX_NAME_WORD_CHARS = 50
_APOSTROPHE_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u02bc": "'",
        "\u2032": "'",
        "\u2010": "-",
        "\u2011": "-",
        "\u2013": "-",
        "\u2014": "-",
    }
)
_INITIALS_WORD = re.compile(r"^(?:[^\W\d_]{1,3}\.){1,4}$")
_NAME_WORD = re.compile(r"^[^\W\d_]+(?:[-'][^\W\d_]+)*$")
_URL_IN_NAME = re.compile(
    r"https?://|ftp://|javascript:|www\.",
    re.IGNORECASE,
)
_MARKUP_IN_NAME = re.compile(r"[<>]|</|/>|&(?:#\d+|#x[\da-f]+|[a-z]+);", re.IGNORECASE)
_LINK_TOKENS = frozenset({"www", "http", "https", "ftp"})


def clean_person_name(value, *, label):
    """Normalize a person name or raise ValidationError.

    Allowed: Unicode letters, spaces, hyphens, apostrophes, and initials
    (J., Jr., J.R., St.). Curly apostrophes and dash variants fold to ASCII.
    Rejected, not truncated: URLs, HTML, control and format characters,
    digits, more than 4 words, and any word longer than 50 characters.
    """
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    text = text.translate(_APOSTROPHE_TRANSLATION)
    kept = []
    for char in text:
        if char == " ":
            kept.append(char)
            continue
        category = unicodedata.category(char)
        if category == "Zs":
            kept.append(" ")
            continue
        if category.startswith("C") or category in {"Zl", "Zp"}:
            raise ValidationError(
                f"Enter a {label} without line breaks or special characters."
            )
        kept.append(char)
    text = "".join(kept)
    text = re.sub(r"\s*([-'])\s*", r"\1", text)
    text = re.sub(r" +", " ", text).strip()
    if not text:
        raise ValidationError(f"Enter a {label}.")
    if _MARKUP_IN_NAME.search(text) or any(char in text for char in "<>&"):
        raise ValidationError(f"Enter a {label} without symbols or formatting.")
    if _URL_IN_NAME.search(text):
        raise ValidationError(f"Enter a {label} without links or web addresses.")
    words = text.split(" ")
    for word in words:
        if (
            _URL_IN_NAME.search(word)
            or word.lower() in _LINK_TOKENS
            or ("." in word and not _INITIALS_WORD.match(word))
        ):
            raise ValidationError(f"Enter a {label} without links or web addresses.")
    if len(words) > _MAX_NAME_WORDS:
        raise ValidationError(
            f"Enter a shorter {label} (up to {_MAX_NAME_WORDS} words)."
        )
    for word in words:
        if len(word) > _MAX_NAME_WORD_CHARS:
            raise ValidationError(f"Enter a shorter {label}.")
        if _INITIALS_WORD.match(word) or _NAME_WORD.match(word):
            continue
        if any(char.isdigit() for char in word):
            raise ValidationError(f"Enter a {label} using letters, not numbers.")
        raise ValidationError(
            f"Enter a {label} using only letters, spaces, hyphens, and apostrophes."
        )
    return text


class ClosedBetaSignupForm(AntispamFormMixin, SignupForm):
    """Signup form. The view accepts or rejects the post."""


class PublicResetPasswordForm(AntispamFormMixin, ResetPasswordForm):
    """Password reset form. The view accepts or rejects the post."""


class PublicAddEmailForm(AntispamFormMixin, AddEmailForm):
    """Add-email form. The view accepts or rejects the post."""


def turnstile_context() -> dict:
    site_key = turnstile_widget_site_key()
    enabled = bool(site_key)
    return {
        "turnstile_enabled": enabled,
        "turnstile_site_key": site_key,
        "turnstile_required": enabled,
    }
