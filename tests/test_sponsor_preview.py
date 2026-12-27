"""What a sponsor is shown before paying: how it looks, and how many will see it."""

import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfig
from digest.models import DigestDelivery, DigestRun, Subscriber
from events.models import Event, Occurrence
from sponsors import services, traffic
from sponsors.models import FrontPageDay, SponsorImage, SponsorOrder, SponsorStat

from .test_sponsor_weekly import (  # noqa: F401  (fixtures)
    BROWSER, Product, Status, buyer, config, event, form_data, fresh_cache,
    moderator, picture, reader, selling, stripe_calls,
)

AGREE = {"agree": "on"}


@pytest.fixture
def draft(selling, buyer, reader):  # noqa: F811
    def make(product):
        reader.force_login(buyer)
        url = "sponsor_ad" if product == Product.TIMELINE_AD else "sponsor_newsletter"
        assert reader.post(reverse(url), form_data(product)).status_code == 302
        return SponsorOrder.objects.get(status=Status.DRAFT, product=product)
    return make


def history(days, plain=100, ads=120, ago=0):
    today = timezone.localdate()
    FrontPageDay.objects.bulk_create(
        FrontPageDay(day=today - timedelta(days=n + ago), plain_views=plain, ad_views=ads)
        for n in range(days + 1)
    )


# --- the simulation ----------------------------------------------------------


@pytest.mark.parametrize("theme", ["classic", "river"])
def test_the_preview_is_the_real_front_page_and_counts_nothing(reader, draft, event, theme):  # noqa: F811
    SiteConfig.objects.update(theme=theme)
    order = draft(Product.TIMELINE_AD)
    page = reader.get(reverse("sponsor_preview", args=[order.pk])).content.decode()
    frame = reverse("sponsor_preview_frame", args=[order.pk])
    assert page.count(f'<iframe src="{frame}"') == 2
    response = reader.get(frame)
    html = response.content.decode()
    assert "Riverside Bikes" in html and "Sponsored" in html and event.title in html
    assert 'id="filters"' in html
    # Framed by this site and by nobody else; every other page by no one.
    assert "frame-ancestors 'self'" in response["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in reader.get(reverse("index"))["Content-Security-Policy"]
    assert not SponsorStat.objects.exists()
    # A draft is on nobody's front page but this one.
    assert "Riverside Bikes" not in reader.get(reverse("index")).content.decode()


def test_the_email_preview_is_the_real_email(reader, draft, event):  # noqa: F811
    order = draft(Product.NEWSLETTER)
    html = reader.get(reverse("sponsor_preview_frame", args=[order.pk])).content.decode()
    assert "Riverside Bikes" in html and event.title in html and "Unsubscribe" in html


def test_a_promotion_can_be_seen_before_buying(client, config, event, buyer, django_user_model):  # noqa: F811
    client.force_login(buyer)
    frame = reverse("sponsor_promote_frame", args=[event.slug])
    assert frame in client.get(reverse("sponsor_promote", args=[event.slug])).content.decode()
    html = client.get(frame).content.decode()
    assert "Sponsored" in html and reverse("sponsor_go", args=[0]) in html
    assert not SponsorOrder.objects.exists()
    client.force_login(django_user_model.objects.create_user("x", "x@example.com", "pw"))
    assert client.get(frame).status_code == 404


def test_a_draft_is_its_buyers_alone(client, reader, draft, moderator, django_user_model):  # noqa: F811
    order = draft(Product.TIMELINE_AD)
    stranger = django_user_model.objects.create_user("x", "x@example.com", "pw")
    for who in (stranger, moderator):
        client.force_login(who)
        for name in ("sponsor_preview", "sponsor_preview_frame", "sponsor_draft_edit", "sponsor_order"):
            assert client.get(reverse(name, args=[order.pk])).status_code == 404
    assert client.get(reverse("mod_sponsor", args=[order.pk])).status_code == 404
    assert b"Riverside" not in client.get(reverse("mod_sponsors") + "?view=all").content


# --- changing it -------------------------------------------------------------


def test_changing_the_words_keeps_the_picture(reader, draft):  # noqa: F811
    order = draft(Product.TIMELINE_AD)
    before = SponsorImage.objects.get(order=order).checksum
    edit = reverse("sponsor_draft_edit", args=[order.pk])
    page = reader.get(edit).content.decode()
    assert "Riverside Bikes" in page and order.image_url in page
    data = form_data(Product.TIMELINE_AD, headline="Trail Bikes")
    del data["image"]
    assert reader.post(edit, data).status_code == 302
    order.refresh_from_db()
    assert order.headline == "Trail Bikes"
    assert SponsorImage.objects.get(order=order).checksum == before
    reader.post(edit, data | {"image": picture((600, 600))})
    assert SponsorImage.objects.get(order=order).checksum != before


def test_a_new_draft_replaces_the_last(draft):
    draft(Product.TIMELINE_AD)
    draft(Product.TIMELINE_AD)
    assert SponsorOrder.objects.count() == SponsorImage.objects.count() == 1


def test_backing_out_of_payment_loses_nothing(reader, draft, stripe_calls):  # noqa: F811
    order = draft(Product.TIMELINE_AD)
    preview = reverse("sponsor_preview", args=[order.pk])
    assert reader.post(preview, AGREE).status_code == 303
    assert reader.post(preview, AGREE).status_code == 404  # one payment page, not two
    stripe_calls.state["session_status"] = "open"
    reader.post(reverse("sponsor_order_reopen", args=[order.pk]))
    order.refresh_from_db()
    assert order.status == Status.DRAFT and order.headline == "Riverside Bikes"
    assert ("expire", f"cs_test_{order.pk}") in stripe_calls
    assert reader.post(preview, AGREE).status_code == 303


def test_reopening_after_paying_keeps_the_payment(reader, draft, stripe_calls):  # noqa: F811
    order = draft(Product.TIMELINE_AD)
    reader.post(reverse("sponsor_preview", args=[order.pk]), AGREE)
    stripe_calls.state["fail"].add("expire")
    reader.post(reverse("sponsor_order_reopen", args=[order.pk]))
    order.refresh_from_db()
    assert order.status == Status.AWAITING_REVIEW


def test_a_week_taken_while_looking_is_not_sold_twice(reader, draft, buyer, stripe_calls):  # noqa: F811
    order = draft(Product.NEWSLETTER)
    SponsorOrder.objects.create(
        product=Product.NEWSLETTER, buyer=buyer, status=Status.APPROVED, currency="cad",
        amount=50, starts_on=order.starts_on, ends_on=order.ends_on,
    )
    response = reader.post(reverse("sponsor_preview", args=[order.pk]), AGREE, follow=True)
    assert b"just been taken" in response.content
    order.refresh_from_db()
    assert order.status == Status.DRAFT and not stripe_calls


def test_drafts_can_be_discarded_and_are_forgotten(reader, draft):  # noqa: F811
    order = draft(Product.TIMELINE_AD)
    reader.post(reverse("sponsor_draft_discard", args=[order.pk]))
    assert not SponsorOrder.objects.exists()
    draft(Product.TIMELINE_AD)
    services.housekeeping()
    assert SponsorOrder.objects.exists()
    SponsorOrder.objects.update(updated_at=timezone.now() - timedelta(days=15))
    services.housekeeping()
    assert not SponsorOrder.objects.exists() and not SponsorImage.objects.exists()


# --- the estimate ------------------------------------------------------------


def test_the_front_page_is_counted_with_nothing_sponsored(reader, event, moderator):  # noqa: F811
    home = reverse("index")
    reader.get(home)
    reader.get(home, {"when": "week"})
    reader.get(home, {"noncommercial": "1"})
    reader.get(home, headers={"HX-Request": "true"})
    reader.get(home, headers={"User-Agent": "Googlebot/2.1"})
    reader.force_login(moderator)
    reader.get(home)
    day = FrontPageDay.objects.get()
    assert (day.plain_views, day.ad_views) == (1, 2)


def test_no_estimate_until_there_is_a_week_to_go_on(db):
    assert traffic.for_ad().views is None
    history(7)  # today, six whole days, and the partial day it began
    assert traffic.for_ad().views is None
    FrontPageDay.objects.all().delete()
    history(8)
    found = traffic.for_ad()
    assert (found.views, found.basis_days) == (840, 7)


def test_days_nobody_came_count_and_old_ones_do_not(db):
    history(0, ads=0, ago=60)
    history(6, ads=100)
    # Six whole days of 100 in a 28-day window: 600 / 28 * 7.
    assert traffic.for_ad().views == 150


@pytest.mark.parametrize("value,shown", [(7, 7), (47, 40), (199, 190), (1287, 1200), (0, 0)])
def test_estimates_round_down(value, shown):
    assert traffic.round_down(value) == shown


def test_the_email_estimate_is_what_last_went_out(selling):  # noqa: F811
    assert traffic.for_newsletter().emails is None
    for n in range(5):
        Subscriber.objects.create(email=f"r{n}@example.com", confirmed_at=timezone.now())
    assert traffic.for_newsletter().emails == 5
    run = DigestRun.objects.create(send_date=timezone.localdate(), finished_at=timezone.now())
    for n, status in enumerate(["sent", "sent", "sent", "skipped", "failed"]):
        DigestDelivery.objects.create(run=run, email=f"r{n}@example.com", status=status)
    assert traffic.for_newsletter().emails == 3


def test_a_promotion_counts_only_the_issues_it_would_be_in(selling, buyer):  # noqa: F811
    history(8, plain=100)
    Subscriber.objects.create(email="a@example.com", confirmed_at=timezone.now())
    concert = Event.objects.create(title="Concert", status=Event.Status.PUBLISHED, submitted_by=buyer)
    Occurrence.objects.create(event=concert, start=timezone.now() + timedelta(days=20))
    today = timezone.localdate()
    found = traffic.for_promotion(concert, today, today + timedelta(days=13))
    assert found.views == 1400 and found.emails is None
    found = traffic.for_promotion(concert, today + timedelta(days=7), today + timedelta(days=20))
    assert found.emails == 1


def test_the_promotion_estimate_follows_the_date(client, config, event, buyer):  # noqa: F811
    history(8, plain=100)
    client.force_login(buyer)
    url = reverse("sponsor_promote", args=[event.slug])
    today = timezone.localdate()
    assert client.get(url).context["estimate"].views == 600
    later = client.get(url, {"starts_on": (today + timedelta(days=4)).isoformat()})
    assert later.context["estimate"].views == 200
    gone = client.get(url, {"starts_on": (today + timedelta(days=40)).isoformat()})
    assert gone.context["estimate"] is None and b"Choose a day" in gone.content
    assert client.get(url, {"starts_on": "nonsense"}).status_code == 200


def test_the_estimate_is_shown_where_the_decision_is_made(reader, draft, event):  # noqa: F811
    history(8, ads=200)
    order = draft(Product.TIMELINE_AD)
    for url in (reverse("sponsor_preview", args=[order.pk]), reverse("sponsor_info")):
        page = reader.get(url).content.decode()
        # The separator is the locale's: a comma, or a no-break space.
        assert re.search(r"1[,\s]400", page), url
    FrontPageDay.objects.all().delete()
    page = reader.get(reverse("sponsor_preview", args=[order.pk])).content.decode()
    assert "long enough to estimate" in page
