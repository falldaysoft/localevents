"""The weekly products (email sponsor, timeline ad) and what sponsors are shown.

Two kinds of failure matter most here: taking money for something that cannot
run, and telling a sponsor a number that is not true.
"""

import importlib
import io
from datetime import datetime, time, timedelta

import pytest
from django.apps import apps
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image as PILImage

from core.models import SiteConfig
from digest import content, sending
from digest.models import DigestDelivery, DigestRun, Subscriber
from events.models import Event, Occurrence
from sponsors import results, services
from sponsors.models import SponsorConfig, SponsorImage, SponsorOrder, SponsorStat
from submissions.models import ModerationAction

from .test_sponsors import (  # noqa: F401  (fixtures)
    buyer, config, event, held_order, moderator, running, stripe_calls,
)

Status = SponsorOrder.Status
Product = SponsorOrder.Product
BROWSER = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


@pytest.fixture
def reader(client):
    client.defaults["HTTP_USER_AGENT"] = BROWSER
    return client


@pytest.fixture
def selling(config):  # noqa: F811
    config.newsletter_enabled = config.ad_enabled = True
    config.save()
    site = SiteConfig.load()
    site.digest_enabled = True
    site.digest_min_events = 1
    site.save()
    return config


def picture(size=(1200, 800), fmt="JPEG"):
    buffer = io.BytesIO()
    PILImage.new("RGB", size, "teal").save(buffer, format=fmt)
    return SimpleUploadedFile("ad.jpg", buffer.getvalue(), content_type="image/jpeg")


def form_data(product, **extra):
    week = next(w for w in services.week_calendar(product) if not w["full"])
    data = {
        "week": week["monday"].isoformat(), "headline": "Riverside Bikes",
        "body": "Spring tune-ups from a shop on the trail.",
        "link_url": "https://bikes.example/tune-up", "agree": "on",
    }
    if product == Product.TIMELINE_AD:
        data |= {"image": picture(), "image_alt": "A row of bikes"}
    return data | extra


def make(product, buyer, *, monday=None, status=Status.APPROVED, **extra):  # noqa: F811
    first, last = services.week_of(monday or timezone.localdate())
    order = SponsorOrder.objects.create(
        product=product, buyer=buyer, status=status, starts_on=first, ends_on=last,
        headline="Riverside Bikes", body="Spring tune-ups.", currency="cad", amount="40",
        link_url="https://www.bikes.example/tune-up", stripe_payment_intent_id="pi_1", **extra,
    )
    if product == Product.TIMELINE_AD:
        SponsorImage.objects.create(
            order=order, data=b"webp", content_type="image/webp", checksum="abc"
        )
    return order


def stat(order, surface="site"):
    return SponsorStat.objects.filter(order=order, surface=surface).first()


# --- what is on sale ---------------------------------------------------------


def test_an_upgrade_starts_selling_nothing_new(client, config, buyer):  # noqa: F811
    client.force_login(buyer)
    for name in ("sponsor_newsletter", "sponsor_ad"):
        assert client.get(reverse(name)).status_code == 404
    assert b"Timeline ad" not in client.get(reverse("sponsor_info")).content


def test_the_email_spot_is_not_sold_while_the_email_is_off(client, selling, buyer):  # noqa: F811
    client.force_login(buyer)
    assert client.get(reverse("sponsor_newsletter")).status_code == 200
    SiteConfig.objects.update(digest_enabled=False)
    assert client.get(reverse("sponsor_newsletter")).status_code == 404


def test_the_calendar_leaves_time_to_review_and_shows_taken_weeks(selling, buyer):  # noqa: F811
    earliest = timezone.localdate() + timedelta(days=services.LEAD_DAYS)
    weeks = services.week_calendar(Product.NEWSLETTER)
    assert len(weeks) == selling.weeks_ahead
    assert all(w["issue_date"] >= earliest for w in weeks)
    assert all(w["monday"].weekday() == 0 for w in weeks)
    make(Product.NEWSLETTER, buyer, monday=weeks[1]["monday"])
    assert [w["full"] for w in services.week_calendar(Product.NEWSLETTER)][:3] == [False, True, False]


# --- buying ------------------------------------------------------------------


@pytest.mark.parametrize("product,url", [
    (Product.NEWSLETTER, "sponsor_newsletter"), (Product.TIMELINE_AD, "sponsor_ad"),
])
def test_booking_goes_to_checkout(client, selling, buyer, stripe_calls, product, url):  # noqa: F811
    client.force_login(buyer)
    assert client.get(reverse(url)).status_code == 200
    response = client.post(reverse(url), form_data(product))
    assert response.status_code == 302, response.context["form"].errors
    assert SponsorOrder.objects.get().status == Status.DRAFT and not stripe_calls
    response = client.post(response["Location"])
    assert response.status_code == 303
    assert response["Location"].startswith("https://checkout.stripe.com/")
    order = SponsorOrder.objects.get()
    assert (order.product, order.status) == (product, Status.CHECKOUT)
    assert order.amount == selling.price_of(product)
    assert (order.ends_on - order.starts_on).days == 6
    assert SponsorImage.objects.filter(order=order).exists() == (product == Product.TIMELINE_AD)


def test_a_taken_or_invented_week_is_refused(client, selling, buyer, stripe_calls):  # noqa: F811
    client.force_login(buyer)
    data = form_data(Product.NEWSLETTER)
    make(Product.NEWSLETTER, buyer, monday=datetime.fromisoformat(data["week"]).date())
    assert b"just been taken" in client.post(reverse("sponsor_newsletter"), data).content
    data["week"] = (datetime.fromisoformat(data["week"]) + timedelta(days=1)).date().isoformat()
    assert b"can&#x27;t be booked" in client.post(reverse("sponsor_newsletter"), data).content
    assert SponsorOrder.objects.count() == 1


@pytest.mark.parametrize("change,message", [
    ({"link_url": "ftp://files.example/x"}, b"http or https"),
    ({"image": SimpleUploadedFile("x.svg", b"<svg xmlns='x'></svg>")}, b"SVG"),
    ({"image": SimpleUploadedFile("x.jpg", b"not a picture")}, b"does not look like an image"),
])
def test_bad_ads_are_refused_with_a_reason(client, selling, buyer, change, message):  # noqa: F811
    client.force_login(buyer)
    response = client.post(reverse("sponsor_ad"), form_data(Product.TIMELINE_AD, **change))
    assert response.status_code == 200 and message in response.content
    assert not SponsorOrder.objects.exists()


def book(buyer, monday, creative):  # noqa: F811
    draft = services.save_draft(Product.NEWSLETTER, buyer, monday, creative)
    return services.checkout_draft(draft, buyer)


def test_unpaid_checkouts_are_capped(selling, buyer, stripe_calls):  # noqa: F811
    monday = services.week_calendar(Product.NEWSLETTER)[0]["monday"]
    creative = {"headline": "x", "body": "y", "link_url": "https://x.example"}
    for _ in range(services.MAX_OPEN_CHECKOUTS):
        book(buyer, monday, creative)
    with pytest.raises(services.SponsorError, match="unfinished"):
        book(buyer, monday, creative)


# --- deciding ----------------------------------------------------------------


def next_monday(weeks=1):
    return services.week_of(timezone.localdate())[0] + timedelta(weeks=weeks)


def test_one_sponsor_per_issue_is_enforced_at_approval(selling, buyer, moderator, stripe_calls):  # noqa: F811
    first, second = (
        make(Product.NEWSLETTER, buyer, monday=next_monday(), status=Status.AWAITING_REVIEW)
        for _ in range(2)
    )
    services.approve(first, moderator)
    with pytest.raises(services.SponsorError, match="already has all"):
        services.approve(second, moderator)
    assert [c for c in stripe_calls if c[0] == "capture"] == [("capture", "pi_1")]


def test_ads_can_share_a_week_up_to_the_limit(selling, buyer, moderator, stripe_calls):  # noqa: F811
    SponsorConfig.objects.update(ad_weekly_slots=2)
    orders = [
        make(Product.TIMELINE_AD, buyer, monday=next_monday(), status=Status.AWAITING_REVIEW)
        for _ in range(3)
    ]
    services.approve(orders[0], moderator)
    services.approve(orders[1], moderator)
    with pytest.raises(services.SponsorError):
        services.approve(orders[2], moderator)


def test_an_issue_already_sent_cannot_be_charged_for(selling, buyer, moderator, stripe_calls):  # noqa: F811
    order = make(Product.NEWSLETTER, buyer, monday=next_monday(), status=Status.AWAITING_REVIEW)
    DigestRun.objects.create(send_date=order.starts_on + timedelta(days=1))
    with pytest.raises(services.SponsorError, match="already gone out"):
        services.approve(order, moderator)
    assert not any(c[0] == "capture" for c in stripe_calls)


def test_a_moderator_can_stop_an_ad(
    reader, selling, buyer, moderator, event, django_capture_on_commit_callbacks  # noqa: F811
):
    ad = make(Product.TIMELINE_AD, buyer)
    assert b"Riverside Bikes" in reader.get(reverse("index")).content
    reader.force_login(moderator)
    reader.post(reverse("mod_sponsor_stop", args=[ad.pk]), {"note": ""})
    ad.refresh_from_db()
    assert ad.status == Status.APPROVED
    with django_capture_on_commit_callbacks(execute=True):
        reader.post(reverse("mod_sponsor_stop", args=[ad.pk]), {"note": "Shop has closed."})
    reader.logout()
    assert b"Riverside Bikes" not in reader.get(reverse("index")).content
    assert "Shop has closed." in mail.outbox[-1].body and mail.outbox[-1].to == [buyer.email]
    assert ModerationAction.objects.filter(action="sponsor_stopped", actor=moderator).exists()
    # And its link, wherever it was copied, no longer leads there.
    assert reader.get(reverse("sponsor_go", args=[ad.pk]))["Location"] == reverse("index")


def test_the_review_page_shows_what_would_run(client, selling, buyer, moderator):  # noqa: F811
    order = make(Product.TIMELINE_AD, buyer, monday=next_monday(), status=Status.AWAITING_REVIEW,
                 hold_expires_at=timezone.now() + timedelta(days=3))
    client.force_login(moderator)
    page = client.get(reverse("mod_sponsor", args=[order.pk])).content.decode()
    assert "Spring tune-ups." in page and order.image_url in page and order.link_url in page


# --- where they run ----------------------------------------------------------


@pytest.mark.parametrize("theme", ["classic", "river"])
def test_the_ad_runs_on_the_front_page_labelled(reader, selling, buyer, event, theme):  # noqa: F811
    SiteConfig.objects.update(theme=theme)
    ad = make(Product.TIMELINE_AD, buyer)
    page = reader.get(reverse("index")).content.decode()
    assert page.count("Riverside Bikes") == 1 and "Sponsored" in page
    assert reverse("sponsor_go", args=[ad.pk]) in page
    assert 'rel="sponsored nofollow noopener"' in page
    assert "Riverside" not in reader.get(reverse("index"), {"noncommercial": "1"}).content.decode()
    # Never alone on an empty page.
    assert "Riverside" not in reader.get(reverse("index"), {"q": "zzzz"}).content.decode()


def test_an_unreviewed_picture_is_not_public(client, selling, buyer, moderator, django_user_model):  # noqa: F811
    waiting = make(Product.TIMELINE_AD, buyer, status=Status.AWAITING_REVIEW)
    url = reverse("sponsor_image", args=[waiting.pk])
    assert client.get(url).status_code == 404
    client.force_login(django_user_model.objects.create_user("x", "x@example.com", "pw"))
    assert client.get(url).status_code == 404
    for who in (buyer, moderator):
        client.force_login(who)
        response = client.get(url)
        assert response.status_code == 200 and "private" in response["Cache-Control"]
    client.logout()
    SponsorOrder.objects.update(status=Status.APPROVED)
    response = client.get(url)
    assert response.content == b"webp" and "public" in response["Cache-Control"]
    assert client.get(url, headers={"If-None-Match": response["ETag"]}).status_code == 304


def test_the_email_carries_its_sponsor(selling, buyer, event):  # noqa: F811
    order = make(Product.NEWSLETTER, buyer)
    digest = content.render_for(Subscriber(email="a@example.com"))
    link = f"{reverse('sponsor_go', args=[order.pk])}?via=email"
    for part in (digest.text, digest.html):
        assert "Riverside Bikes" in part and "Spring tune-ups." in part and link in part
    assert "SPONSORED" in digest.text and "Sponsored" in digest.html
    # A sponsor is not one of the week's events.
    assert digest.event_count == 1


def test_a_run_finished_on_monday_keeps_its_own_sponsor(selling, buyer, event):  # noqa: F811
    monday = services.week_of(timezone.localdate())[0]
    make(Product.NEWSLETTER, buyer, monday=monday)
    sunday, now = monday - timedelta(days=1), timezone.now()
    assert content.base_listing(content.default_filter(), now)["sponsor"]
    assert content.base_listing(content.default_filter(), now, sunday)["sponsor"] is None


# --- counting ----------------------------------------------------------------


def test_views_count_page_loads_by_readers(reader, selling, running, buyer, moderator):  # noqa: F811
    # An ad sits among the listings, so there has to be one besides the
    # promoted event, which is pinned above them.
    other = Event.objects.create(title="Open Mic", status=Event.Status.PUBLISHED)
    Occurrence.objects.create(event=other, start=timezone.now() + timedelta(days=3))
    ad = make(Product.TIMELINE_AD, buyer)
    home = reverse("index")
    reader.get(home)
    reader.get(home)
    assert stat(ad).views == stat(running).views == 2
    # None of these is a reader looking at the page again.
    reader.get(home, headers={"HX-Request": "true"})
    reader.get(home, headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"})
    reader.get(home, headers={"User-Agent": ""})
    reader.get(home, headers={"Sec-Purpose": "prefetch"})
    for insider in (buyer, moderator):
        reader.force_login(insider)
        reader.get(home)
    assert stat(ad).views == stat(running).views == 2


def test_clicks_are_counted_once_and_forwarded(reader, selling, running, buyer):  # noqa: F811
    ad = make(Product.TIMELINE_AD, buyer)
    url = reverse("sponsor_go", args=[ad.pk])
    for _ in range(3):
        assert reader.get(url)["Location"] == ad.link_url
    assert stat(ad).clicks == 1
    promoted = reader.get(reverse("sponsor_go", args=[running.pk]) + "?via=email&next=https://evil.example")
    assert promoted["Location"] == reverse("event_detail", args=[running.event.slug])
    assert stat(running, "email").clicks == 1 and stat(running) is None
    reader.get(url, headers={"User-Agent": "Slackbot-LinkExpanding 1.0"})
    assert stat(ad).clicks == 1


def test_the_promoted_card_links_through_the_counter(reader, running):  # noqa: F811
    for theme in ("classic", "river"):
        SiteConfig.objects.update(theme=theme)
        assert reverse("sponsor_go", args=[running.pk]) in reader.get(reverse("index")).content.decode()


def test_an_unapproved_link_goes_nowhere(reader, selling, buyer):  # noqa: F811
    waiting = make(Product.TIMELINE_AD, buyer, status=Status.AWAITING_REVIEW)
    assert reader.get(reverse("sponsor_go", args=[waiting.pk]))["Location"] == reverse("index")
    assert stat(waiting) is None


def test_emails_sent_counts_only_what_went_out(selling, running, buyer, monkeypatch):  # noqa: F811
    sponsor = make(Product.NEWSLETTER, buyer)
    for n in range(3):
        Subscriber.objects.create(email=f"r{n}@example.com", confirmed_at=timezone.now())
    gone = Subscriber.objects.get(email="r2@example.com")
    run = DigestRun.objects.create(send_date=timezone.localdate())
    ids = [
        DigestDelivery.objects.create(run=run, subscriber=s, email=s.email).pk
        for s in Subscriber.objects.all()
    ]
    gone.deactivate()
    sending.send_batch(run.pk, ids)
    sending.send_batch(run.pk, ids)
    assert results.emails_sent(sponsor) == results.emails_sent(running) == 2
    found = results.for_orders([sponsor, running])
    assert found[sponsor.pk].emails == found[running.pk].emails == 2


# --- what the sponsor sees ---------------------------------------------------


def test_results_are_there_at_any_time_and_only_for_their_owner(
    reader, selling, running, buyer, django_user_model  # noqa: F811
):
    ad = make(Product.TIMELINE_AD, buyer)
    SponsorStat.objects.create(order=ad, day=ad.starts_on, surface="site", views=1204, clicks=31)
    SponsorStat.objects.create(order=running, day=running.starts_on, surface="site", views=300, clicks=7)
    reader.force_login(buyer)
    page = reader.get(reverse("sponsor_order", args=[ad.pk])).content.decode()
    assert "Results so far" in page and "1204" in page and "31" in page
    summary = reader.get(reverse("sponsor_orders"))
    assert summary.context["total"].views == 1504
    assert summary.context["total"].clicks == 38
    text = summary.content.decode()
    assert "1504" in text and "1204" in text and "300" in text

    reader.force_login(django_user_model.objects.create_user("x", "x@example.com", "pw"))
    assert reader.get(reverse("sponsor_order", args=[ad.pk])).status_code == 404
    assert reader.get(reverse("sponsor_orders")).context["orders"] == []


def test_quiet_days_are_zeros_and_stars_are_counted(running, buyer):  # noqa: F811
    from events.services import toggle_interest

    toggle_interest(running.event, fingerprint="f" * 64)
    SponsorOrder.objects.update(starts_on=timezone.localdate() - timedelta(days=3))
    running.refresh_from_db()
    found = results.for_order(running)
    assert [r["views"] for r in found.days] == [0, 0, 0, 0]
    assert found.interested == 1
    assert found.rate is None


def at(hour):
    return timezone.make_aware(datetime.combine(timezone.localdate(), time(hour)))


def test_the_summary_is_mailed_once_when_the_run_ends(
    selling, buyer, django_capture_on_commit_callbacks  # noqa: F811
):
    ad = make(Product.TIMELINE_AD, buyer, monday=next_monday(-2))
    SponsorStat.objects.create(order=ad, day=ad.starts_on, surface="site", views=88, clicks=5)
    with django_capture_on_commit_callbacks(execute=True):
        services.housekeeping(at(3))
        assert services.housekeeping(at(10))["reported"] == 1
        assert services.housekeeping(at(11))["reported"] == 0
    [message] = mail.outbox
    assert message.to == [buyer.email]
    assert "shown on the site: 88" in message.body and "Clicks: 5" in message.body
    assert reverse("sponsor_order", args=[ad.pk]) in message.body


def test_a_paid_issue_that_never_went_out_is_raised_with_moderators(
    selling, buyer, moderator, django_capture_on_commit_callbacks  # noqa: F811
):
    make(Product.NEWSLETTER, buyer, monday=next_monday(-2))
    with django_capture_on_commit_callbacks(execute=True):
        services.housekeeping(at(10))
    [message] = mail.outbox
    assert message.to == [moderator.email] and "never sent" in message.subject


def test_the_upgrade_mails_no_past_buyer(selling, running, buyer):  # noqa: F811
    old = make(Product.TIMELINE_AD, buyer, monday=next_monday(-2))
    importlib.import_module("sponsors.migrations.0006_mark_already_run").mark(apps, None)
    for order in (old, running):
        order.refresh_from_db()
    assert old.results_sent_at and not running.results_sent_at
    assert running.measured_from == timezone.localdate()
    assert services.housekeeping(at(10))["reported"] == 0


def test_pictures_of_ads_that_never_ran_are_dropped(selling, buyer):  # noqa: F811
    kept = make(Product.TIMELINE_AD, buyer)
    dropped = make(Product.TIMELINE_AD, buyer, status=Status.REJECTED)
    SponsorOrder.objects.filter(pk=dropped.pk).update(updated_at=timezone.now() - timedelta(days=31))
    services.housekeeping()
    assert list(SponsorImage.objects.values_list("order_id", flat=True)) == [kept.pk]


# --- terms -------------------------------------------------------------------


def test_terms_are_readable_and_replaceable(client, config):  # noqa: F811
    from content.models import Page

    assert b"Sponsor terms" in client.get(reverse("sponsor_terms")).content
    page = Page.objects.create(title="Our terms", body="x", is_published=False)
    SponsorConfig.objects.update(terms_page=page)
    assert client.get(reverse("sponsor_terms")).status_code == 200
    Page.objects.update(is_published=True)
    assert client.get(reverse("sponsor_terms"))["Location"] == page.get_absolute_url()
