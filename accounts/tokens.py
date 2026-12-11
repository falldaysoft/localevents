"""Who may hold an API token, and with which scopes.

One place, because the profile page asks in order to draw the card and the
view asks again before minting — and a card offered to someone the view then
refuses is a bug report.
"""

from django.conf import settings

from .models import ApiToken


def may_hold_token(user):
    """Moderators always; everyone else once the site opens tokens to them.

    A token for an ordinary account does nothing until the agent tools that
    accept one are switched on, so until then offering it would be handing
    out a key to no door (`AGENT_TOKENS_FOR_ALL`). The address must be
    verified either way: a token outlives the browser session it was made in,
    and decision mail about what it sends has to reach somebody.
    """
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_moderator:
        return True
    if not settings.AGENT_TOKENS_FOR_ALL:
        return False
    from digest.services import verified_email

    return bool(verified_email(user))


def offerable_scopes(user):
    """The scopes this person may tick, in the order the form lists them."""
    scopes = [ApiToken.SUBMIT]
    if user.is_moderator:
        scopes.append(ApiToken.MODERATE)
    return scopes


def at_limit(user):
    # Keys made by hand. An app that signed in is not one of the five.
    made = user.api_tokens.active().filter(audience="")
    return made.count() >= ApiToken.MAX_LIVE_PER_USER
