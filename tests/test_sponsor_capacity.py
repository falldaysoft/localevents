"""Nobody buys up the calendar, and moderators can see it filling."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from sponsors import services
from sponsors.models import SponsorOrder

from .test_sponsor_weekly import (  # noqa: F401  (fixtures)
    buyer, config, event, form_data, make, moderator, selling, stripe_calls,
)

Status = SponsorOrder.Status
Product = SponsorOrder.Product


def weeks(product):
    return [w["monday"] for w in services.week_calendar(product)]


def test_two_at_a_time_and_then_the_page_says_when(client, selling, buyer, stripe_calls):  # noqa: F811
    mondays = weeks(Product.NEWSLETTER)
    client.force_login(buyer)
    page = reverse("sponsor_newsletter")
    client.post(page, form_data(Product.NEWSLETTER))
    draft = SponsorOrder.objects.get()

    make(Product.NEWSLETTER, buyer, monday=mondays[1])
    assert client.get(page, follow=True).context["limit"] == ""
    make(Product.NEWSLETTER, buyer, monday=mondays[2], status=Status.AWAITING_REVIEW)

    body = client.get(page, follow=True).content.decode()
    first_ends = mondays[1] + timedelta(days=6)
    assert "You have 2 weekly emails booked" in body
    assert f"after {first_ends:%-d %B}" in body
    assert "See how it looks" not in body
    # The draft written before the limit was reached does not get round it.
    with pytest.raises(services.SponsorError, match="You have 2"):
        services.checkout_draft(draft, buyer)
    assert not stripe_calls


def test_each_kind_and_each_advertiser_is_counted_apart(selling, buyer, moderator):  # noqa: F811
    for monday in weeks(Product.NEWSLETTER)[:2]:
        make(Product.NEWSLETTER, buyer, monday=monday)
    assert services.at_limit(buyer, Product.NEWSLETTER)
    assert not services.at_limit(buyer, Product.TIMELINE_AD)
    assert not services.at_limit(moderator, Product.NEWSLETTER)


@pytest.mark.parametrize("status", [Status.REJECTED, Status.WITHDRAWN, Status.STOPPED, Status.CHECKOUT])
def test_one_that_is_not_booked_does_not_count(selling, buyer, status):  # noqa: F811
    for monday in weeks(Product.NEWSLETTER)[:2]:
        make(Product.NEWSLETTER, buyer, monday=monday, status=status)
    assert not services.at_limit(buyer, Product.NEWSLETTER)


def test_one_that_has_run_makes_room(selling, buyer):  # noqa: F811
    make(Product.NEWSLETTER, buyer, monday=timezone.localdate() - timedelta(weeks=2))
    make(Product.NEWSLETTER, buyer, monday=weeks(Product.NEWSLETTER)[1])
    assert not services.at_limit(buyer, Product.NEWSLETTER)


def test_promotions_have_the_limit_too(client, selling, buyer, event):  # noqa: F811
    today = timezone.localdate()
    for _ in range(2):
        SponsorOrder.objects.create(
            product=Product.PROMOTE_EVENT, buyer=buyer, status=Status.APPROVED,
            starts_on=today, ends_on=today, amount=25, currency="cad",
        )
    client.force_login(buyer)
    url = reverse("sponsor_promote", args=[event.slug])
    assert "You have 2 event promotions booked" in client.get(url).content.decode()
    with pytest.raises(services.SponsorError, match="You have 2"):
        services.start_promotion(event, buyer, today + timedelta(days=1))


def test_the_number_is_a_setting(selling, buyer):  # noqa: F811
    make(Product.NEWSLETTER, buyer, monday=weeks(Product.NEWSLETTER)[0])
    selling.max_bookings = 1
    selling.save()
    assert "You have 1 weekly email booked" in services.at_limit(buyer, Product.NEWSLETTER)


def test_the_warning_comes_past_half_not_at_it(client, selling, buyer, django_user_model):  # noqa: F811
    from django.contrib.auth.models import Group

    selling.weeks_ahead = 4
    selling.save()
    helper = django_user_model.objects.create_user("helper", "h@example.com", "pw")
    helper.groups.add(Group.objects.get(name="Moderators"))
    client.force_login(helper)  # Any moderator, not only an administrator.
    mondays = weeks(Product.NEWSLETTER)

    def email():
        page = client.get(reverse("mod_sponsors"))
        row = next(r for r in page.context["occupancy"] if r["product"] == Product.NEWSLETTER)
        return row, page.content.decode()

    make(Product.NEWSLETTER, buyer, monday=mondays[0])
    make(Product.NEWSLETTER, buyer, monday=mondays[1])
    row, body = email()
    assert (row["booked"], row["total"], row["percent"], row["busy"]) == (2, 4, 50, False)
    assert "Over half booked" not in body

    third = make(Product.NEWSLETTER, buyer, monday=mondays[2])
    SponsorOrder.objects.filter(pk=third.pk).update(amount=0)
    row, body = email()
    assert (row["booked"], row["percent"], row["free"], row["busy"]) == (3, 75, 1, True)
    assert "Over half booked" in body and "change it" not in body


def test_promotions_are_measured_by_the_day(selling, buyer, event):  # noqa: F811
    selling.weeks_ahead, selling.promote_daily_slots = 1, 2
    selling.save()
    today = timezone.localdate()
    SponsorOrder.objects.create(
        product=Product.PROMOTE_EVENT, buyer=buyer, event=event, status=Status.APPROVED,
        starts_on=today - timedelta(days=3), ends_on=today + timedelta(days=6),
        amount=25, currency="cad",
    )
    row = services.occupancy()[0]
    assert (row["booked"], row["total"], row["percent"]) == (7, 14, 50)


def test_only_what_is_on_sale_is_shown(client, selling, moderator):  # noqa: F811
    selling.ad_enabled = False
    selling.save()
    assert [r["product"] for r in services.occupancy()] == [Product.PROMOTE_EVENT, Product.NEWSLETTER]
    selling.enabled = False
    selling.save()
    client.force_login(moderator)
    assert b'id="occupancy"' not in client.get(reverse("mod_sponsors")).content
