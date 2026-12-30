"""Putting an ad right while it waits for review, without touching the money."""

import pytest
from django.urls import reverse

from sponsors import services
from sponsors.models import SponsorImage, SponsorOrder
from submissions.models import ModerationAction

from .test_sponsor_weekly import (  # noqa: F401  (fixtures)
    buyer, config, event, held_order, make, moderator, picture, selling, stripe_calls,
)

Status = SponsorOrder.Status
Product = SponsorOrder.Product

WORDS = {
    "headline": "Riverside Bicycles", "body": "Spring tune-ups.",
    "link_url": "https://www.bikes.example/tune-up",
}


@pytest.fixture
def waiting(selling, buyer):  # noqa: F811
    monday = next(
        w["monday"] for w in services.week_calendar(Product.TIMELINE_AD) if not w["full"]
    )
    return make(Product.TIMELINE_AD, buyer, monday=monday, status=Status.AWAITING_REVIEW)


def edit_url(order):
    return reverse("sponsor_draft_edit", args=[order.pk])


def test_the_buyer_fixes_a_typo_and_nothing_else_moves(client, waiting, buyer, stripe_calls):  # noqa: F811
    client.force_login(buyer)
    assert edit_url(waiting) in client.get(reverse("sponsor_order", args=[waiting.pk])).content.decode()
    page = client.get(edit_url(waiting))
    assert "week" not in page.context["form"].fields
    assert b"Save changes" in page.content

    waiting.refresh_from_db()
    before = (waiting.starts_on, waiting.amount, waiting.stripe_payment_intent_id)
    response = client.post(edit_url(waiting), WORDS | {"week": "2001-01-01"})
    assert response.url == reverse("sponsor_order", args=[waiting.pk])
    waiting.refresh_from_db()
    assert waiting.headline == "Riverside Bicycles"
    assert waiting.status == Status.AWAITING_REVIEW
    assert (waiting.starts_on, waiting.amount, waiting.stripe_payment_intent_id) == before
    assert waiting.image.checksum == "abc"
    assert not stripe_calls
    action = ModerationAction.objects.get(action="sponsor_revised")
    assert action.actor == buyer and "headline" in action.detail


def test_the_picture_can_be_swapped(client, waiting, buyer):  # noqa: F811
    client.force_login(buyer)
    client.post(edit_url(waiting), WORDS | {"image": picture()})
    assert SponsorImage.objects.get(order=waiting).checksum != "abc"


def test_a_moderator_can_fix_it_too(client, waiting, moderator):  # noqa: F811
    client.force_login(moderator)
    review = reverse("mod_sponsor", args=[waiting.pk])
    assert edit_url(waiting) in client.get(review).content.decode()
    assert client.post(edit_url(waiting), WORDS).url == review
    waiting.refresh_from_db()
    assert waiting.headline == "Riverside Bicycles"


def test_nobody_else_can(client, waiting, django_user_model):
    client.force_login(django_user_model.objects.create_user(username="x", email="x@example.com"))
    assert client.post(edit_url(waiting), WORDS).status_code == 404


@pytest.mark.parametrize("status", [Status.PROCESSING, Status.APPROVED, Status.REJECTED])
def test_not_once_it_is_decided(client, waiting, buyer, status):  # noqa: F811
    SponsorOrder.objects.filter(pk=waiting.pk).update(status=status)
    client.force_login(buyer)
    client.post(edit_url(waiting), WORDS)
    waiting.refresh_from_db()
    assert waiting.headline == "Riverside Bikes"
    with pytest.raises(services.SponsorError):
        services.revise(waiting, buyer, WORDS)


@pytest.mark.parametrize("swap", [WORDS, {"image": True}])
def test_only_the_version_that_was_read_can_be_approved(
    client, waiting, buyer, moderator, stripe_calls, swap  # noqa: F811
):
    client.force_login(moderator)
    review = client.get(reverse("mod_sponsor", args=[waiting.pk])).content.decode()
    seen = waiting.content_key
    assert f'name="seen" value="{seen}"' in review

    if "image" in swap:
        SponsorImage.objects.filter(order=waiting).update(checksum="other")
    else:
        services.revise(waiting, buyer, swap)
    approve = reverse("mod_sponsor_approve", args=[waiting.pk])
    page = client.post(approve, {"seen": seen}, follow=True)
    assert b"changed after you opened it" in page.content
    client.post(approve)  # A page from before this check existed.
    waiting.refresh_from_db()
    assert waiting.status == Status.AWAITING_REVIEW
    assert not stripe_calls

    client.post(approve, {"seen": waiting.content_key})
    waiting.refresh_from_db()
    assert waiting.status == Status.APPROVED
