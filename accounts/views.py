from allauth.account.utils import perform_login
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.models import SiteConfig

from .claim import site_is_claimed
from .forms import ClaimForm, ProfileForm
from .models import ApiToken
from .tokens import at_limit, may_hold_token, offerable_scopes


def _digest_status(user):
    from digest.models import Subscriber
    from digest.services import verified_email

    email = verified_email(user)
    subscriber = Subscriber.objects.filter(email=email).first() if email else None
    return {
        "digest_email": email,
        "digest_active": bool(subscriber and subscriber.is_active),
    }


@login_required
def profile(request):
    """Everything about your own account, in one place.

    Reached by clicking your name in the nav. It owns almost nothing itself —
    passwords, email addresses and passkeys all live in allauth's own pages,
    which handle re-authentication properly. What it adds is a way in: those
    pages had no link anywhere in the site, so passkeys were a feature you had
    to already know the URL for.
    """
    form = ProfileForm(request.POST or None, instance=request.user)

    if request.method == "POST":
        if form.is_valid():
            form.save()
            messages.success(request, "Your display name has been updated.")
            return redirect("profile")
        status = 400
    else:
        status = 200

    return render(
        request,
        "accounts/profile.html",
        {
            "form": form,
            "color_modes": request.user.ColorMode.choices,
            "passkey_count": Authenticator.objects.filter(
                user=request.user, type=Authenticator.Type.WEBAUTHN
            ).count(),
            "google_account": SocialAccount.objects.filter(
                user=request.user, provider="google"
            ).first(),
            "may_hold_token": may_hold_token(request.user),
            "api_tokens": (
                request.user.api_tokens.active()
                if may_hold_token(request.user)
                else []
            ),
            "can_grant_moderate": ApiToken.MODERATE
            in offerable_scopes(request.user),
            "token_limit": ApiToken.MAX_LIVE_PER_USER,
            "api_url": f"{settings.SITE_BASE_URL.rstrip('/')}{reverse('api_index')}",
            # Popped, not read: the key exists nowhere else, and it should be
            # on screen exactly once.
            "new_api_key": request.session.pop("new_api_key", None),
            **_digest_status(request.user),
        },
        status=status,
    )


@login_required
@require_POST
def set_color_mode(request):
    """Follow the device, or always light, or always dark."""
    mode = request.POST.get("color_mode")
    if mode not in request.user.ColorMode.values:
        return HttpResponseBadRequest("Unknown appearance.")
    request.user.color_mode = mode
    request.user.save(update_fields=["color_mode"])
    # No message: the page coming back in the new colours is the answer.
    return redirect(f"{reverse('profile')}#appearance")


@login_required
@require_POST
def create_api_token(request):
    """Issue a key for an agent to submit events with.

    The key goes through the session and a redirect rather than straight into
    this response, so reloading the page that shows it does not post again
    and mint a second one.

    Who may hold one is `tokens.may_hold_token`. What it may do is the scope
    ticked here: `submit` always, `moderate` only if asked for and only for a
    moderator. A scope this person cannot have is refused outright rather
    than dropped, because a form that was tampered with should not half-work.
    Role is checked again on every use (`ApiToken.granted_scopes`), so the
    moderate scope stops the moment its owner stops being a moderator.
    """
    if not may_hold_token(request.user):
        raise PermissionDenied("This account cannot make API tokens.")
    scopes = {ApiToken.SUBMIT, *request.POST.getlist("scopes")}
    if not scopes <= set(offerable_scopes(request.user)):
        raise PermissionDenied("That token would do more than this account may.")
    if at_limit(request.user):
        messages.error(
            request,
            f"You have {ApiToken.MAX_LIVE_PER_USER} tokens already. "
            "Revoke one you no longer use first.",
        )
        return redirect(f"{reverse('profile')}#api")
    _, key = ApiToken.issue(request.user, request.POST.get("name", ""), scopes)
    request.session["new_api_key"] = key
    return redirect(f"{reverse('profile')}#api")


@login_required
@require_POST
def revoke_api_token(request, pk):
    token = get_object_or_404(request.user.api_tokens.active(), pk=pk)
    token.revoked_at = timezone.now()
    token.save(update_fields=["revoked_at"])
    messages.success(request, f"“{token.name}” has been revoked.")
    return redirect(f"{reverse('profile')}#api")


def claim(request):
    """Hand this site to its first administrator.

    Gone — a genuine 404, not a redirect — as soon as a superuser exists. A
    redirect would tell a passer-by that the page had once been here, which is
    an invitation to go looking for freshly deployed instances.
    """
    if site_is_claimed():
        raise Http404("This site has already been claimed.")

    if request.method != "POST":
        return render(request, "accounts/claim.html", {"form": ClaimForm()})

    form = ClaimForm(request.POST)
    if not form.is_valid():
        return render(request, "accounts/claim.html", {"form": form}, status=400)

    with transaction.atomic():
        # Two people posting at once would both have passed the check above.
        # Holding the SiteConfig row makes the second wait here and then lose,
        # rather than quietly producing a second superuser. It is a narrow
        # window, but it is the window in which the site is worth taking.
        SiteConfig.load()
        SiteConfig.objects.select_for_update().filter(pk=1).first()
        if get_user_model().objects.filter(is_superuser=True).exists():
            raise Http404("This site has already been claimed.")
        user = form.save()

    messages.success(
        request,
        f"{settings.SITE_NAME} is yours. Moderation and the admin are on the "
        "menu above.",
    )
    # The address was marked verified as the account was created, so this
    # clears the mandatory-verification stage without email having to be
    # deliverable yet — which it usually is not, this early.
    return perform_login(request, user, redirect_url=reverse("index"))
