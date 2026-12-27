from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.mfa.models import Authenticator
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.internal.flows.email_authentication import wipe_password
from allauth.socialaccount.models import SocialApp
from allauth.socialaccount.providers.base import AuthProcess
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.crypto import get_random_string

# The two login stages that exist only to make a passkey a *second* factor.
# Named as strings because that is how allauth lists them.
SECOND_FACTOR_STAGES = {
    "allauth.mfa.stages.AuthenticateStage",
    "allauth.mfa.stages.TrustStage",
}


class AccountAdapter(DefaultAccountAdapter):
    """A passkey is a way in, never a gate in front of the password.

    allauth's mfa app is installed here for one reason: it implements WebAuthn.
    But its login stage does not distinguish "this account has a passkey" from
    "this account has opted into two-factor authentication" — the moment any
    WebAuthn authenticator exists, every password sign-in is interrupted and
    made to produce the key as well. Nobody asked for that by registering Touch
    ID, and the account it protects can post a church bazaar to a listings
    page. Worse, it is a way to be locked out by a feature that was sold as
    being *less* work: a passkey lives in one laptop's secure enclave, and with
    recovery codes deliberately out (see MFA_SUPPORTED_TYPES in settings) a
    borrowed phone has no second step to offer.

    So the stage comes out. Passkey login itself is untouched — it is not a
    stage, it is an alternative to the password on the sign-in page — and the
    email-verification stage above it stays exactly as it was.
    """

    def get_login_stages(self) -> list[str]:
        return [s for s in super().get_login_stages() if s not in SECOND_FACTOR_STAGES]


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """Sign in with Google lands in the account the address already has.

    Email is the credential here, so a second account for the same person
    would hide their listings from them. A returning person is known by
    Google's permanent id, never by address; the address only matters once,
    on the first Google sign-in.
    """

    def can_authenticate_by_email(self, login, email):
        """Only an address Google itself runs opens an existing account.

        For Gmail and Workspace (`hd`) the person at Google *is* the mailbox's
        owner, so this grants nothing a password reset would not. For any
        other address Google checked it once, when the Google account was
        made, and it may have changed hands since.
        """
        domain = email.rpartition("@")[2].lower()
        google_runs_it = domain in {"gmail.com", "googlemail.com"} or bool(
            login.account.extra_data.get("hd")
        )
        return google_runs_it and super().can_authenticate_by_email(login, email)

    def pre_social_login(self, request, sociallogin):
        if sociallogin.state.get("process") == AuthProcess.CONNECT:
            return
        address = next((e for e in sociallogin.email_addresses if e.email), None)
        if sociallogin.is_existing:
            if not sociallogin.account.pk and address is not None:
                self._settle_address(request, sociallogin.user, address.email)
            return
        if address is None or not address.verified:
            self._back_to_sign_in(
                request, "Google hasn't confirmed that email address yet."
            )
        if (
            get_user_model().objects.filter(email__iexact=address.email).exists()
            or EmailAddress.objects.filter(email__iexact=address.email).exists()
        ):
            self._back_to_sign_in(
                request,
                f"You already have an account for {address.email}. Sign in with "
                "your password, then connect Google from your account page.",
            )

    def _settle_address(self, request, user, email):
        """Google has just proved an address the account may never have.

        If it was unconfirmed, whoever made the account could be anybody, so
        their password and passkeys go before the owner is let in. This has to
        come before the address is marked verified, which is what allauth's own
        wipe checks.
        """
        address = EmailAddress.objects.filter(user=user, email__iexact=email).first()
        if address is not None and address.verified:
            return
        wipe_password(request, user, email)
        Authenticator.objects.filter(user=user).delete()
        if address is None:
            address = EmailAddress(user=user, email=email.lower())
            address.primary = not EmailAddress.objects.filter(
                user=user, primary=True
            ).exists()
        address.verified = True
        address.save()

    def get_app(self, request, provider, client_id=None):
        try:
            return super().get_app(request, provider, client_id=client_id)
        except SocialApp.DoesNotExist:
            raise Http404("Not set up on this site.") from None

    def _back_to_sign_in(self, request, message):
        messages.info(request, message)
        raise ImmediateHttpResponse(redirect("account_login"))

    def populate_user(self, request, sociallogin, data):
        """Give them a plain placeholder as the public display name.

        Google is asked for an address and nothing else, so there is no name
        to use, and allauth's own fallback is the part of the address before
        the @, which would print half of someone's email beside every event
        they post. The account page is where they pick their own.
        """
        user = super().populate_user(request, sociallogin, data)
        name = "Member"
        while get_user_model().objects.filter(username__iexact=name).exists():
            name = f"Member{get_random_string(5, '0123456789')}"
        user.username = name
        return user

    def get_connect_redirect_url(self, request, socialaccount):
        return reverse("profile")
