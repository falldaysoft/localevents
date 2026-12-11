from django.conf import settings
from django.db import models


class OAuthClient(models.Model):
    """An app that registered itself in order to ask a person to sign in.

    Anyone can register one — that is what dynamic registration is — so a
    row here is a claim, not a credential. It carries no secret and grants
    nothing; all it does is fix the addresses a sign-in may return to, so a
    link cannot send someone's authorization code somewhere else. The name
    is shown on the consent page as something the app said about itself.
    """

    client_id = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=80)
    redirect_uris = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.name


class OAuthCode(models.Model):
    """A minute-long, single-use code between consent and the first token."""

    code_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    redirect_uri = models.CharField(max_length=2000)
    code_challenge = models.CharField(max_length=128)
    scopes = models.JSONField(default=list)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)


class OAuthConnection(models.Model):
    """One app signed in as one person: the refresh half of an ApiToken.

    The access token *is* the ApiToken row, so revoking on the profile page,
    scope checks, audit attribution and the moderator re-check all go
    through the one path they already had. This holds what lets the app ask
    for the next key when the hour is up.
    """

    token = models.OneToOneField(
        "accounts.ApiToken", on_delete=models.CASCADE, related_name="connection"
    )
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE)
    refresh_hash = models.CharField(max_length=64, unique=True)
    refresh_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
