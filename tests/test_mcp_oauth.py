"""Signing an app in to `/mcp/` without handing it a token.

What matters: a code only ever returns to an address the app registered; it
is worth nothing without the PKCE secret, and nothing twice; the moderate
scope is a box a moderator ticks, never something a link switches on; and
what comes out is an ordinary token that the profile page can revoke.
"""

import base64
import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from accounts.models import ApiToken
from mcpserver import oauth
from mcpserver.models import OAuthClient, OAuthCode

CALLBACK = "https://app.example/callback"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .rstrip(b"=")
    .decode()
)


@pytest.fixture(autouse=True)
def fresh_limits():
    cache.clear()


@pytest.fixture
def app(client, db):
    response = client.post(
        reverse("oauth_register"),
        data=json.dumps({"client_name": "Chat app", "redirect_uris": [CALLBACK]}),
        content_type="application/json",
    )
    assert response.status_code == 201
    return OAuthClient.objects.get(client_id=response.json()["client_id"])


def _params(app, **overrides):
    params = {
        "client_id": app.client_id,
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "state": "xyz",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "scope": "submit moderate",
    }
    params.update(overrides)
    return params


def _returned(response):
    """The query the app gets back, read from the page that sends it on."""
    assert response.status_code == 200, response.content[:300]
    url = response.context["url"]
    assert url.startswith(CALLBACK)
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _consent(client, app, **form):
    return client.post(
        reverse("oauth_authorize"), {**_params(app), "decision": "allow", **form}
    )


def _tokens(client, app, code, **overrides):
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": app.client_id,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
    }
    form.update(overrides)
    return client.post(reverse("oauth_token"), form)


def _call(client, access):
    return client.post(
        reverse("mcp"),
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {access}",
    )


# Discovery --------------------------------------------------------------------


def test_a_401_says_where_to_sign_in(client, db, settings):
    response = client.post(reverse("mcp"), data="{}", content_type="application/json")
    assert response.status_code == 401
    base = settings.SITE_BASE_URL.rstrip("/")
    assert (
        f'resource_metadata="{base}/.well-known/oauth-protected-resource"'
        in response["WWW-Authenticate"]
    )


def test_the_metadata_documents_agree(client, db, settings):
    base = settings.SITE_BASE_URL.rstrip("/")
    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        resource = client.get(path).json()
        assert resource["resource"] == f"{base}/mcp"
        assert resource["authorization_servers"] == [base]

    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == base
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["registration_endpoint"].endswith(reverse("oauth_register"))


# Registration -----------------------------------------------------------------


@pytest.mark.parametrize(
    "uris",
    [None, [], ["http://app.example/cb"], ["javascript:alert(1)"], ["https://a.example/#x"]],
)
def test_registration_refuses_unsafe_return_addresses(client, db, uris):
    response = client.post(
        reverse("oauth_register"),
        data=json.dumps({"client_name": "x", "redirect_uris": uris}),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert OAuthClient.objects.count() == 0


def test_a_desktop_app_may_return_to_this_machine(client, db):
    response = client.post(
        reverse("oauth_register"),
        data=json.dumps({"redirect_uris": ["http://localhost:53124/callback"]}),
        content_type="application/json",
    )
    assert response.status_code == 201


def test_registration_is_limited_per_address(client, db, monkeypatch):
    from mcpserver import oauth_views

    monkeypatch.setattr(oauth_views, "REGISTRATIONS_PER_HOUR", 2)
    body = json.dumps({"redirect_uris": [CALLBACK]})
    codes = [
        client.post(
            reverse("oauth_register"), data=body, content_type="application/json"
        ).status_code
        for _ in range(3)
    ]
    assert codes == [201, 201, 429]


def test_unused_registrations_are_forgotten(app):
    OAuthClient.objects.update(created_at=timezone.now() - timedelta(days=8))
    oauth.prune()
    assert OAuthClient.objects.count() == 0


# Consent ----------------------------------------------------------------------


def test_consent_needs_a_signed_in_person(client, app):
    response = client.get(reverse("oauth_authorize"), _params(app))
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]


def test_an_unregistered_return_address_is_never_redirected_to(client, app, moderator):
    client.force_login(moderator)
    response = client.get(
        reverse("oauth_authorize"), _params(app, redirect_uri="https://evil.example/cb")
    )
    assert response.status_code == 400
    assert "evil.example" not in response.content.decode()

    unknown = client.get(reverse("oauth_authorize"), _params(app, client_id="nope"))
    assert unknown.status_code == 400


def test_pkce_is_required(client, app, moderator):
    client.force_login(moderator)
    response = client.get(reverse("oauth_authorize"), _params(app, code_challenge=""))
    assert _returned(response)["error"] == "invalid_request"

    plain = client.get(
        reverse("oauth_authorize"), _params(app, code_challenge_method="plain")
    )
    assert _returned(plain)["error"] == "invalid_request"


def test_a_token_for_some_other_server_is_refused(client, app, moderator):
    client.force_login(moderator)
    response = client.get(
        reverse("oauth_authorize"), _params(app, resource="https://other.example/mcp")
    )
    assert _returned(response)["error"] == "invalid_target"


def test_the_consent_page_names_the_app_and_offers_moderate_to_moderators_only(
    client, app, moderator
):
    client.force_login(moderator)
    page = client.get(reverse("oauth_authorize"), _params(app)).content.decode()
    assert "Chat app" in page
    assert "grant_moderate" in page
    assert "{%" not in page and "{{" not in page


def test_declining_returns_an_error_and_no_code(client, app, moderator):
    client.force_login(moderator)
    response = _consent(client, app, decision="deny")
    assert _returned(response)["error"] == "access_denied"
    assert OAuthCode.objects.count() == 0


def test_an_account_that_cannot_hold_a_token_cannot_connect(client, app, submitter):
    client.force_login(submitter)
    assert client.get(reverse("oauth_authorize"), _params(app)).status_code == 400
    assert _consent(client, app).status_code == 400
    assert OAuthCode.objects.count() == 0


# Tokens -----------------------------------------------------------------------


def test_the_whole_way_round(client, app, moderator, settings):
    client.force_login(moderator)
    back = _returned(_consent(client, app))
    assert back["state"] == "xyz"
    assert back["iss"] == settings.SITE_BASE_URL.rstrip("/")
    client.logout()

    response = _tokens(client, app, back["code"])
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "Bearer"
    # Asked for both; the box was not ticked.
    assert body["scope"] == "submit"

    listed = _call(client, body["access_token"])
    assert listed.status_code == 200
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert "submit_event" in names and "list_queue" not in names

    token = ApiToken.objects.get()
    assert token.name == "Chat app"
    assert token.expires_at is not None


def test_moderate_is_a_box_the_moderator_ticks(client, app, moderator):
    client.force_login(moderator)
    back = _returned(_consent(client, app, grant_moderate="on"))
    body = _tokens(client, app, back["code"]).json()
    assert body["scope"] == "moderate submit"


def test_an_ordinary_user_cannot_grant_moderate_by_tampering(
    client, app, submitter, settings
):
    from allauth.account.models import EmailAddress

    settings.AGENT_TOKENS_FOR_ALL = True
    EmailAddress.objects.create(
        user=submitter, email=submitter.email, verified=True, primary=True
    )
    client.force_login(submitter)
    page = client.get(reverse("oauth_authorize"), _params(app)).content.decode()
    assert "grant_moderate" not in page

    back = _returned(_consent(client, app, grant_moderate="on"))
    assert _tokens(client, app, back["code"]).json()["scope"] == "submit"


def test_a_code_needs_its_verifier_and_its_own_app(client, app, moderator):
    client.force_login(moderator)
    code = _returned(_consent(client, app))["code"]
    assert _tokens(client, app, code, code_verifier="w" * 64).status_code == 400
    assert _tokens(client, app, code, client_id="someone-else").status_code == 400
    assert _tokens(client, app, code, redirect_uri=CALLBACK + "/x").status_code == 400
    assert ApiToken.objects.count() == 0


def test_a_code_works_once_and_a_replay_signs_the_app_out(client, app, moderator):
    client.force_login(moderator)
    code = _returned(_consent(client, app))["code"]
    access = _tokens(client, app, code).json()["access_token"]
    assert _tokens(client, app, code).status_code == 400
    assert _call(client, access).status_code == 401


def test_a_code_expires(client, app, moderator):
    client.force_login(moderator)
    code = _returned(_consent(client, app))["code"]
    OAuthCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert _tokens(client, app, code).json()["error"] == "invalid_grant"


def test_the_access_token_expires_and_refresh_rotates(client, app, moderator):
    client.force_login(moderator)
    first = _tokens(client, app, _returned(_consent(client, app))["code"]).json()
    ApiToken.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert _call(client, first["access_token"]).status_code == 401

    def refresh(value):
        return client.post(
            reverse("oauth_token"),
            {
                "grant_type": "refresh_token",
                "refresh_token": value,
                "client_id": app.client_id,
            },
        )

    second = refresh(first["refresh_token"])
    assert second.status_code == 200
    assert _call(client, second.json()["access_token"]).status_code == 200
    # The same row, so "sent by" keeps naming one thing.
    assert ApiToken.objects.count() == 1
    # The old refresh token died when the new one was made.
    assert refresh(first["refresh_token"]).status_code == 400


def test_disconnecting_on_the_profile_stops_it(client, app, moderator):
    client.force_login(moderator)
    body = _tokens(client, app, _returned(_consent(client, app))["code"]).json()
    page = client.get(reverse("profile")).content.decode()
    assert "a connected app" in page

    client.post(reverse("api_token_revoke", args=[ApiToken.objects.get().pk]))
    assert _call(client, body["access_token"]).status_code == 401
    refreshed = client.post(
        reverse("oauth_token"),
        {
            "grant_type": "refresh_token",
            "refresh_token": body["refresh_token"],
            "client_id": app.client_id,
        },
    )
    assert refreshed.status_code == 400


def test_signing_in_again_replaces_the_earlier_sign_in(client, app, moderator):
    client.force_login(moderator)
    old = _tokens(client, app, _returned(_consent(client, app))["code"]).json()
    new = _tokens(client, app, _returned(_consent(client, app))["code"]).json()
    assert _call(client, old["access_token"]).status_code == 401
    assert _call(client, new["access_token"]).status_code == 200
    assert ApiToken.objects.active().count() == 1


def test_an_apps_token_does_not_open_the_json_api(client, app, moderator):
    client.force_login(moderator)
    body = _tokens(client, app, _returned(_consent(client, app))["code"]).json()
    client.logout()
    response = client.get(
        reverse("api_categories"), HTTP_AUTHORIZATION=f"Bearer {body['access_token']}"
    )
    assert response.status_code == 401


def test_connected_apps_do_not_count_against_the_five_keys(client, app, moderator):
    client.force_login(moderator)
    _tokens(client, app, _returned(_consent(client, app))["code"])
    for n in range(ApiToken.MAX_LIVE_PER_USER):
        client.post(reverse("api_token_create"), {"name": f"Key {n}"})
    assert ApiToken.objects.filter(audience="").count() == ApiToken.MAX_LIVE_PER_USER
