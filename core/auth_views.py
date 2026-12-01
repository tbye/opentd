"""allauth views that screen public posts before they create a row or send mail."""

from __future__ import annotations

from allauth.account.adapter import get_adapter
from allauth.account.internal.flows import manage_email
from allauth.account.views import EmailView, PasswordResetView, SignupView
from allauth.core import ratelimit
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.utils.decorators import method_decorator
from django.views.generic import FormView

from .antispam import ADD_EMAIL_SCOPE, RESET_SCOPE, SIGNUP_SCOPE, screen_public_post


def _confirmation_sent(request, email, *, signup):
    get_adapter(request).add_message(
        request,
        messages.INFO,
        "account/messages/email_confirmation_sent.txt",
        {"email": email or "", "login": not signup, "signup": signup},
    )


class RequestAwareSignupView(SignupView):
    """Signup. A denied post looks like success and creates nothing."""

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def post(self, request, *args, **kwargs):
        decision = screen_public_post(
            request,
            email=request.POST.get("email"),
            scope=SIGNUP_SCOPE,
        )
        if not decision.allowed:
            _confirmation_sent(request, request.POST.get("email"), signup=True)
            return redirect("account_email_verification_sent")
        return super().post(request, *args, **kwargs)


class RequestAwarePasswordResetView(PasswordResetView):
    """Password reset. A denied post looks like success and sends nothing."""

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def post(self, request, *args, **kwargs):
        decision = screen_public_post(
            request,
            email=request.POST.get("email"),
            scope=RESET_SCOPE,
        )
        if not decision.allowed:
            return redirect(self.get_success_url())
        return super().post(request, *args, **kwargs)


@method_decorator(login_required, name="dispatch")
class RequestAwareEmailView(EmailView):
    """Add-email mails an address the visitor typed. Other actions stay as they are.

    This dispatch replaces EmailView's rate-limit decorator so the add form
    is not also answered with HTTP 429. Remove, primary, and resend keep
    allauth's per-user limit.
    """

    def dispatch(self, request, *args, **kwargs):
        self._did_send_verification_email = False
        manage_email.sync_user_email_address(request.user)
        return FormView.dispatch(self, request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if "action_add" in request.POST:
            decision = screen_public_post(
                request,
                email=request.POST.get("email"),
                scope=ADD_EMAIL_SCOPE,
            )
            if not decision.allowed:
                _confirmation_sent(request, request.POST.get("email"), signup=False)
                return redirect("account_email")
        else:
            limited = ratelimit.consume_or_429(request, action="manage_email")
            if limited:
                return limited
        return super().post(request, *args, **kwargs)
