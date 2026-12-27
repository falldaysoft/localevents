"""Sign in with Google: one person, one account, and no button until set up.

Google itself is replaced at the token exchange, so everything on this side of
it (state, id token claims, account matching) runs for real.
"""

from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.urls import reverse

pytestmark = pytest.mark.django_db


@pytest.fixture
def google(settings, monkeypatch, client):
    settings.SOCIALACCOUNT_PROVIDERS = {
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APPS": [{"client_id": "cid", "secret": "shh"}],
        }
    }

    def sign_in(email="pat@gmail.com", sub="1", process="login", next="", **claims):
        claims = {
            "iss": "https://accounts.google.com", "aud": "cid", "sub": sub,
            "iat": 1, "exp": 9999999999, "email": email, "email_verified": True,
            **claims,
        }
        token = jwt.encode(claims, "x" * 32, algorithm="HS256")
        monkeypatch.setattr(
            OAuth2Client, "get_access_token",
            lambda *a, **k: {"access_token": "t", "id_token": token},
        )
        url = reverse("google_login") + f"?process={process}&next={next}"
        start = client.post(url)
        assert start.status_code == 302
        assert start.url.startswith("https://accounts.google.com/")
        state = parse_qs(urlparse(start.url).query)["state"][0]
        return client.get(reverse("google_callback"), {"code": "c", "state": state})

    return sign_in


def signed_in_as(client):
    return client.session.get("_auth_user_id")


def make_user(django_user_model, email, verified=True):
    user = django_user_model.objects.create_user(
        username=email.split("@")[0] + "-name", email=email, password="pw-12345678"
    )
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=verified)
    return user


def test_no_button_and_no_way_in_until_it_is_set_up(client, settings):
    settings.SOCIALACCOUNT_PROVIDERS = {"google": {"APPS": []}}
    for page in ("account_login", "account_signup"):
        assert b"Continue with Google" not in client.get(reverse(page)).content
    assert client.post(reverse("google_login")).status_code == 404


def test_the_button_is_on_both_pages_and_keeps_where_you_were_going(client, google):
    for page in ("account_login", "account_signup"):
        body = client.get(reverse(page) + "?next=/submit/").content.decode()
        assert "Continue with Google" in body
        assert "process=login&amp;next=%2Fsubmit%2F" in body


def test_the_csp_lets_the_button_reach_google(client, google):
    header = client.get(reverse("account_login"))["Content-Security-Policy"]
    form_action = next(d for d in header.split(";") if "form-action" in d)
    assert "https://accounts.google.com" in form_action


def test_a_new_person_is_signed_in_with_nothing_to_fill_in(
    client, google, django_user_model, mailoutbox
):
    response = google(next="/submit/")
    assert response.status_code == 302 and response.url == "/submit/"
    user = django_user_model.objects.get()
    assert signed_in_as(client) == str(user.pk)
    assert user.username == "Member"
    assert EmailAddress.objects.get(user=user).verified
    assert not mailoutbox


def test_only_the_address_is_asked_for(client, google):
    start = client.post(reverse("google_login"))
    scope = parse_qs(urlparse(start.url).query)["scope"][0]
    assert set(scope.split()) == {"openid", "email"}


def test_display_names_are_placeholders_that_never_show_the_address(
    google, django_user_model
):
    google()
    google(email="secret.name@gmail.com", sub="2")
    names = set(django_user_model.objects.values_list("username", flat=True))
    assert len(names) == 2
    assert all(name.startswith("Member") for name in names)


def test_gmail_lands_in_the_account_that_address_already_has(
    client, google, django_user_model
):
    user = make_user(django_user_model, "pat@gmail.com")
    google(email="Pat@gmail.com")
    assert signed_in_as(client) == str(user.pk)
    assert SocialAccount.objects.get().user == user
    user.refresh_from_db()
    assert user.check_password("pw-12345678")


def test_a_returning_person_is_known_by_id_not_address(
    client, google, django_user_model
):
    google()
    google(email="renamed@gmail.com")
    assert django_user_model.objects.count() == 1


def test_an_unconfirmed_account_loses_its_password_to_the_mailbox_owner(
    client, google, django_user_model
):
    """Whoever typed the address in never proved it was theirs."""
    user = make_user(django_user_model, "pat@gmail.com", verified=False)
    google()
    assert signed_in_as(client) == str(user.pk)
    user.refresh_from_db()
    assert not user.has_usable_password()
    assert EmailAddress.objects.get(user=user).verified


def test_an_account_made_from_an_email_can_be_opened(
    client, google, django_user_model
):
    """Events sent in by email make an account with no password or address row."""
    user = django_user_model.objects.create_user(username="p", email="pat@gmail.com")
    google()
    assert signed_in_as(client) == str(user.pk)


def test_an_address_google_does_not_run_cannot_open_an_existing_account(
    client, google, django_user_model
):
    make_user(django_user_model, "pat@example.com")
    response = google(email="pat@example.com")
    assert response.url == reverse("account_login")
    assert signed_in_as(client) is None
    assert not SocialAccount.objects.exists()
    assert b"then connect Google" in client.get(response.url).content


def test_a_workspace_address_can(client, google, django_user_model):
    user = make_user(django_user_model, "pat@example.com")
    google(email="pat@example.com", hd="example.com")
    assert signed_in_as(client) == str(user.pk)


def test_an_unverified_google_address_gets_nowhere(client, google, django_user_model):
    google(email_verified=False)
    assert signed_in_as(client) is None
    assert not django_user_model.objects.exists()


def test_connecting_from_the_account_page(client, google, django_user_model):
    user = make_user(django_user_model, "pat@example.com")
    client.force_login(user)
    assert b"Sign in with your Google account" in client.get(reverse("profile")).content
    response = google(email="elsewhere@gmail.com", process="connect")
    assert response.url == reverse("profile")
    assert SocialAccount.objects.get().user == user
    assert b"Connected to elsewhere@gmail.com" in client.get(reverse("profile")).content


def test_google_cannot_be_removed_while_it_is_the_only_way_in(client, google):
    google()
    account = SocialAccount.objects.get()
    client.post(reverse("socialaccount_connections"), {"account": account.pk})
    assert SocialAccount.objects.exists()


def test_a_device_star_follows_its_owner_in(client, google, monkeypatch):
    seen = []
    monkeypatch.setattr(
        "accounts.signals.merge_anonymous_interest", lambda user, fp: seen.append(user)
    )
    google()
    assert len(seen) == 1
