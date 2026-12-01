"""Daily outbound mail cap."""

from django.contrib.auth.models import User
from django.core.mail.backends.base import BaseEmailBackend
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from allauth.account.adapter import get_adapter
from allauth.core.context import request_context

from .email_limit import daily_limit, release_daily_send, reserve_daily_send, sent_today
from .models import EmailDailyCounter
from .test_antispam import PASSWORD, aged_token


class BoomBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        raise RuntimeError("mail down")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class EmailDailyLimitTests(TestCase):
    def setUp(self):
        EmailDailyCounter.objects.all().delete()

    def test_cap_counts_only_successful_sends(self):
        with override_settings(EMAIL_DAILY_SEND_LIMIT=1):
            self.assertTrue(reserve_daily_send())
            self.assertFalse(reserve_daily_send())
            self.assertEqual(sent_today(), 1)
            release_daily_send()
            self.assertEqual(sent_today(), 0)
            self.assertTrue(reserve_daily_send())

    def test_bad_cap_fails_closed(self):
        with override_settings(EMAIL_DAILY_SEND_LIMIT="nope"):
            self.assertIsNone(daily_limit())
            self.assertFalse(reserve_daily_send())
            self.assertEqual(sent_today(), 0)
        with override_settings(EMAIL_DAILY_SEND_LIMIT=-1):
            self.assertFalse(reserve_daily_send())

    @override_settings(EMAIL_DAILY_SEND_LIMIT=1)
    def test_password_reset_stops_after_the_daily_cap(self):
        from django.core import mail

        for email, username in (
            ("cap-a@example.com", "capa"),
            ("cap-b@example.com", "capb"),
        ):
            User.objects.create_user(username=username, email=email, password=PASSWORD)
        client = Client()

        def reset(email):
            return client.post(
                reverse("account_reset_password"),
                {
                    "email": email,
                    "fax_number": "",
                    "form_opened": aged_token(30),
                },
            )

        first = reset("cap-a@example.com")
        second = reset("cap-b@example.com")
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(sent_today(), 1)

    @override_settings(
        EMAIL_BACKEND="core.test_email_limit.BoomBackend",
        EMAIL_DAILY_SEND_LIMIT=1,
    )
    def test_failed_send_returns_the_reservation(self):
        request = RequestFactory().post("/")
        with request_context(request):
            with self.assertRaises(RuntimeError):
                get_adapter().send_mail(
                    "account/email/password_reset_key",
                    "person@example.com",
                    {"user": User(username="person", email="person@example.com")},
                )
        self.assertEqual(sent_today(), 0)
        self.assertTrue(reserve_daily_send())
