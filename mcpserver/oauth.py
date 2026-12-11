"""Sign-in for apps that cannot be handed a token.

A terminal agent takes a bearer token in a header. A connector in a chat
app cannot: it discovers how to sign in from the 401 it gets, sends the
person to this site to say yes, and comes back with a code. This is that —
OAuth 2.1 with PKCE, for public clients only, with the site as its own
authorization server.

What it issues is an `ApiToken`, so nothing downstream knows the
difference. Three things are stricter than for a key made by hand: it
expires within the hour, it is refused at `/api/`, and each sign-in from
the same app replaces that app's previous one.
"""

import base64
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import ApiToken
from accounts.tokens import offerable_scopes

from .models import OAuthClient, OAuthCode, OAuthConnection

AUDIENCE = "mcp"
CODE_LIFETIME = timedelta(minutes=1)
ACCESS_LIFETIME = timedelta(hours=1)
# Slides forward on every use, so a connector in regular use never asks
# again and one left alone for two months does.
REFRESH_LIFETIME = timedelta(days=60)
# One person's apps. Past this the oldest is signed out.
MAX_CONNECTIONS = 10
MAX_REDIRECT_URIS = 10


class OAuthError(Exception):
    """An error in the words RFC 6749 gives it."""

    def __init__(self, error, description, status=400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


def base_url():
    return settings.SITE_BASE_URL.rstrip("/")


def resource():
    """The name tokens are issued for. No trailing slash, as the spec asks."""
    return f"{base_url()}/mcp"


def is_our_resource(value):
    return value.rstrip("/") == resource()


def redirect_uri_ok(uri):
    """https anywhere, or plain http to this machine only.

    A desktop app listens on a loopback port for its answer; nothing else
    has a reason to receive a code in the clear.
    """
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    parts = urlsplit(uri)
    if parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}


def register(metadata):
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "The body must be a JSON object.")
    uris = metadata.get("redirect_uris")
    if (
        not isinstance(uris, list)
        or not uris
        or len(uris) > MAX_REDIRECT_URIS
        or not all(redirect_uri_ok(uri) for uri in uris)
    ):
        raise OAuthError(
            "invalid_redirect_uri",
            "Give 'redirect_uris': https addresses, or http on localhost.",
        )
    method = metadata.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise OAuthError(
            "invalid_client_metadata",
            "Only public clients are supported: token_endpoint_auth_method 'none'.",
        )
    name = metadata.get("client_name")
    name = name.strip()[:80] if isinstance(name, str) else ""
    return OAuthClient.objects.create(
        client_id=secrets.token_urlsafe(24),
        name=name or "An unnamed app",
        redirect_uris=uris,
    )


def requested_scopes(raw, user):
    """What the consent page may offer: asked for, and this person's to give.

    An app that names no scope is asking for the least. `submit` is always
    part of a grant — every tool that reads needs it.
    """
    asked = set((raw or "").split()) & set(ApiToken.SCOPES)
    asked.add(ApiToken.SUBMIT)
    return [s for s in offerable_scopes(user) if s in asked]


def issue_code(client, user, *, redirect_uri, code_challenge, scopes):
    code = secrets.token_urlsafe(32)
    OAuthCode.objects.create(
        code_hash=ApiToken.hash_key(code),
        client=client,
        user=user,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        scopes=sorted(scopes),
        expires_at=timezone.now() + CODE_LIFETIME,
    )
    return code


def _challenge_of(verifier):
    digest = hashlib.sha256(verifier.encode("ascii", "ignore")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class _Replayed(Exception):
    def __init__(self, grant):
        self.grant = grant


def exchange_code(**kwargs):
    try:
        return _exchange_code(**kwargs)
    except _Replayed as replay:
        # A code seen twice means it leaked. Whoever used it first is signed
        # out too, since there is no telling which of the two was the app.
        # Out here, after the exchange has rolled back, or this would be
        # rolled back with it.
        ApiToken.objects.filter(
            connection__client=replay.grant.client,
            user=replay.grant.user,
            revoked_at__isnull=True,
        ).update(revoked_at=timezone.now())
        raise OAuthError("invalid_grant", "That code is not valid.") from None


@transaction.atomic
def _exchange_code(*, code, client_id, redirect_uri, code_verifier):
    grant = (
        OAuthCode.objects.select_for_update()
        .select_related("client", "user")
        .filter(code_hash=ApiToken.hash_key(code or ""))
        .first()
    )
    bad = OAuthError("invalid_grant", "That code is not valid.")
    if grant is None or grant.client.client_id != client_id:
        raise bad
    if grant.used_at is not None:
        raise _Replayed(grant)
    if grant.expires_at <= timezone.now() or grant.redirect_uri != redirect_uri:
        raise bad
    if not code_verifier or not secrets.compare_digest(
        _challenge_of(code_verifier), grant.code_challenge
    ):
        raise bad
    if not grant.user.is_active:
        raise bad

    grant.used_at = timezone.now()
    grant.save(update_fields=["used_at"])
    grant.client.last_used_at = timezone.now()
    grant.client.save(update_fields=["last_used_at"])

    # Signing in again from the same app replaces its earlier sign-in.
    live = ApiToken.objects.filter(
        user=grant.user, revoked_at__isnull=True, audience=AUDIENCE
    )
    live.filter(connection__client=grant.client).update(revoked_at=timezone.now())
    for old in live.order_by("-created_at")[MAX_CONNECTIONS - 1 :]:
        old.revoked_at = timezone.now()
        old.save(update_fields=["revoked_at"])

    token = ApiToken(
        user=grant.user, name=grant.client.name, scopes=grant.scopes, audience=AUDIENCE
    )
    access = token.new_key(ACCESS_LIFETIME)
    token.save()
    refresh = secrets.token_urlsafe(32)
    OAuthConnection.objects.create(
        token=token,
        client=grant.client,
        refresh_hash=ApiToken.hash_key(refresh),
        refresh_expires_at=timezone.now() + REFRESH_LIFETIME,
    )
    return _token_response(token, access, refresh)


@transaction.atomic
def refresh(*, refresh_token, client_id):
    connection = (
        OAuthConnection.objects.select_for_update()
        .select_related("token", "token__user", "client")
        .filter(refresh_hash=ApiToken.hash_key(refresh_token or ""))
        .first()
    )
    if (
        connection is None
        or connection.client.client_id != client_id
        or connection.refresh_expires_at <= timezone.now()
        or connection.token.revoked_at is not None
        or not connection.token.user.is_active
    ):
        raise OAuthError("invalid_grant", "That refresh token is not valid.")

    token = connection.token
    access = token.new_key(ACCESS_LIFETIME)
    token.save(update_fields=["key_hash", "hint", "expires_at"])
    # Rotated every time, as a public client's must be: the old one is dead
    # the moment the new one exists.
    new_refresh = secrets.token_urlsafe(32)
    connection.refresh_hash = ApiToken.hash_key(new_refresh)
    connection.refresh_expires_at = timezone.now() + REFRESH_LIFETIME
    connection.save(update_fields=["refresh_hash", "refresh_expires_at"])
    return _token_response(token, access, new_refresh)


def _token_response(token, access, refresh_token):
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_LIFETIME.total_seconds()),
        "refresh_token": refresh_token,
        # What it can do now, which role may have narrowed since consent.
        "scope": " ".join(sorted(token.granted_scopes)),
    }


def prune(now=None):
    """Drop spent codes and apps that registered and never signed anyone in."""
    now = now or timezone.now()
    OAuthCode.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
    OAuthClient.objects.filter(
        last_used_at__isnull=True, created_at__lt=now - timedelta(days=7)
    ).delete()
