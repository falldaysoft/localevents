"""Moderators trying sponsorships out before anybody can buy one.

What must hold: a moderator can go all the way through, nobody else can tell,
no card or Stripe call is involved, and nothing is left in the way afterwards.
"""

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from digest.content import base_listing, default_filter
from sponsors import services
from sponsors.models import SponsorConfig, SponsorOrder

from .test_sponsor_offers import no_stripe  # noqa: F401
from .test_sponsor_preview import AGREE
from .test_sponsor_weekly import (  # noqa: F401  (fixtures)
    Product, Status, buyer, config, event, form_data, fresh_cache, make,
    moderator, reader, selling, stripe_calls,
)

NOTE = "only moderators see this"


@pytest.fixture
def trial(selling, no_stripe):  # noqa: F811
    """Closed, no product ticked and no Stripe set up: only the trial is on."""
    SponsorConfig.objects.update(
        enabled=False, newsletter_enabled=False, ad_enabled=False, moderator_trial=True,
        stripe_secret_key_enc="", stripe_webhook_secret_enc="",
    )


@pytest.fixture
def helper(django_user_model, db):
    """A moderator without the permission to charge cards."""
    user = django_user_model.objects.create_user("helper", "helper@example.com", "pw")
    user.groups.add(Group.objects.get_or_create(name="Moderators")[0])
    return user


def ad_running_now(user):
    order = make(Product.TIMELINE_AD, user, is_trial=True)
    SponsorOrder.objects.filter(pk=order.pk).update(amount=0, stripe_payment_intent_id="")
    return order


def test_everyone_else_sees_nothing(client, trial, buyer, event):  # noqa: F811
    pages = [reverse(n) for n in ("sponsor_info", "sponsor_ad", "sponsor_newsletter", "sponsor_pick_event")]
    pages.append(reverse("sponsor_promote", args=[event.slug]))
    for user in (None, buyer):
        if user:
            client.force_login(user)
        assert [client.get(p).status_code for p in pages] == [404] * len(pages)
        for page in (reverse("index"), reverse("event_detail", args=[event.slug])):
            html = client.get(page).content.decode()
            assert "/sponsor/" not in html


def test_the_trial_is_off_unless_ticked(client, trial, helper):
    SponsorConfig.objects.update(moderator_trial=False)
    client.force_login(helper)
    assert client.get(reverse("sponsor_info")).status_code == 404


@pytest.mark.parametrize("product,name", [
    (Product.TIMELINE_AD, "sponsor_ad"), (Product.NEWSLETTER, "sponsor_newsletter"),
])
def test_a_moderator_can_book_and_approve_without_a_card(
    client, trial, helper, product, name, django_capture_on_commit_callbacks,
):
    client.force_login(helper)
    info = client.get(reverse("sponsor_info")).content.decode()
    assert reverse(name) in info and "trial" in info
    preview = client.post(reverse(name), form_data(product))["Location"]
    assert "Send it in" in client.get(preview).content.decode()
    with django_capture_on_commit_callbacks(execute=True):
        page = client.post(preview, AGREE)["Location"]
    order = SponsorOrder.objects.get()
    assert order.is_trial and order.is_free and order.status == Status.AWAITING_REVIEW
    assert client.get(page).status_code == 200
    # The buyer's mail, marked; moderators are not all told about a rehearsal.
    assert [m.subject.startswith("[Trial]") for m in mail.outbox] == [True]
    review = reverse("mod_sponsor", args=[order.pk])
    assert "Approve" in client.get(review).content.decode()
    client.post(reverse("mod_sponsor_approve", args=[order.pk]), {"seen": order.content_key})
    order.refresh_from_db()
    assert order.status == Status.APPROVED


def test_a_moderator_can_try_it_with_anybodys_event(client, trial, helper, event):  # noqa: F811
    client.force_login(helper)
    url = reverse("sponsor_promote", args=[event.slug])
    response = client.post(url, {"starts_on": timezone.localdate().isoformat(), **AGREE})
    assert response.status_code == 303
    order = SponsorOrder.objects.get()
    services.approve(order, helper)
    assert NOTE in client.get(reverse("index")).content.decode()
    client.logout()
    page = client.get(reverse("index")).content.decode()
    assert event.title in page and "Sponsored" not in page
    assert not any(getattr(e, "is_sponsored", False) for e in base_listing(
        default_filter(), timezone.now())["featured"])


@pytest.mark.parametrize("theme", ["classic", "river"])
def test_an_approved_trial_shows_to_moderators_only(client, trial, helper, buyer, event, theme):  # noqa: F811
    from core.models import SiteConfig

    SiteConfig.objects.update(theme=theme)
    order = ad_running_now(helper)
    image, go = (reverse(n, args=[order.pk]) for n in ("sponsor_image", "sponsor_go"))
    client.force_login(buyer)
    assert "Riverside Bikes" not in client.get(reverse("index")).content.decode()
    assert client.get(image).status_code == 404
    assert "bikes.example" not in client.get(go)["Location"]
    client.force_login(helper)
    page = client.get(reverse("index")).content.decode()
    assert "Riverside Bikes" in page and NOTE in page
    assert client.get(image).status_code == 200
    assert "bikes.example" in client.get(go)["Location"]


def test_the_weekly_email_never_carries_a_trial(trial, helper):
    make(Product.NEWSLETTER, helper, is_trial=True)
    assert services.newsletter_sponsor(timezone.localdate()) is None


def test_opening_for_real_leaves_no_trial_behind(client, selling, helper, buyer, event):  # noqa: F811
    monday = services.next_open_week(Product.TIMELINE_AD)["monday"]
    make(Product.TIMELINE_AD, helper, monday=monday, is_trial=True)
    ad_running_now(helper)
    SponsorConfig.objects.update(moderator_trial=True)  # Left ticked: no effect.
    assert not SponsorConfig.load_for(helper).trial
    assert services.next_open_week(Product.TIMELINE_AD)["monday"] == monday
    client.force_login(helper)
    assert "Riverside Bikes" not in client.get(reverse("index")).content.decode()


def test_a_real_order_still_needs_the_permission_to_charge(selling, helper, buyer):  # noqa: F811
    order = make(Product.TIMELINE_AD, buyer, status=Status.AWAITING_REVIEW)
    with pytest.raises(services.SponsorError, match="permission"):
        services.approve(order, helper)
