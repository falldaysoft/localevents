"""Giving placements away, inviting advertisers in, and the first-time path.

What must hold: a free order never touches Stripe, a code cannot be used more
than it allows, and nobody is charged more than the page said.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from digest.content import base_listing, default_filter
from events.models import Event, Occurrence
from moderation.tasks import email_submitter
from sponsors import payments, pricing, services
from sponsors.models import SponsorCode, SponsorConfig, SponsorOrder, SponsorStat
from sponsors.templatetags.sponsor_money import money
from submissions.models import Submission

from .test_sponsor_preview import AGREE, draft  # noqa: F401
from .test_sponsor_weekly import (  # noqa: F401  (fixtures)
    Product, Status, buyer, config, event, fresh_cache, make, moderator, reader,
    selling, stripe_calls,
)


@pytest.fixture
def no_stripe(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("Stripe was called for a free order")
    for name in ("create_checkout", "capture", "release", "read_intent_status", "expire_checkout"):
        monkeypatch.setattr(payments, name, refuse)


def promote(client, event):  # noqa: F811
    return client.post(
        reverse("sponsor_promote", args=[event.slug]),
        {"starts_on": timezone.localdate().isoformat(), **AGREE},
    )


# --- codes -------------------------------------------------------------------


def test_an_invitation_link_books_an_ad_with_no_card(
    reader, draft, moderator, no_stripe, django_capture_on_commit_callbacks,  # noqa: F811
):
    code = SponsorCode.objects.create(note="Corner Bakery")
    order = draft(Product.TIMELINE_AD)
    page = reader.get(reverse("sponsor_info"), {"code": code.code.lower()}).content.decode()
    assert "on us" in page and "Free" in page
    preview = reverse("sponsor_preview", args=[order.pk])
    page = reader.get(preview).content.decode()
    assert "Send it in" in page and "card will be charged" not in page
    with django_capture_on_commit_callbacks(execute=True):
        response = reader.post(preview, AGREE)
    assert response["Location"] == reverse("sponsor_order", args=[order.pk])
    order.refresh_from_db()
    assert (order.status, order.amount, order.code) == (Status.AWAITING_REVIEW, 0, code)
    assert order.list_price == Decimal("40.00") and order.hold_expires_at is None
    assert len(mail.outbox) == 2 and not any("charged" in m.body for m in mail.outbox)
    assert b"when it&#x27;s approved" in reader.get(response["Location"]).content or \
        b"when it's approved" in reader.get(response["Location"]).content
    # Seen in the queue, and decided, with no hold and nothing to capture.
    reader.force_login(moderator)
    assert b"Riverside" in reader.get(reverse("mod_sponsors")).content
    page = reader.get(reverse("mod_sponsor", args=[order.pk])).content.decode()
    assert "Approve and charge" not in page and "Corner Bakery" in page
    assert services.approve(order, moderator).status == Status.APPROVED


def test_a_free_order_can_be_rejected_withdrawn_or_left(buyer, moderator, no_stripe):  # noqa: F811
    def free(**extra):
        order = make(Product.TIMELINE_AD, buyer, status=Status.AWAITING_REVIEW, **extra)
        SponsorOrder.objects.filter(pk=order.pk).update(amount=0, stripe_payment_intent_id="")
        order.refresh_from_db()
        return order

    assert services.reject(free(), moderator, "Not a fit").status == Status.REJECTED
    assert services.withdraw(free(), buyer).status == Status.WITHDRAWN
    waiting = free()
    services.housekeeping()
    waiting.refresh_from_db()
    assert waiting.status == Status.AWAITING_REVIEW
    services.housekeeping(timezone.now() + timedelta(days=8))
    waiting.refresh_from_db()
    assert waiting.status == Status.LAPSED
    # Interrupted between the claim and the finish.
    stuck = free()
    SponsorOrder.objects.filter(pk=stuck.pk).update(
        status=Status.PROCESSING, pending_status=Status.APPROVED,
        updated_at=timezone.now() - timedelta(hours=1),
    )
    services.housekeeping()
    stuck.refresh_from_db()
    assert stuck.status == Status.APPROVED


def test_a_discount_is_what_the_card_is_held_for(client, config, event, buyer, stripe_calls):  # noqa: F811
    SponsorCode.objects.create(code="half", percent_off=50)
    client.force_login(buyer)
    client.post(reverse("sponsor_code"), {"code": " Half "})
    page = client.get(reverse("sponsor_promote", args=[event.slug])).content.decode()
    assert "$12.50" in page and "$25" in page
    assert promote(client, event).status_code == 303
    order = SponsorOrder.objects.get()
    assert (order.amount, order.list_price, order.status) == (
        Decimal("12.50"), Decimal("25.00"), Status.CHECKOUT)


def test_a_code_that_ran_out_never_becomes_a_full_charge(client, config, event, buyer, stripe_calls):  # noqa: F811
    code = SponsorCode.objects.create(percent_off=50)
    client.force_login(buyer)
    client.post(reverse("sponsor_code"), {"code": code.code})
    SponsorCode.objects.update(is_active=False)
    response = promote(client, event)
    assert response.status_code == 200 and b"That code has ended" in response.content
    assert not SponsorOrder.objects.exists() and not stripe_calls
    assert b"$25" in client.get(reverse("sponsor_promote", args=[event.slug])).content


def test_uses_are_limited_and_given_back(config, buyer, django_user_model):  # noqa: F811
    code = SponsorCode.objects.create(max_uses=3, uses_per_person=2)
    other = django_user_model.objects.create_user("o", "o@example.com", "pw")
    def problem(who):
        return pricing.problem_with(code, Product.TIMELINE_AD, who)
    first = make(Product.TIMELINE_AD, buyer, code=code)
    assert problem(buyer) == ""
    make(Product.TIMELINE_AD, buyer, code=code)
    assert "already used" in problem(buyer) and problem(other) == ""
    make(Product.TIMELINE_AD, other, code=code)
    assert "fully used" in problem(other)
    SponsorOrder.objects.filter(pk=first.pk).update(status=Status.WITHDRAWN)
    assert problem(buyer) == "" and problem(other) == ""


def test_a_code_can_be_for_one_thing_and_for_a_while(config, buyer):  # noqa: F811
    code = SponsorCode.objects.create(product=Product.NEWSLETTER)
    assert "something else" in pricing.problem_with(code, Product.TIMELINE_AD, buyer)
    assert pricing.problem_with(code, Product.NEWSLETTER, buyer) == ""
    code.expires_on = timezone.localdate() - timedelta(days=1)
    assert "ended" in pricing.problem_with(code, Product.NEWSLETTER, buyer)


def test_codes_cannot_be_guessed_forever(client, config):  # noqa: F811
    real = SponsorCode.objects.create()
    url = reverse("sponsor_code")
    for _ in range(20):
        client.post(url, {"code": "WRONG"})
    client.post(url, {"code": real.code})
    assert "sponsor_code" not in client.session
    assert client.post(url, {"code": "", "next": "https://evil.example/"})["Location"] == reverse("sponsor_info")


def test_change_too_small_to_charge_is_free():
    assert pricing.discounted(Decimal("5.00"), 90) == 0
    assert pricing.discounted(Decimal("40.00"), 25) == Decimal("30.00")


# --- free for everyone -------------------------------------------------------


def test_a_price_of_zero_is_free_but_one_each_at_a_time(client, config, event, buyer, no_stripe):  # noqa: F811
    SponsorConfig.objects.update(promote_price=0)
    second = Event.objects.create(title="Second", status=Event.Status.PUBLISHED, submitted_by=buyer)
    Occurrence.objects.create(event=second, start=timezone.now() + timedelta(days=3))
    client.force_login(buyer)
    assert promote(client, event).status_code == 303
    assert SponsorOrder.objects.get().status == Status.AWAITING_REVIEW
    response = promote(client, second)
    assert b"already have a free one" in response.content
    assert SponsorOrder.objects.count() == 1


# --- empty spots -------------------------------------------------------------


@pytest.mark.parametrize("theme", ["classic", "river"])
def test_an_empty_spot_invites_and_a_booked_one_does_not(reader, selling, event, buyer, theme):  # noqa: F811
    from core.models import SiteConfig

    SiteConfig.objects.update(theme=theme)
    home = reverse("index")
    page = reader.get(home).content.decode()
    assert page.count("Your business here, $40 a week") == 1 and "Sponsored" not in page
    assert not SponsorStat.objects.exists()
    # Never in the way of someone looking for something.
    for query in ({"q": "Harvest"}, {"noncommercial": "1"}, {"when": "week"}):
        assert "Your business here" not in reader.get(home, query).content.decode()
    SponsorConfig.objects.update(ad_price=0)
    assert "Your business here, free for now" in reader.get(home).content.decode()
    make(Product.TIMELINE_AD, buyer)
    page = reader.get(home).content.decode()
    assert "Riverside Bikes" in page and "Your business here" not in page


def test_nothing_is_advertised_that_is_not_for_sale(reader, config, event):  # noqa: F811
    assert b"Your business here" not in reader.get(reverse("index")).content
    SponsorConfig.objects.update(ad_enabled=True, house_ads=False)
    assert b"Your business here" not in reader.get(reverse("index")).content


def test_the_email_invites_only_when_it_has_no_sponsor(selling, event, buyer):  # noqa: F811
    from digest import content
    from digest.models import Subscriber

    def body():
        base = base_listing(default_filter(), timezone.now())
        email = content.render_for(Subscriber(), base=base, unsubscribe_url="https://x.example/u")
        return email.html + email.text
    assert body().count("Your business could be in this email") == 2
    make(Product.NEWSLETTER, buyer)
    assert "Your business could be" not in body()


# --- the first-time path -----------------------------------------------------


def test_picking_an_event(client, config, event, buyer, django_user_model):  # noqa: F811
    url = reverse("sponsor_pick_event")
    client.force_login(buyer)
    assert client.get(url)["Location"] == reverse("sponsor_promote", args=[event.slug])
    second = Event.objects.create(title="Second", status=Event.Status.PUBLISHED, submitted_by=buyer)
    Occurrence.objects.create(event=second, start=timezone.now() + timedelta(days=3))
    over = Event.objects.create(title="Over", status=Event.Status.PUBLISHED, submitted_by=buyer)
    Occurrence.objects.create(event=over, start=timezone.now() - timedelta(days=3))
    page = client.get(url).content.decode()
    assert page.index("Second") < page.index("Harvest Supper") and "Over" not in page
    client.force_login(django_user_model.objects.create_user("n", "n@example.com", "pw"))
    assert reverse("submit") in client.get(url).content.decode()


def test_the_next_free_week_is_already_chosen(reader, selling, buyer):  # noqa: F811
    weeks = services.week_calendar(Product.TIMELINE_AD)
    make(Product.TIMELINE_AD, buyer, monday=weeks[0]["monday"])
    reader.force_login(buyer)
    page = reader.get(reverse("sponsor_ad")).content.decode()
    assert f'value="{weeks[0]["monday"]}" disabled' in page
    assert f'value="{weeks[1]["monday"]}" selected' in page


def test_payment_needs_the_terms_agreed(reader, draft, stripe_calls):  # noqa: F811
    order = draft(Product.NEWSLETTER)
    reader.post(reverse("sponsor_preview", args=[order.pk]))
    order.refresh_from_db()
    assert order.status == Status.DRAFT and not stripe_calls


def test_an_approved_listing_is_offered_a_promotion(client, config, event, buyer, moderator):  # noqa: F811
    submission = Submission.objects.create(
        submitted_by=buyer, event=event, status=Submission.Status.APPROVED)
    email_submitter.call(submission.pk, "approved")
    assert "for $25" in mail.outbox[-1].body and "/sponsor/promote/" in mail.outbox[-1].body
    client.force_login(buyer)
    assert b"Promote it" in client.get(reverse("my_events")).content
    SponsorConfig.objects.update(enabled=False)
    email_submitter.call(submission.pk, "approved")
    assert "/sponsor/" not in mail.outbox[-1].body
    assert b"Promote it" not in client.get(reverse("my_events")).content


@pytest.mark.parametrize("amount,currency,shown", [
    ("40.00", "cad", "$40"), ("12.50", "usd", "$12.50"), ("1200", "eur", "€1,200"), ("40", "sek", "40 SEK"),
])
def test_prices_read_the_way_people_say_them(amount, currency, shown):
    assert money(Decimal(amount), currency) == shown


def test_the_admin_makes_a_link_to_send(client, moderator, config):  # noqa: F811
    client.force_login(moderator)
    code = SponsorCode.objects.create(code="first week")
    page = client.get(reverse("admin:sponsors_sponsorcode_change", args=[code.pk])).content.decode()
    assert "/sponsor/?code=FIRSTWEEK" in page
    assert client.get(reverse("admin:sponsors_sponsorcode_changelist")).status_code == 200
    assert client.get(reverse("admin:sponsors_sponsorcode_add")).status_code == 200


def test_thousands_are_written_with_a_comma():
    """Django's Canadian English groups them with a space: "1 100"."""
    from django.template.loader import render_to_string

    figures = {"views": 1100, "emails": 2300, "clicks": 1400}
    pages = [
        render_to_string("sponsors/_estimate.html", {"estimate": figures}),
        render_to_string("sponsors/_figures.html", {"figures": figures, "product": "promote_event"}),
        render_to_string("sponsors/info.html", {"front_page_week": 1100, "config": SponsorConfig(promote_max_days=14)}),
    ]
    for page in pages:
        assert "1,100" in page
        assert "1\xa0100" not in page
