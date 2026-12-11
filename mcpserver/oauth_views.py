"""The four pages of signing an app in: two that describe, one that asks a
person, one that hands over the token.

Only `authorize` is a page a person sees, and it is the only one a session
cookie means anything to. It is an ordinary CSRF-protected form behind the
ordinary sign-in, passkey included, so an app never sees a password.
"""

import json
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from accounts.models import ApiToken
from accounts.tokens import may_hold_token
from events.interest import client_ip

from . import oauth
from .models import OAuthClient

# Registration is open to the internet and writes a row. This is what stops
# one address filling the table; real apps register once.
REGISTRATIONS_PER_HOUR = 20


def _json(body, status=200):
    response = JsonResponse(body, status=status)
    response["Cache-Control"] = "no-store"
    # Read by apps running in a browser on some other origin. Nothing here
    # depends on a cookie, so there is nothing for another origin to borrow.
    response["Access-Control-Allow-Origin"] = "*"
    return response


def _oauth_error(exc):
    return _json(
        {"error": exc.error, "error_description": exc.description}, exc.status
    )


@require_GET
def protected_resource(request):
    """RFC 9728: which server signs people in for `/mcp/`. It is this one."""
    return _json(
        {
            "resource": oauth.resource(),
            "authorization_servers": [oauth.base_url()],
            "scopes_supported": list(ApiToken.SCOPES),
            "bearer_methods_supported": ["header"],
        }
    )


@require_GET
def authorization_server(request):
    """RFC 8414: where the endpoints are and what they take."""
    base = oauth.base_url()
    return _json(
        {
            "issuer": base,
            "authorization_endpoint": base + reverse("oauth_authorize"),
            "token_endpoint": base + reverse("oauth_token"),
            "registration_endpoint": base + reverse("oauth_register"),
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(ApiToken.SCOPES),
            "authorization_response_iss_parameter_supported": True,
        }
    )


@csrf_exempt
def register(request):
    if request.method != "POST":
        return HttpResponse(status=405, headers={"Allow": "POST"})

    key = f"oauth-register:{client_ip(request)}:{int(timezone.now().timestamp() // 3600)}"
    cache.add(key, 0, timeout=7200)
    try:
        if cache.incr(key) > REGISTRATIONS_PER_HOUR:
            return _oauth_error(
                oauth.OAuthError("too_many_requests", "Try again later.", 429)
            )
    except ValueError:
        pass

    try:
        metadata = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        metadata = None
    try:
        client = oauth.register(metadata)
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    return _json(
        {
            "client_id": client.client_id,
            "client_name": client.name,
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        status=201,
    )


def _refuse(request, message):
    """An error shown here, because there is nowhere safe to send it.

    Until the app and its return address are known to match, redirecting
    with an error would be redirecting wherever a link said to.
    """
    return render(request, "mcpserver/authorize.html", {"problem": message}, status=400)


def _back(request, redirect_uri, **params):
    """Return to the app. A page, not a 302: see the template."""
    params = {k: v for k, v in params.items() if v}
    separator = "&" if "?" in redirect_uri else "?"
    return render(
        request,
        "mcpserver/returning.html",
        {"url": f"{redirect_uri}{separator}{urlencode(params)}"},
    )


@login_required
def authorize(request):
    params = request.POST if request.method == "POST" else request.GET

    client = OAuthClient.objects.filter(client_id=params.get("client_id", "")).first()
    if client is None:
        return _refuse(request, "This sign-in link names an app this site does not know.")
    redirect_uri = params.get("redirect_uri", "")
    if redirect_uri not in client.redirect_uris:
        return _refuse(
            request, "This sign-in link would return somewhere the app did not register."
        )

    state = params.get("state", "")

    def fail(error, description):
        return _back(
            request, redirect_uri, error=error, error_description=description,
            state=state, iss=oauth.base_url(),
        )

    if params.get("response_type") != "code":
        return fail("unsupported_response_type", "Only 'code' is supported.")
    challenge = params.get("code_challenge", "")
    if not challenge or params.get("code_challenge_method") != "S256":
        return fail("invalid_request", "PKCE with S256 is required.")
    if len(challenge) > 128:
        return fail("invalid_request", "code_challenge is too long.")
    target = params.get("resource", "")
    if target and not oauth.is_our_resource(target):
        return fail("invalid_target", "This server only issues tokens for itself.")

    if not may_hold_token(request.user):
        return _refuse(
            request,
            "Your account cannot connect apps on this site yet.",
        )

    offered = oauth.requested_scopes(params.get("scope"), request.user)

    if request.method != "POST":
        return render(
            request,
            "mcpserver/authorize.html",
            {
                "client": client,
                "returns_to": redirect_uri.split("?")[0],
                "can_moderate": ApiToken.MODERATE in offered,
                "fields": {
                    name: params.get(name, "")
                    for name in (
                        "client_id", "redirect_uri", "response_type", "state",
                        "code_challenge", "code_challenge_method", "resource", "scope",
                    )
                },
            },
        )

    if params.get("decision") != "allow":
        return fail("access_denied", "The request was declined.")

    # Submit comes with any yes. Moderate is a box the person ticks, never
    # something the app's request switches on by itself.
    scopes = {ApiToken.SUBMIT}
    if ApiToken.MODERATE in offered and params.get("grant_moderate") == "on":
        scopes.add(ApiToken.MODERATE)
    code = oauth.issue_code(
        client, request.user, redirect_uri=redirect_uri,
        code_challenge=challenge, scopes=scopes,
    )
    return _back(request, redirect_uri, code=code, state=state, iss=oauth.base_url())


@csrf_exempt
def token(request):
    if request.method == "OPTIONS":
        response = _json({})
        response["Access-Control-Allow-Headers"] = "Content-Type"
        return response
    if request.method != "POST":
        return HttpResponse(status=405, headers={"Allow": "POST"})

    form = request.POST
    target = form.get("resource", "")
    try:
        if target and not oauth.is_our_resource(target):
            raise oauth.OAuthError(
                "invalid_target", "This server only issues tokens for itself."
            )
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            body = oauth.exchange_code(
                code=form.get("code"),
                client_id=form.get("client_id"),
                redirect_uri=form.get("redirect_uri"),
                code_verifier=form.get("code_verifier"),
            )
        elif grant_type == "refresh_token":
            body = oauth.refresh(
                refresh_token=form.get("refresh_token"),
                client_id=form.get("client_id"),
            )
        else:
            raise oauth.OAuthError(
                "unsupported_grant_type",
                "Use authorization_code or refresh_token.",
            )
    except oauth.OAuthError as exc:
        return _oauth_error(exc)
    return _json(body)
