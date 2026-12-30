"""The way from "Advertise" to a booked ad, for someone who has never been here.

Each of these was a place where a willing buyer got stuck or was told
something untrue.
"""

import re
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfig
from sponsors import services, traffic
from sponsors.forms import WeeklyForm
from sponsors.models import SponsorCode, SponsorConfig, SponsorOrder

from .test_sponsor_preview import AGREE, draft  # noqa: F401
from .test_sponsor_weekly import (  # noqa: F401  (fixtures)
    Product, Status, buyer, config, event, form_data, fresh_cache, make,
    moderator, reader, selling, stripe_calls,
)

SIGNUP = {
    "email": "shop@example.com", "username": "CornerShop",
    "password1": "a-long-pass-9", "password2": "a-long-pass-9",
}


def sign_up(client, onward):
    response = client.post(reverse("account_signup"), SIGNUP | {"next": onward})
    assert response.status_code == 302
    return re.search(r"https?://[^/\s]+(/\S*confirm-email\S*)", mail.outbox[-1].body).group(1)


# --- signing in on the way -----------------------------------------------------


@pytest.mark.parametrize("name,words", [
    ("sponsor_ad", "Make your ad"), ("sponsor_newsletter", "Write your message"),
    ("sponsor_pick_event", "Promote your event"),
])
def test_signed_out_you_are_told_what_is_next_not_sent_to_a_form(client, selling, name, words):  # noqa: F811
    url = reverse(name)
    response = client.get(url)
    page = response.content.decode()
    assert response.status_code == 200 and words in page
    assert f"{reverse('account_signup')}?next={url.replace('/', '%2F')}" in page
    assert f"{reverse('account_login')}?next={url.replace('/', '%2F')}" in page


def test_promoting_asks_for_the_account_that_listed_it(client, config, event):  # noqa: F811
    page = client.get(reverse("sponsor_promote", args=[event.slug])).content.decode()
    assert "account that listed this event" in page
    assert "Create an account" not in page  # A new one could not promote it.


def test_confirming_your_address_carries_on_signed_in(client, selling):  # noqa: F811
    link = sign_up(client, reverse("sponsor_ad"))
    response = client.post(link)
    assert response["Location"] == reverse("sponsor_ad")
    assert b"See how it looks" in client.get(response["Location"]).content


def test_confirming_on_another_device_still_knows_where_you_were_going(client, selling):  # noqa: F811
    link = sign_up(client, reverse("sponsor_ad"))
    phone = type(client)()
    page = phone.get(link).content.decode()
    assert f'name="next" value="{reverse("sponsor_ad")}"' in page
    response = phone.post(link)
    assert response["Location"] == reverse("sponsor_ad")
    # The link alone signs nobody in.
    assert b"Create an account" in phone.get(response["Location"]).content


def test_the_confirmation_link_never_points_off_the_site(client, db):
    assert "evil" not in sign_up(client, "https://evil.example/")


# --- finding your way back -------------------------------------------------------


def test_the_account_page_leads_to_sponsorships(client, buyer, selling):  # noqa: F811
    client.force_login(buyer)
    assert reverse("sponsor_info") in client.get(reverse("profile")).content.decode()
    make(Product.TIMELINE_AD, buyer)
    page = client.get(reverse("profile")).content.decode()
    assert f'href="{reverse("sponsor_orders")}"' in page
    # Still reachable when nothing is for sale any more.
    SponsorConfig.objects.update(enabled=False)
    assert reverse("sponsor_orders") in client.get(reverse("profile")).content.decode()


def test_a_saved_draft_is_picked_up_again(reader, draft):  # noqa: F811
    order = draft(Product.TIMELINE_AD)
    edit = reverse("sponsor_draft_edit", args=[order.pk])
    page = reader.get(reverse("sponsor_info")).content.decode()
    assert edit in page and "Carry on with your ad" in page
    assert reader.get(reverse("sponsor_ad"))["Location"] == edit


def test_the_first_page_says_when_the_next_week_is(client, selling, buyer):  # noqa: F811
    monday = services.next_open_week(Product.TIMELINE_AD)["monday"]
    assert f"Next open week: {monday:%a} {monday.day} {monday:%b}" in (
        client.get(reverse("sponsor_info")).content.decode()
    )
    for week in services.week_calendar(Product.NEWSLETTER):
        make(Product.NEWSLETTER, buyer, monday=week["monday"])
    page = client.get(reverse("sponsor_info")).content.decode()
    assert "Booked up right now" in page and reverse("sponsor_newsletter") not in page


# --- snags on the way ------------------------------------------------------------


def test_a_bare_domain_is_a_link():
    form = WeeklyForm({
        "week": "2030-01-07", "headline": "Shop", "body": "Hi", "link_url": "yourshop.com",
    })
    assert form.is_valid() and form.cleaned_data["link_url"] == "https://yourshop.com"
    assert 'type="url"' not in str(form["link_url"])


def test_a_used_up_code_is_not_announced_as_applied(reader, buyer, selling):  # noqa: F811
    code = SponsorCode.objects.create(note="One only", max_uses=1)
    make(Product.TIMELINE_AD, buyer, code=code)
    page = reader.get(reverse("sponsor_info"), {"code": code.code}).content.decode()
    assert "on us" not in page and "fully used" in page


def test_starting_again_closes_the_first_payment_page(reader, buyer, event, config, stripe_calls):  # noqa: F811
    code = SponsorCode.objects.create(note="Half", percent_off=50, max_uses=1)
    today = timezone.localdate()
    first, _url = services.start_promotion(event, buyer, today, code=code.code)
    second, _url = services.start_promotion(event, buyer, today, code=code.code)
    first.refresh_from_db()
    assert first.status == Status.ABANDONED
    assert second.status == Status.CHECKOUT and second.code == code


def test_a_second_free_one_is_refused_before_the_work_is_done(client, buyer, selling):  # noqa: F811
    SponsorConfig.objects.update(ad_price=0)
    order = make(Product.TIMELINE_AD, buyer)
    SponsorOrder.objects.filter(pk=order.pk).update(amount=0)
    client.force_login(buyer)
    page = client.get(reverse("sponsor_ad")).content.decode()
    assert "already have a free one" in page and "See how it looks" not in page


def test_the_weekly_email_is_promised_only_when_it_will_carry_the_event(client, buyer, event, selling):  # noqa: F811
    client.force_login(buyer)
    url = reverse("sponsor_promote", args=[event.slug])
    today = timezone.localdate()
    last = services.promote_window(event, today)[1]
    assert ("and in the weekly email" in client.get(url, {"starts_on": today}).content.decode()) == bool(
        traffic.issues_with(event, today, last)
    )
    SiteConfig.objects.update(digest_enabled=False)
    for page in (url, reverse("sponsor_info")):
        assert "and in the weekly email" not in client.get(page).content.decode()


def test_taken_days_show_before_paying(client, buyer, event, config):  # noqa: F811
    config.promote_daily_slots = 1
    config.save()
    today = timezone.localdate()
    make(Product.TIMELINE_AD, buyer)  # Another product takes no promotion spot.
    client.force_login(buyer)
    url = reverse("sponsor_promote", args=[event.slug])
    assert b"Spots are taken" not in client.get(url, {"starts_on": today}).content
    SponsorOrder.objects.create(
        product=Product.PROMOTE_EVENT, buyer=buyer, status=Status.APPROVED,
        starts_on=today, ends_on=today, amount=20, currency="cad",
    )
    assert b"Spots are taken" in client.get(url, {"starts_on": today}).content


def test_an_email_sponsor_sees_no_results_before_the_email_is_due(client, buyer, selling):  # noqa: F811
    today = timezone.localdate()
    order = make(Product.NEWSLETTER, buyer, monday=today - timedelta(days=today.weekday()))
    SiteConfig.objects.update(digest_weekday=today.weekday())
    assert order.has_results
    if today.weekday() < 6:
        SiteConfig.objects.update(digest_weekday=today.weekday() + 1)
        assert order.has_started and not order.has_results
        client.force_login(buyer)
        assert b"Results will appear here" in client.get(
            reverse("sponsor_order", args=[order.pk])
        ).content
