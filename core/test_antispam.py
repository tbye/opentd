"""Public-form abuse checks for signup, password reset, and add-email."""

from __future__ import annotations

import re
import time
from unittest.mock import patch
from urllib.error import URLError

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import QueryDict
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from .antispam import (
    ADD_EMAIL_SCOPE,
    HONEYPOT_STYLE,
    RESET_SCOPE,
    SIGNUP_SCOPE,
    attach_antispam_fields,
    client_ip,
    honeypot_tripped,
    issue_time_trap,
    screen_public_post,
    time_trap_failure,
)
from .forms import ClosedBetaSignupForm, clean_person_name
from .models import EmailDailyCounter, SignupApplication

PASSWORD = "Correct-Horse-Battery-9"
LOC_MEM_MAIL = "django.core.mail.backends.locmem.EmailBackend"


def aged_token(seconds_ago: float) -> str:
    issued = time.time() - seconds_ago
    with patch("django.core.signing.time.time", return_value=issued):
        return issue_time_trap()


def _username(email: str) -> str:
    local = re.sub(r"[^a-z0-9]", "", email.split("@", 1)[0].lower())
    return ("u" + local)[:30] or "userone"


class _PublicFormMixin:
    """Shared denial checks. Subclasses are the concrete TestCases."""

    url_name = ""
    success_url_name = ""
    turnstile_action = ""
    ip_limit_setting = ""
    email_limit_setting = ""

    def setUp(self):
        cache.clear()
        EmailDailyCounter.objects.all().delete()
        self.client = Client()
        self.prepare_client()

    def prepare_client(self):
        return None

    def base_data(self, email: str) -> dict:
        raise NotImplementedError

    def prepare_recipient(self, email: str):
        return None

    def assert_no_effect(self, email: str):
        raise NotImplementedError

    def assert_effect(self, email: str):
        raise NotImplementedError

    def post(self, email, *, token="default", fax="", extra=None, **kwargs):
        data = self.base_data(email)
        data["fax_number"] = fax
        if token == "default":
            token = aged_token(30)
        if token is not None:
            data["form_opened"] = token
        if extra:
            data.update(extra)
        return self.client.post(reverse(self.url_name), data, **kwargs)

    def assert_silent(self, response, email):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse(self.success_url_name))
        self.assert_no_effect(email)
        self.assertEqual(len(mail_outbox()), 0)

    def test_get_renders_honeypot_and_time_trap(self):
        response = self.client.get(reverse(self.url_name))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        fax = re.search(r"<input[^>]*name=\"fax_number\"[^>]*>", html)
        self.assertIsNotNone(fax)
        tag = fax.group(0)
        self.assertIn('type="text"', tag)
        self.assertIn('tabindex="-1"', tag)
        self.assertIn('autocomplete="off"', tag)
        self.assertIn('aria-hidden="true"', tag)
        self.assertIn(HONEYPOT_STYLE, tag)
        opened = re.search(r"<input[^>]*name=\"form_opened\"[^>]*>", html)
        self.assertIsNotNone(opened)
        self.assertIn('type="hidden"', opened.group(0))
        self.assertNotIn("challenges.cloudflare.com", html)

    def test_filled_honeypot_is_silent_success(self):
        email = "bot-honeypot@example.com"
        self.prepare_recipient(email)
        response = self.post(email, fax="http://spam.example")
        self.assert_silent(response, email)

    def test_whitespace_honeypot_is_a_real_submit(self):
        email = "real-space@example.com"
        self.prepare_recipient(email)
        response = self.post(email, fax="   \t  ")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse(self.success_url_name))
        self.assert_effect(email)

    def test_too_fast_token_is_silent_success(self):
        email = "bot-fast@example.com"
        self.prepare_recipient(email)
        response = self.post(email, token=aged_token(0))
        self.assert_silent(response, email)

    def test_missing_token_is_silent_success(self):
        email = "bot-missing@example.com"
        self.prepare_recipient(email)
        response = self.post(email, token=None)
        self.assert_silent(response, email)

    def test_forged_token_is_silent_success(self):
        email = "bot-forged@example.com"
        self.prepare_recipient(email)
        response = self.post(email, token="1:not-a-signature")
        self.assert_silent(response, email)

    def test_expired_token_is_silent_success(self):
        email = "bot-expired@example.com"
        self.prepare_recipient(email)
        response = self.post(email, token=aged_token(8000))
        self.assert_silent(response, email)

    def test_future_token_is_silent_success(self):
        email = "bot-future@example.com"
        self.prepare_recipient(email)
        response = self.post(email, token=aged_token(-30))
        self.assert_silent(response, email)

    @override_settings(ANTISPAM_SIGNUP_IP_LIMIT=1, ANTISPAM_IP_LIMIT=1)
    def test_ip_cap_spares_a_different_ip_and_scope(self):
        self.prepare_recipient("ip-a@example.com")
        self.prepare_recipient("ip-b@example.com")
        self.prepare_recipient("ip-c@example.com")
        self.post(
            "ip-a@example.com",
            fax="bot",
            REMOTE_ADDR="203.0.113.10",
        )
        denied = self.post("ip-b@example.com", REMOTE_ADDR="203.0.113.10")
        self.assert_silent(denied, "ip-b@example.com")
        allowed = self.post("ip-c@example.com", REMOTE_ADDR="203.0.113.11")
        self.assertEqual(allowed.status_code, 302)
        self.assert_effect("ip-c@example.com")

    @override_settings(ANTISPAM_SIGNUP_EMAIL_LIMIT=1, ANTISPAM_EMAIL_LIMIT=1)
    def test_email_cap_is_per_address(self):
        self.prepare_recipient("Same@Example.com")
        self.prepare_recipient("other@example.com")
        self.post(
            "Same@Example.com",
            fax="bot",
            REMOTE_ADDR="203.0.113.20",
        )
        denied = self.post("same@example.com", REMOTE_ADDR="203.0.113.21")
        self.assert_silent(denied, "same@example.com")
        allowed = self.post("other@example.com", REMOTE_ADDR="203.0.113.21")
        self.assertEqual(allowed.status_code, 302)
        self.assert_effect("other@example.com")

    def test_untrusted_peer_ignores_forwarded_for(self):
        with override_settings(**{self.ip_limit_setting: 1}):
            self.prepare_recipient("peer-a@example.com")
            self.prepare_recipient("peer-b@example.com")
            self.prepare_recipient("peer-c@example.com")
            self.post(
                "peer-a@example.com",
                fax="bot",
                REMOTE_ADDR="203.0.113.30",
                HTTP_X_FORWARDED_FOR="198.51.100.8",
            )
            denied = self.post(
                "peer-b@example.com",
                REMOTE_ADDR="203.0.113.30",
                HTTP_X_FORWARDED_FOR="198.51.100.9",
            )
            self.assert_silent(denied, "peer-b@example.com")
            allowed = self.post(
                "peer-c@example.com",
                REMOTE_ADDR="203.0.113.31",
                HTTP_X_FORWARDED_FOR="203.0.113.30",
            )
            self.assert_effect("peer-c@example.com")

    @override_settings(ANTISPAM_TRUSTED_PROXIES=["192.0.2.10"])
    def test_trusted_peer_uses_rightmost_untrusted_forwarded_ip(self):
        with override_settings(**{self.ip_limit_setting: 1}):
            self.prepare_recipient("fwd-a@example.com")
            self.prepare_recipient("fwd-b@example.com")
            self.prepare_recipient("fwd-c@example.com")
            self.post(
                "fwd-a@example.com",
                fax="bot",
                REMOTE_ADDR="192.0.2.10",
                HTTP_X_FORWARDED_FOR="198.51.100.1, 203.0.113.40, 192.0.2.10",
            )
            denied = self.post(
                "fwd-b@example.com",
                REMOTE_ADDR="192.0.2.10",
                HTTP_X_FORWARDED_FOR="198.51.100.2, 203.0.113.40",
            )
            self.assert_silent(denied, "fwd-b@example.com")
            allowed = self.post(
                "fwd-c@example.com",
                REMOTE_ADDR="192.0.2.10",
                HTTP_X_FORWARDED_FOR="203.0.113.40, 203.0.113.41",
            )
            self.assert_effect("fwd-c@example.com")

    @override_settings(ANTISPAM_TRUSTED_PROXIES=["192.0.2.10"])
    def test_trusted_peer_with_a_bad_header_fails_closed(self):
        email = "bad-header@example.com"
        self.prepare_recipient(email)
        response = self.post(
            email,
            REMOTE_ADDR="192.0.2.10",
            HTTP_X_FORWARDED_FOR="not-an-ip",
        )
        self.assert_silent(response, email)

    def test_turnstile_is_not_called_when_an_earlier_check_fails(self):
        email = "skip-verify@example.com"
        self.prepare_recipient(email)
        with override_settings(
            TURNSTILE_SITE_KEY="site-key",
            TURNSTILE_SECRET_KEY="secret-key",
            **{self.ip_limit_setting: 1},
        ):
            with patch("core.turnstile._open", side_effect=AssertionError("called")):
                honeypot = self.post(email, fax="bot")
                self.assert_silent(honeypot, email)
                too_fast = self.post(
                    "skip-fast@example.com",
                    token=aged_token(0),
                    REMOTE_ADDR="203.0.113.77",
                )
                self.prepare_recipient("skip-fast@example.com")
                # prepare after the post would be too late for reset; prepare first
        # The reset recipient for the second post must exist before the post.
        # Re-run the too-fast case explicitly so prepare happens first.
        cache.clear()
        with override_settings(
            TURNSTILE_SITE_KEY="site-key",
            TURNSTILE_SECRET_KEY="secret-key",
        ):
            with patch("core.turnstile._open", side_effect=AssertionError("called")):
                self.prepare_recipient("skip-fast2@example.com")
                too_fast = self.post("skip-fast2@example.com", token=aged_token(0))
                self.assert_silent(too_fast, "skip-fast2@example.com")
                self.prepare_recipient("skip-rate@example.com")
        with override_settings(
            TURNSTILE_SITE_KEY="site-key",
            TURNSTILE_SECRET_KEY="secret-key",
            **{self.ip_limit_setting: 1},
        ):
            with patch("core.turnstile._open", side_effect=AssertionError("called")):
                self.post("skip-rate@example.com", fax="bot", REMOTE_ADDR="203.0.113.78")
                self.prepare_recipient("skip-rate-b@example.com")
                limited = self.post(
                    "skip-rate-b@example.com",
                    REMOTE_ADDR="203.0.113.78",
                )
                self.assert_silent(limited, "skip-rate-b@example.com")

    def test_bad_turnstile_token_is_silent_success(self):
        email = "bad-token@example.com"
        self.prepare_recipient(email)
        with override_settings(
            TURNSTILE_SITE_KEY="site-key",
            TURNSTILE_SECRET_KEY="secret-key",
        ):
            with patch("core.turnstile._open", return_value=_body({"success": False})):
                response = self.post(email, extra={"cf-turnstile-response": "token-1"})
        self.assert_silent(response, email)

    @override_settings(TBYE_DEPLOY_ENV="prod", TURNSTILE_SITE_KEY="", TURNSTILE_SECRET_KEY="")
    def test_deployed_process_without_keys_fails_closed(self):
        email = "deployed-open@example.com"
        self.prepare_recipient(email)
        with patch("core.turnstile._open", side_effect=AssertionError("called")):
            response = self.post(email)
        self.assert_silent(response, email)

    @override_settings(
        TURNSTILE_SITE_KEY="site-key",
        TURNSTILE_SECRET_KEY="secret-key",
    )
    def test_widget_renders_for_this_scope(self):
        response = self.client.get(reverse(self.url_name))
        html = response.content.decode()
        self.assertIn("https://challenges.cloudflare.com/turnstile/v0/api.js", html)
        self.assertIn("async", html)
        self.assertIn("defer", html)
        self.assertIn('class="cf-turnstile"', html)
        self.assertIn('data-sitekey="site-key"', html)
        self.assertIn(f'data-action="{self.turnstile_action}"', html)
        self.assertIn("Turn on JavaScript to finish this form.", html)
        self.assertIn("This is not advertising.", html)


def mail_outbox():
    from django.core import mail

    return mail.outbox


@override_settings(EMAIL_BACKEND=LOC_MEM_MAIL)
class SignupAntispamTests(_PublicFormMixin, TestCase):
    url_name = "account_signup"
    success_url_name = "account_email_verification_sent"
    turnstile_action = "signup"
    ip_limit_setting = "ANTISPAM_SIGNUP_IP_LIMIT"
    email_limit_setting = "ANTISPAM_SIGNUP_EMAIL_LIMIT"

    def base_data(self, email: str) -> dict:
        return {
            "username": _username(email),
            "email": email,
            "password1": PASSWORD,
            "password2": PASSWORD,
        }

    def assert_no_effect(self, email: str):
        self.assertFalse(User.objects.filter(email__iexact=email).exists())
        self.assertFalse(SignupApplication.objects.filter(email__iexact=email).exists())

    def assert_effect(self, email: str):
        user = User.objects.get(email__iexact=email)
        self.assertTrue(SignupApplication.objects.filter(user=user).exists())
        self.assertEqual(len(mail_outbox()), 0)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_real_signup_matches_the_denial_redirect(self):
        denied = self.post("denied-signup@example.com", fax="bot")
        allowed = self.post("allowed-signup@example.com")
        self.assertEqual(denied.status_code, allowed.status_code)
        self.assertEqual(denied.url, allowed.url)
        self.assert_effect("allowed-signup@example.com")
        self.assert_no_effect("denied-signup@example.com")

    def test_bad_username_rerenders_after_the_checks_pass(self):
        response = self.post("bad-name@example.com", extra={"username": "1bad"})
        self.assertEqual(response.status_code, 200)
        self.assert_no_effect("bad-name@example.com")
        self.assertContains(response, "Username")

    def test_username_may_contain_a_digit(self):
        response = self.post("digit-name@example.com", extra={"username": "player1"})
        self.assertEqual(response.status_code, 302)
        self.assert_effect("digit-name@example.com")
        self.assertEqual(User.objects.get(email="digit-name@example.com").username, "player1")


@override_settings(EMAIL_BACKEND=LOC_MEM_MAIL)
class PasswordResetAntispamTests(_PublicFormMixin, TestCase):
    url_name = "account_reset_password"
    success_url_name = "account_reset_password_done"
    turnstile_action = "reset"
    ip_limit_setting = "ANTISPAM_IP_LIMIT"
    email_limit_setting = "ANTISPAM_EMAIL_LIMIT"

    def base_data(self, email: str) -> dict:
        return {"email": email}

    def prepare_recipient(self, email: str):
        if User.objects.filter(email__iexact=email).exists():
            return
        User.objects.create_user(
            username=_username(email),
            email=email,
            password=PASSWORD,
        )

    def assert_no_effect(self, email: str):
        self.assertEqual(len(mail_outbox()), 0)

    def assert_effect(self, email: str):
        self.assertGreaterEqual(len(mail_outbox()), 1)
        self.assertTrue(
            any(email.lower() in [item.lower() for item in message.to] for message in mail_outbox())
        )


@override_settings(EMAIL_BACKEND=LOC_MEM_MAIL)
class AddEmailAntispamTests(_PublicFormMixin, TestCase):
    url_name = "account_email"
    success_url_name = "account_email"
    turnstile_action = "add_email"
    ip_limit_setting = "ANTISPAM_IP_LIMIT"
    email_limit_setting = "ANTISPAM_EMAIL_LIMIT"

    def prepare_client(self):
        self.user = User.objects.create_user(
            username="mailbox",
            email="mailbox@example.com",
            password=PASSWORD,
        )
        self.client.force_login(self.user)

    def base_data(self, email: str) -> dict:
        return {"email": email, "action_add": "Add Email"}

    def assert_no_effect(self, email: str):
        self.assertFalse(
            EmailAddress.objects.filter(user=self.user, email__iexact=email).exists()
        )
        self.assertEqual(len(mail_outbox()), 0)

    def assert_effect(self, email: str):
        self.assertTrue(
            EmailAddress.objects.filter(user=self.user, email__iexact=email).exists()
        )
        self.assertTrue(
            any(email.lower() in [item.lower() for item in message.to] for message in mail_outbox())
        )

    def test_invalid_email_rerenders_and_stores_nothing(self):
        response = self.post("not-an-email")
        self.assertEqual(response.status_code, 200)
        self.assert_no_effect("not-an-email")

    def test_resend_of_an_existing_address_still_posts(self):
        self.client.get(reverse(self.url_name))
        response = self.client.post(
            reverse(self.url_name),
            {"email": "mailbox@example.com", "action_send": "Re-send Verification"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse(self.url_name))

    def test_anonymous_add_is_not_the_success_page(self):
        self.client.logout()
        response = self.client.post(reverse(self.url_name), {"email": "x@example.com", "action_add": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)


class AntispamUnitTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_honeypot_list_and_whitespace(self):
        self.assertFalse(honeypot_tripped({}))
        self.assertFalse(honeypot_tripped({"fax_number": "  \n"}))
        self.assertTrue(honeypot_tripped({"fax_number": [" ", "bot"]}))
        posted = QueryDict("fax_number=+&fax_number=bot")
        self.assertTrue(honeypot_tripped(posted))
        blank = QueryDict("fax_number=+&fax_number=%20")
        self.assertFalse(honeypot_tripped(blank))

    def test_time_trap_reasons(self):
        token = issue_time_trap()
        now = time.time()
        self.assertEqual(time_trap_failure(None), "missing")
        self.assertEqual(time_trap_failure(""), "missing")
        self.assertEqual(time_trap_failure(["1"]), "invalid")
        self.assertEqual(time_trap_failure("nope"), "invalid")
        self.assertEqual(time_trap_failure(token, now=now), "too_fast")
        self.assertIsNone(time_trap_failure(token, now=now + 10))
        self.assertEqual(time_trap_failure(token, now=now + 8000), "expired")
        self.assertEqual(time_trap_failure(token, now=now - 10), "invalid")
        from django.core.signing import TimestampSigner

        wrong = TimestampSigner(salt="core.antispam.time_trap").sign("0")
        self.assertEqual(time_trap_failure(wrong, now=now + 10), "invalid")

    @override_settings(ANTISPAM_MIN_SUBMIT_SECONDS=-5, ANTISPAM_MAX_AGE_SECONDS="nope")
    def test_bad_time_settings_use_the_defaults(self):
        token = issue_time_trap()
        now = time.time()
        self.assertEqual(time_trap_failure(token, now=now + 1), "too_fast")
        self.assertIsNone(time_trap_failure(token, now=now + 10))

    def test_attach_twice_keeps_the_token(self):
        form = ClosedBetaSignupForm()
        first = form.fields["form_opened"].initial
        attach_antispam_fields(form)
        self.assertEqual(form.fields["form_opened"].initial, first)

    def test_get_and_bad_scope_do_not_count(self):
        factory = RequestFactory()
        get = factory.get("/accounts/signup/")
        get.META["REMOTE_ADDR"] = "203.0.113.50"
        denied = screen_public_post(get, email="a@example.com", scope=SIGNUP_SCOPE)
        self.assertEqual(denied.reason, "invalid")
        bad = factory.post("/accounts/signup/", {"email": "a@example.com"})
        bad.META["REMOTE_ADDR"] = "203.0.113.50"
        skipped = screen_public_post(bad, email="a@example.com", scope="nope")
        self.assertEqual(skipped.reason, "invalid")
        with override_settings(ANTISPAM_SIGNUP_IP_LIMIT=1, ANTISPAM_SIGNUP_EMAIL_LIMIT=5):
            post = factory.post(
                "/accounts/signup/",
                {
                    "email": "a@example.com",
                    "fax_number": "",
                    "form_opened": aged_token(30),
                },
            )
            post.META["REMOTE_ADDR"] = "203.0.113.50"
            allowed = screen_public_post(post, email="a@example.com", scope=SIGNUP_SCOPE)
            self.assertTrue(allowed.allowed)

    def test_missing_ip_still_counts_the_email(self):
        factory = RequestFactory()
        with override_settings(ANTISPAM_SIGNUP_EMAIL_LIMIT=1, ANTISPAM_SIGNUP_IP_LIMIT=5):
            first = factory.post(
                "/accounts/signup/",
                {"email": "box@example.com", "fax_number": "", "form_opened": aged_token(30)},
            )
            first.META["REMOTE_ADDR"] = ""
            denied = screen_public_post(first, email="box@example.com", scope=SIGNUP_SCOPE)
            self.assertFalse(denied.allowed)
            second = factory.post(
                "/accounts/signup/",
                {"email": "box@example.com", "fax_number": "", "form_opened": aged_token(30)},
            )
            second.META["REMOTE_ADDR"] = "203.0.113.60"
            blocked = screen_public_post(
                second, email="box@example.com", scope=SIGNUP_SCOPE
            )
            self.assertEqual(blocked.reason, "rate_limited")
            other = factory.post(
                "/accounts/signup/",
                {"email": "other@example.com", "fax_number": "", "form_opened": aged_token(30)},
            )
            other.META["REMOTE_ADDR"] = "203.0.113.60"
            allowed = screen_public_post(other, email="other@example.com", scope=SIGNUP_SCOPE)
            self.assertTrue(allowed.allowed)

    def test_client_ip_rules(self):
        factory = RequestFactory()
        direct = factory.post("/")
        direct.META["REMOTE_ADDR"] = "203.0.113.5"
        direct.META["HTTP_X_FORWARDED_FOR"] = "198.51.100.9"
        direct.META["HTTP_X_REAL_IP"] = "198.51.100.1"
        self.assertEqual(client_ip(direct), "203.0.113.5")
        with override_settings(ANTISPAM_TRUSTED_PROXIES=["192.0.2.10"]):
            trusted = factory.post("/")
            trusted.META["REMOTE_ADDR"] = "192.0.2.10"
            trusted.META["HTTP_X_FORWARDED_FOR"] = "198.51.100.4, 203.0.113.8, 192.0.2.10"
            self.assertEqual(client_ip(trusted), "203.0.113.8")
            bad = factory.post("/")
            bad.META["REMOTE_ADDR"] = "192.0.2.10"
            bad.META["HTTP_X_FORWARDED_FOR"] = "203.0.113.8, nope"
            self.assertIsNone(client_ip(bad))
            missing = factory.post("/")
            missing.META["REMOTE_ADDR"] = "192.0.2.10"
            self.assertIsNone(client_ip(missing))

    @override_settings(
        ANTISPAM_RESEND_IP_LIMIT=50,
        ANTISPAM_RESEND_EMAIL_LIMIT=50,
        ANTISPAM_RESEND_COOLDOWN_SECONDS=300,
    )
    def test_resend_cooldown_is_per_address_and_scope(self):
        factory = RequestFactory()

        def post(email, scope, addr="203.0.113.70"):
            request = factory.post(
                "/",
                {"email": email, "fax_number": "", "form_opened": aged_token(30)},
            )
            request.META["REMOTE_ADDR"] = addr
            return screen_public_post(request, email=email, scope=scope)

        self.assertTrue(post("a@example.com", "resend").allowed)
        self.assertFalse(post("a@example.com", "resend").allowed)
        self.assertTrue(post("b@example.com", "resend").allowed)
        self.assertTrue(post("a@example.com", SIGNUP_SCOPE).allowed)

    @override_settings(
        ANTISPAM_RESEND_IP_LIMIT=50,
        ANTISPAM_RESEND_EMAIL_LIMIT=50,
        ANTISPAM_RESEND_COOLDOWN_SECONDS=0,
    )
    def test_resend_cooldown_zero_is_off(self):
        factory = RequestFactory()
        for _ in range(2):
            request = factory.post(
                "/",
                {"email": "a@example.com", "fax_number": "", "form_opened": aged_token(30)},
            )
            request.META["REMOTE_ADDR"] = "203.0.113.71"
            decision = screen_public_post(request, email="a@example.com", scope="resend")
            self.assertTrue(decision.allowed)

    @override_settings(ANTISPAM_RESEND_COOLDOWN_SECONDS="nope", ANTISPAM_SIGNUP_IP_LIMIT=0)
    def test_bad_limits_fail_closed(self):
        factory = RequestFactory()
        request = factory.post(
            "/",
            {"email": "a@example.com", "fax_number": "", "form_opened": aged_token(30)},
        )
        request.META["REMOTE_ADDR"] = "203.0.113.72"
        signup = screen_public_post(request, email="a@example.com", scope=SIGNUP_SCOPE)
        resend = screen_public_post(request, email="a@example.com", scope="resend")
        self.assertFalse(signup.allowed)
        self.assertFalse(resend.allowed)

    def test_cache_error_fails_closed(self):
        factory = RequestFactory()
        request = factory.post(
            "/",
            {"email": "a@example.com", "fax_number": "", "form_opened": aged_token(30)},
        )
        request.META["REMOTE_ADDR"] = "203.0.113.73"
        with patch("core.antispam.cache.add", side_effect=OSError("down")):
            decision = screen_public_post(request, email="a@example.com", scope=RESET_SCOPE)
        self.assertFalse(decision.allowed)

    def test_denial_log_omits_the_honeypot_value(self):
        factory = RequestFactory()
        request = factory.post(
            "/",
            {"email": "a@example.com", "fax_number": "secret-bot-value", "form_opened": aged_token(30)},
        )
        request.META["REMOTE_ADDR"] = "203.0.113.74"
        with self.assertLogs("core.antispam", level="WARNING") as captured:
            decision = screen_public_post(request, email="a@example.com", scope=ADD_EMAIL_SCOPE)
        self.assertEqual(decision.reason, "honeypot")
        joined = "\n".join(captured.output)
        self.assertIn("reason=honeypot", joined)
        self.assertNotIn("secret-bot-value", joined)

    def test_person_names(self):
        self.assertEqual(clean_person_name("  Mary   Anne ", label="name"), "Mary Anne")
        self.assertEqual(clean_person_name("Mary - Jane", label="name"), "Mary-Jane")
        self.assertEqual(clean_person_name("O\u2019Brien", label="name"), "O'Brien")
        self.assertEqual(clean_person_name("J. R. Tolkien", label="name"), "J. R. Tolkien")
        self.assertEqual(clean_person_name("St. John", label="name"), "St. John")
        self.assertEqual(clean_person_name("José", label="name"), "José")
        for value in (
            "https://spam.example",
            "www.spam.example",
            "www . spam . example",
            "visit www today",
            "<b>Ann</b>",
            "Ann & Bob",
            "Ann2",
            "Anna Bella Carla Della Ella",
            "a" * 51,
            "Ann\nBob",
            "Ann\u200b",
            "   ",
        ):
            with self.assertRaises(ValidationError):
                clean_person_name(value, label="name")
        with self.assertRaises(ValidationError) as link_error:
            clean_person_name("www . spam . example", label="name")
        self.assertIn("link", str(link_error.exception).lower())


def _body(payload):
    import json

    class Response:
        status = 200

        def read(self, _n):
            return json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return Response()


@override_settings(EMAIL_BACKEND=LOC_MEM_MAIL)
class TurnstileHttpTests(TestCase):
    def setUp(self):
        cache.clear()

    def _signup(self, token, payload=None, side_effect=None):
        data = {
            "username": "turnuser",
            "email": "turn@example.com",
            "password1": PASSWORD,
            "password2": PASSWORD,
            "fax_number": "",
            "form_opened": aged_token(30),
            "cf-turnstile-response": token,
        }
        opener = patch("core.turnstile._open")
        with opener as mocked:
            if side_effect is not None:
                mocked.side_effect = side_effect
            else:
                mocked.return_value = _body(payload)
            response = Client().post(reverse("account_signup"), data)
            return response, mocked

    @override_settings(TURNSTILE_SITE_KEY="site-key", TURNSTILE_SECRET_KEY="secret-key")
    def test_rejects_bad_expired_wrong_host_wrong_action_and_replay(self):
        from datetime import datetime, timedelta, timezone

        fresh = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        old = "2022-01-01T00:00:00Z"
        cases = [
            {"success": False, "error-codes": ["invalid-input-response"]},
            {"success": True, "action": "signup", "hostname": "localhost", "challenge_ts": old},
            {"success": True, "action": "signup", "hostname": "evil.example", "challenge_ts": fresh},
            {"success": True, "action": "resend", "hostname": "localhost", "challenge_ts": fresh},
            {"success": "true", "action": "signup", "hostname": "localhost", "challenge_ts": fresh},
        ]
        for payload in cases:
            cache.clear()
            User.objects.all().delete()
            response, _mocked = self._signup("token-value", payload)
            self.assertEqual(response.status_code, 302, payload)
            self.assertFalse(User.objects.filter(email="turn@example.com").exists())
            self.assertEqual(len(mail_outbox()), 0)

        cache.clear()
        User.objects.all().delete()
        ok = {
            "success": True,
            "action": "signup",
            "hostname": "localhost",
            "challenge_ts": fresh,
            "error-codes": [],
        }
        first, mocked = self._signup("replay-token", ok)
        self.assertEqual(first.status_code, 302)
        self.assertTrue(User.objects.filter(username="turnuser").exists())
        calls = mocked.call_count
        User.objects.all().delete()
        data = {
            "username": "turnuser2",
            "email": "turn2@example.com",
            "password1": PASSWORD,
            "password2": PASSWORD,
            "fax_number": "",
            "form_opened": aged_token(30),
            "cf-turnstile-response": "replay-token",
        }
        with patch("core.turnstile._open", return_value=_body(ok)) as again:
            replay = Client().post(reverse("account_signup"), data)
        self.assertEqual(replay.status_code, 302)
        self.assertFalse(User.objects.filter(email="turn2@example.com").exists())
        self.assertEqual(again.call_count, 0)
        self.assertEqual(calls, 1)

    @override_settings(TURNSTILE_SITE_KEY="site-key", TURNSTILE_SECRET_KEY="secret-key")
    def test_transport_failure_releases_the_claim(self):
        response, mocked = self._signup("once-token", side_effect=URLError("down"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.filter(email="turn@example.com").exists())
        self.assertEqual(mocked.call_count, 1)
        from datetime import datetime, timedelta, timezone

        fresh = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        ok = {
            "success": True,
            "action": "signup",
            "hostname": "localhost",
            "challenge_ts": fresh,
            "error-codes": [],
        }
        User.objects.all().delete()
        again, second = self._signup("once-token", ok)
        self.assertTrue(User.objects.filter(email="turn@example.com").exists())
        self.assertEqual(second.call_count, 1)

    @override_settings(TBYE_DEPLOY_ENV="production")
    def test_deployed_hostnames_exclude_localhost(self):
        from .turnstile import _allowed_hostnames, warn_if_unconfigured

        names = _allowed_hostnames()
        self.assertIn("opentd.org", names)
        self.assertIn("www.opentd.org", names)
        self.assertNotIn("localhost", names)
        with self.assertLogs("core.turnstile", level="ERROR") as captured:
            warn_if_unconfigured()
        self.assertIn("TURNSTILE_SITE_KEY", "\n".join(captured.output))
