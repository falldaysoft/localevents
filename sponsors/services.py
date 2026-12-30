"""Sponsorship decisions, kept out of the views like moderation's are.

The order row, the money and the mail must move together: a view that
captured the payment and forgot to record it, or recorded a rejection and
left the hold on the buyer's card, would look fine in review. Every state
change goes through here, and mail is queued with `transaction.on_commit` so
a decision that rolls back never tells anyone anything.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

import stripe
from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.db.models import OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfig
from events.models import Event, Occurrence, occurrence_overlaps
from submissions.models import ModerationAction

from . import payments, pricing
from .errors import SponsorError
from .models import HOLD_WARNING, SponsorConfig, SponsorImage, SponsorOrder

logger = logging.getLogger("sponsors")

Status = SponsorOrder.Status


class AlreadyCharged(SponsorError):
    """A release was asked for, and Stripe had already taken the money."""


class OutcomeUnknown(SponsorError):
    """Stripe was asked and did not answer, and cannot be asked what happened.

    The claim is left in place rather than undone: the call may have landed,
    and the webhook or housekeeping finishes the order with the moderator and
    the note intact once Stripe can say. Undoing it lost both, and a cancel
    that had landed then came back as "lapsed" with an apology for not
    deciding in time.
    """


# Everything a call into `payments` can raise that means "Stripe did not do
# it": a refusal, an outage, or no readable key to ask with.
STRIPE_FAILURES = (stripe.StripeError, payments.NotConfigured)


def _definite(exc):
    """A refusal, as opposed to silence: Stripe answered and did nothing."""
    return isinstance(exc, (
        stripe.InvalidRequestError, stripe.CardError, stripe.AuthenticationError,
        stripe.PermissionError, payments.NotConfigured,
    ))


def _stripe_said(exc):
    if isinstance(exc, payments.NotConfigured):
        return (
            "no readable Stripe secret key is stored. Paste the key again in "
            "the sponsorship settings."
        )
    return getattr(exc, "user_message", None) or str(exc)


APPROVE_PERMISSION = "sponsors.approve_sponsororder"


# ---------------------------------------------------------------------------
# What is for sale
# ---------------------------------------------------------------------------


def promotable(event):
    """Only listings already on the site can be promoted.

    Payment buys placement, never admission: the listing has passed review on
    its own merits before anyone can pay to move it up.
    """
    return event.status == Event.Status.PUBLISHED


def buyer_relation(event, user):
    """How `user` is tied to `event`, in words, or "" for not at all."""
    if event is None or not getattr(user, "is_authenticated", False):
        return ""
    if event.submitted_by_id == user.pk:
        return "listed this event"
    if event.organizer_id and event.organizer.owner_id == user.pk:
        return "runs its organiser"
    return ""


def may_promote(event, user):
    """Only the person who listed an event, or whoever runs its organiser.

    Anyone else paying to push a listing up — a rival hall, a prankster, a
    well-meaning fan — puts the editor in the position of approving a
    placement the event's own people never asked for.
    """
    # On trial nobody else sees it, so a moderator can use any event.
    return bool(buyer_relation(event, user)) or SponsorConfig.load_for(user).trial


NOT_YOURS = (
    "Only the person who listed it, or the account that runs its organiser, "
    "can promote an event. Is that you, under another account?"
)


def promotable_events(user, now=None):
    """The events `user` could promote today, soonest first."""
    if not getattr(user, "is_authenticated", False):
        return Event.objects.none()
    coming = Occurrence.objects.filter(
        occurrence_overlaps(now or timezone.now()), event=OuterRef("pk"), is_cancelled=False
    ).order_by("start")
    events = Event.objects.published()
    if not SponsorConfig.load_for(user).trial:
        events = events.filter(Q(submitted_by=user) | Q(organizer__owner=user))
    return (
        events
        .annotate(next_day=Subquery(coming.values("start")[:1]))
        .filter(next_day__isnull=False)
        .order_by("next_day")
        .distinct()
    )


def promote_offer(event, user):
    """The price to mention to someone whose event was just listed, or None."""
    config = SponsorConfig.load()
    if (
        not config.on_sale or event is None or user.is_moderator
        or not promotable(event) or not may_promote(event, user)
        or last_upcoming_day(event) is None
    ):
        return None
    return pricing.quote(Product.PROMOTE_EVENT, config, user)


def last_upcoming_day(event, now=None):
    """The last day the event is on: the latest *end*, not the latest start.

    Occurrences come in start order, so the last one can be a Saturday
    session inside a Friday-to-Sunday span.
    """
    days = [
        timezone.localtime(o.end or o.start).date()
        for o in event.upcoming_occurrences(now)
    ]
    return max(days, default=None)


def promote_window(event, starts_on, config=None, now=None):
    """(first, last) day of a promotion starting on `starts_on`.

    It runs for the configured number of days or until the event's last
    upcoming date, whichever comes first — promoting a concert for a week
    after it has happened would sell a buyer nothing.
    """
    config = config or SponsorConfig.load()
    today = timezone.localdate(now)
    if starts_on < today:
        raise SponsorError("The start date has already passed.")
    last_day = last_upcoming_day(event, now)
    if last_day is None:
        raise SponsorError("This event has no dates still to come.")
    if starts_on > last_day:
        raise SponsorError("That is after the event's last date.")
    ends_on = min(starts_on + timedelta(days=config.promote_max_days - 1), last_day)
    return starts_on, ends_on


def full_days(first, last, config=None, exclude=None, approved_only=False):
    """The days between `first` and `last` that have no promotion slot left."""
    config = config or SponsorConfig.load()
    orders = SponsorOrder.objects.filter(
        product=SponsorOrder.Product.PROMOTE_EVENT
    ).overlapping(first, last)
    orders = (
        orders.approved_or_approving() if approved_only
        else orders.holding_a_slot()
    )
    if exclude is not None:
        orders = orders.exclude(pk=exclude)
    spans = list(orders.values_list("starts_on", "ends_on"))
    full = []
    day = first
    while day <= last:
        taken = sum(1 for start, end in spans if start <= day <= end)
        if taken >= config.promote_daily_slots:
            full.append(day)
        day += timedelta(days=1)
    return full


def _same_event_booked(event, first, last, exclude=None, approved_only=False):
    """One placement per event per day: a second order for the same days
    would charge twice for one card and take a second slot from everyone."""
    orders = SponsorOrder.objects.filter(
        event=event, product=SponsorOrder.Product.PROMOTE_EVENT
    ).overlapping(first, last)
    orders = orders.approved_or_approving() if approved_only else orders.holding_a_slot()
    if exclude is not None:
        orders = orders.exclude(pk=exclude)
    return orders.exists()


def promoted_orders(now=None, trial=False):
    """{event id: order id} for approved promotions running today.

    The order id travels with the card so its views and clicks are counted
    against what was bought (see `sponsors.results`).
    """
    day = timezone.localdate(now)
    return dict(
        SponsorOrder.objects.running_on(day, trial)
        .filter(product=SponsorOrder.Product.PROMOTE_EVENT, event__isnull=False)
        .values_list("event_id", "pk")
    )


# ---------------------------------------------------------------------------
# The weekly products
#
# The email's sponsor spot and the front page ad are both sold by the week,
# Monday to Sunday. For the email that is a week rather than a sending date
# on purpose: the day it goes out is a setting, and moving it from Thursday
# to Friday must not leave a paid sponsor booked on a day nothing is sent.
# ---------------------------------------------------------------------------

Product = SponsorOrder.Product

# A booking has to leave an editor time to look at it before it would run.
LEAD_DAYS = 2
# Each carries an uploaded picture, and starting a checkout is free.
MAX_OPEN_CHECKOUTS = 5


def week_of(day):
    """(Monday, Sunday) of the week holding `day`."""
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def issue_date(monday):
    """The day that week's email is due out, as things are set now."""
    return monday + timedelta(days=SiteConfig.load().digest_weekday)


def _week_orders(product, monday, *, exclude=None, approved_only=False):
    orders = SponsorOrder.objects.filter(product=product, starts_on=monday)
    orders = orders.approved_or_approving() if approved_only else orders.holding_a_slot()
    return orders.exclude(pk=exclude) if exclude is not None else orders


def week_full(product, monday, config=None, **kwargs):
    config = config or SponsorConfig.load()
    return _week_orders(product, monday, **kwargs).count() >= config.weekly_slots(product)


def week_calendar(product, config=None, now=None):
    """The weeks a buyer can choose from, taken ones included.

    Taken weeks stay on the calendar, marked, because "the 14th is gone" is
    an answer and a missing row is a puzzle.
    """
    config = config or SponsorConfig.load()
    earliest = timezone.localdate(now) + timedelta(days=LEAD_DAYS)
    first, _ = week_of(timezone.localdate(now))
    weeks = []
    # One extra, because the current week is usually already out of reach.
    for index in range(config.weeks_ahead + 1):
        monday = first + timedelta(weeks=index)
        runs = issue_date(monday) if product == Product.NEWSLETTER else monday
        if runs < earliest:
            continue
        weeks.append({
            "monday": monday,
            "sunday": monday + timedelta(days=6),
            "issue_date": runs if product == Product.NEWSLETTER else None,
            "full": week_full(product, monday, config),
        })
    return weeks[: config.weeks_ahead]


# Past this share of the calendar, moderators are nudged to look at the price.
BUSY_ABOVE = 50


def occupancy(config=None, now=None):
    """How much of what is on sale is taken, for the moderators' page.

    Weekly products count spots over the weeks a buyer could choose from.
    Promotions are any run of days, so theirs counts a spot on each day over
    the same stretch. Free placements are counted, since they fill a spot, and
    reported apart, since a week given away says little about the price.
    """
    config = config or SponsorConfig.load()
    today = timezone.localdate(now)
    rows = []
    for product in (Product.PROMOTE_EVENT, Product.NEWSLETTER, Product.TIMELINE_AD):
        if not config.sells(product):
            continue
        orders = SponsorOrder.objects.holding_a_slot(config.trial).filter(
            product=product, ends_on__gte=today
        )
        if product == Product.PROMOTE_EVENT:
            slots = config.promote_daily_slots
            days = [today + timedelta(days=n) for n in range(config.weeks_ahead * 7)]
            found = list(orders.values_list("starts_on", "ends_on", "amount"))
            taken = [[a for first, last, a in found if first <= day <= last] for day in days]
        else:
            slots = config.weekly_slots(product)
            weeks = [w["monday"] for w in week_calendar(product, config, now)]
            found = list(orders.values_list("starts_on", "amount"))
            taken = [[a for first, a in found if first == monday] for monday in weeks]
        total = slots * len(taken)
        booked = sum(min(len(amounts), slots) for amounts in taken)
        rows.append({
            "product": product,
            "label": product.label,
            "price": config.price_of(product),
            "weekly": product != Product.PROMOTE_EVENT,
            "booked": booked,
            "total": total,
            "free": sum(1 for amounts in taken for a in amounts if not a),
            "percent": round(100 * booked / total) if total else 0,
            "busy": booked * 100 > total * BUSY_ABOVE,
        })
    return rows


def _issue_gone(monday):
    """Has the email for this week been sent, or its day passed?"""
    from digest.models import DigestRun

    return (
        issue_date(monday) < timezone.localdate()
        or DigestRun.objects.filter(send_date__range=week_of(monday)).exists()
    )


def newsletter_sponsor(day):
    """The order sponsoring the email that goes out on `day`, or None."""
    return SponsorOrder.objects.running_on(day).filter(product=Product.NEWSLETTER).first()


def timeline_ads(now=None, trial=False):
    """This week's ads, in the order they were booked."""
    return list(
        SponsorOrder.objects.running_on(timezone.localdate(now), trial)
        .filter(product=Product.TIMELINE_AD)
        .order_by("authorized_at", "pk")
    )


@dataclass
class HouseAd:
    """The invitation shown where an ad would be. Nobody bought it, so it is
    not counted, not labelled "Sponsored", and never beside a real one."""

    price: Decimal
    currency: str
    is_trial: bool = False
    is_house: bool = True


def house_ad(product, config=None):
    config = config or SponsorConfig.load()
    if not config.house_ads or not config.sells(product):
        return None
    return HouseAd(config.price_of(product), config.currency, config.trial)


# ---------------------------------------------------------------------------
# Buying
# ---------------------------------------------------------------------------


def bookings(buyer, product):
    """One buyer's placements of a kind that are booked, waiting or running."""
    return SponsorOrder.objects.holding_a_slot().filter(
        buyer=buyer, product=product, ends_on__gte=timezone.localdate()
    )


def at_limit(buyer, product, config=None):
    """Why this buyer cannot book another of these yet, or "".

    Without it one advertiser could take every week on the calendar, at a
    price set before anybody knew what the space was worth.
    """
    config = config or SponsorConfig.load()
    ends = sorted(bookings(buyer, product).values_list("ends_on", flat=True))
    if len(ends) < config.max_bookings:
        return ""
    after = ends[len(ends) - config.max_bookings]
    noun = {Product.NEWSLETTER: "weekly email", Product.TIMELINE_AD: "front page ad"}.get(
        product, "event promotion"
    )
    return (
        f"You have {len(ends)} {noun}{'' if len(ends) == 1 else 's'} booked. "
        f"You can book your next one after {after:%-d %B}."
    )


def free_limit(buyer, product, quote):
    """Why this buyer cannot have another free one yet, or "".

    While something is free for everyone, one each at a time, or the first
    person along could book every week there is. A code has its own limits.
    """
    if quote.is_free and quote.code is None and bookings(buyer, product).filter(
        amount=0, code=None
    ).exists():
        return "You already have a free one booked. You can book the next when it has run."
    return ""


def next_open_week(product, config=None):
    """The first week a buyer could have, or None when all are taken."""
    return next((w for w in week_calendar(product, config) if not w["full"]), None)


def current_draft(buyer, product):
    if not getattr(buyer, "is_authenticated", False):
        return None
    return _drafts(buyer, product).order_by("-pk").first()


def _price(order, config, code):
    """Put the price on an order, inside the transaction that saves it."""
    order.is_trial = config.trial
    if config.trial:
        # Free without touching a code, and with no limit to run into.
        order.amount, order.list_price, order.code = Decimal("0"), None, None
        order.currency, order.livemode = config.currency, not config.test_mode
        return
    # One booking at a time per buyer, so two tabs cannot both be the last.
    get_user_model().objects.select_for_update().filter(pk=order.buyer_id).first()
    limit = at_limit(order.buyer, order.product, config)
    if limit:
        raise SponsorError(limit)
    quote = pricing.claim(order.product, config, order.buyer, code)
    order.list_price, order.amount, order.code = quote.list_price, quote.amount, quote.code
    order.currency = config.currency
    order.livemode = not config.test_mode
    if limit := free_limit(order.buyer, order.product, quote):
        raise SponsorError(limit)


def _submit_free(order):
    """Straight to review: no card, so no checkout and no hold to run out."""
    order.status = Status.AWAITING_REVIEW
    order.authorized_at = timezone.now()
    order.hold_expires_at = None
    order.tax_amount = None
    order.total = order.amount
    order.save()
    _mail_buyer(order, "received")
    _mail_moderators(order, "new")
    return order, reverse("sponsor_order", args=[order.pk])


def start_promotion(event, buyer, starts_on, note="", now=None, code=""):
    """Create the order and open Stripe Checkout; returns (order, next url)."""
    config = SponsorConfig.load_for(buyer)
    if not config.on_sale:
        raise SponsorError("Sponsorships are not on sale at the moment.")
    if not promotable(event):
        raise SponsorError("Only events already listed on the site can be promoted.")
    if not may_promote(event, buyer):
        raise SponsorError(NOT_YOURS)
    first, last = promote_window(event, starts_on, config, now)
    # Starting again closes the payment page they backed out of. Left open it
    # could still be paid, and it would go on holding their code. If they did
    # pay, it comes back as a booking, which the next check catches.
    for left in SponsorOrder.objects.filter(
        event=event, buyer=buyer, product=Product.PROMOTE_EVENT, status=Status.CHECKOUT
    ):
        _withdraw_checkout(left)
    if _same_event_booked(event, first, last):
        raise SponsorError(
            "This event already has a promotion booked or awaiting review on "
            "some of those days. Try a start date after it ends."
        )
    full = full_days(first, last, config)
    if full:
        listed = ", ".join(day.strftime("%a %-d %b") for day in full)
        raise SponsorError(
            f"Promotion spots are taken on {listed}. Try a later start date."
        )
    with transaction.atomic():
        order = SponsorOrder(
            product=SponsorOrder.Product.PROMOTE_EVENT,
            buyer=buyer,
            event=event,
            starts_on=first,
            ends_on=last,
            buyer_note=note,
        )
        _price(order, config, code)
        if order.is_free:
            return _submit_free(order)
        order.save()
    return _open_checkout(order, config)


def _bookable_week(product, monday, config, now=None):
    if not config.sells(product):
        raise SponsorError("That isn't on sale at the moment.")
    week = next((w for w in week_calendar(product, config, now) if w["monday"] == monday), None)
    if week is None:
        raise SponsorError("Choose a week from the list.")
    if week["full"]:
        raise SponsorError("That week has just been taken. Choose another.")
    return week


def save_draft(product, buyer, monday, creative, *, image=None, note="", order=None, now=None):
    """Keep a weekly placement so its buyer can see it before paying.

    `creative` is the headline, body, link and picture description; `image` is
    a `content.images.NormalisedImage`, or None to keep the one already there.
    `order` is the draft being changed. A new one replaces any earlier draft of
    the same product, so trying things out never piles up pictures.
    """
    config = SponsorConfig.load_for(buyer)
    week = _bookable_week(product, monday, config, now)
    if product == Product.TIMELINE_AD and image is None and not (
        order and SponsorImage.objects.filter(order=order).exists()
    ):
        raise SponsorError("Add a picture to your ad.")
    with transaction.atomic():
        if order is None:
            _drafts(buyer, product).delete()
            order = SponsorOrder(product=product, buyer=buyer, status=Status.DRAFT)
        else:
            order = _own_draft(order, buyer)
        order.starts_on, order.ends_on = week["monday"], week["sunday"]
        order.buyer_note = note
        order.currency, order.amount = config.currency, config.price_of(product)
        order.livemode = not config.test_mode
        for name, value in creative.items():
            setattr(order, name, value)
        order.save()
        if image is not None:
            SponsorImage.objects.update_or_create(order=order, defaults={
                "data": image.data, "content_type": "image/webp", "checksum": image.checksum,
            })
    return order


def _drafts(buyer, product):
    return SponsorOrder.objects.filter(buyer=buyer, product=product, status=Status.DRAFT)


def _own_draft(order, buyer):
    order = _locked(order.pk)
    if order.buyer_id != buyer.pk or order.status != Status.DRAFT:
        raise SponsorError("This has already gone to payment.")
    return order


def checkout_draft(order, buyer, code=""):
    """The buyer has seen it and wants it; returns (order, next url)."""
    config = SponsorConfig.load_for(buyer)
    # Checked again: the week may have gone while they were looking.
    _bookable_week(order.product, order.starts_on, config)
    if order.product == Product.TIMELINE_AD and not SponsorImage.objects.filter(order=order).exists():
        raise SponsorError("Add a picture to your ad.")
    if SponsorOrder.objects.filter(
        buyer=buyer, status=Status.CHECKOUT, product__in=[Product.NEWSLETTER, Product.TIMELINE_AD]
    ).count() >= MAX_OPEN_CHECKOUTS:
        raise SponsorError(
            "You have several unfinished payments open. Finish or withdraw one first."
        )
    # Claimed first, so pressing the button twice opens one payment page.
    with transaction.atomic():
        order = _own_draft(order, buyer)
        _price(order, config, code)
        if order.is_free:
            return _submit_free(order)
        order.status = Status.CHECKOUT
        # Housekeeping gives up on a checkout by its age, and a draft may
        # have been written days before it.
        order.created_at = timezone.now()
        order.save()
    return _open_checkout(order, config, on_failure=Status.DRAFT)


def may_revise(order, user):
    """An ad's words and picture can be put right until it is decided."""
    return (
        order.is_weekly
        and order.status == Status.AWAITING_REVIEW
        and (order.buyer_id == user.pk or user.is_moderator)
    )


def revise(order, editor, creative, *, image=None):
    """Change what an ad awaiting review says, by its buyer or a moderator.

    Only the content: the week and the price are what the card is being held
    for. Stripe is not involved, so the hold and its deadline carry on.
    """
    with transaction.atomic():
        order = _locked(order.pk)
        if not may_revise(order, editor):
            raise SponsorError("This can't be changed any more.")
        changed = [name for name, value in creative.items() if getattr(order, name) != value]
        for name in changed:
            setattr(order, name, creative[name])
        if image is not None:
            SponsorImage.objects.update_or_create(order=order, defaults={
                "data": image.data, "content_type": "image/webp", "checksum": image.checksum,
            })
            changed.append("picture")
        if changed:
            order.save()
            labels = {"link_url": "link", "body": "text"}
            ModerationAction.record(
                editor, "sponsor_revised",
                detail=f"{order}: changed "
                + ", ".join(labels.get(n, n) for n in changed if n != "image_alt"),
            )
    return order


def discard_draft(order, buyer):
    with transaction.atomic():
        _own_draft(order, buyer).delete()


def reopen(order, buyer):
    """Turn a payment that was never finished back into a draft.

    Someone who presses Back on Stripe's page to fix a typo should find their
    words and picture where they left them. The payment page is closed first,
    and if it turns out they did pay, the order goes on as paid instead.
    """
    if order.buyer_id != buyer.pk or not order.is_weekly:
        raise SponsorError("That can't be changed.")
    if order.status == Status.CHECKOUT:
        order = _withdraw_checkout(order)
    if order.status != Status.ABANDONED:
        return order
    with transaction.atomic():
        order = _locked(order.pk)
        if order.status == Status.ABANDONED:
            _drafts(buyer, order.product).delete()
            order.status = Status.DRAFT
            order.stripe_checkout_session_id = ""
            order.decided_at = None
            order.save()
    return order


def _open_checkout(order, config, on_failure=Status.ABANDONED):
    try:
        session_id, url = payments.create_checkout(order, config)
    except (stripe.StripeError, payments.NotConfigured) as exc:
        logger.exception("checkout for sponsor order %s failed", order.pk)
        order.status = on_failure
        order.save(update_fields=["status", "updated_at"])
        raise SponsorError(
            "The payment page could not be opened. Nothing was charged; "
            "please try again in a few minutes."
        ) from exc
    order.stripe_checkout_session_id = session_id
    order.save(update_fields=["stripe_checkout_session_id", "updated_at"])
    return order, url


def sync_checkout(order):
    """Bring an order at checkout up to date with Stripe.

    Called from the buyer's return page and from the webhook, whichever comes
    first. Stripe is read *before* any row is locked — see "Money calls" below
    — and the row lock afterwards means the second caller finds the work done
    and the "we've got it" mail goes once.
    """
    if order.status != Status.CHECKOUT or not order.stripe_checkout_session_id:
        return order
    info = payments.read_checkout(order.stripe_checkout_session_id)
    with transaction.atomic():
        order = _locked(order.pk)
        if order.status != Status.CHECKOUT:
            return order
        if info["intent_status"] == "requires_capture":
            # From Stripe's clock, not ours: an order found by the 25-hour
            # sweep has already used a day of its seven.
            order.mark_authorized(now=info.get("authorized_at"))
            order.stripe_payment_intent_id = info["payment_intent_id"]
            order.tax_amount = info["amount_tax"]
            order.total = info["amount_total"]
            order.livemode = info["livemode"]
            order.save()
            _mail_buyer(order, "received")
            _mail_moderators(order, "new")
        elif info["session_status"] == "expired":
            order.status = Status.ABANDONED
            order.save(update_fields=["status", "updated_at"])
    return order


def withdraw(order, buyer):
    """The buyer calls it off before a decision; the hold is released."""
    if order.buyer_id != buyer.pk:
        raise SponsorError("That is not your order.")
    if order.status == Status.CHECKOUT:
        order = _withdraw_checkout(order)
        if order.status != Status.AWAITING_REVIEW:
            return order

    def check(o):
        if o.status != Status.AWAITING_REVIEW:
            raise SponsorError("This order has already been decided.")
        _check_stripe(o)

    order = _claim(order.pk, Status.WITHDRAWN, check=check)
    try:
        _release_or_unclaim(order)
    except OutcomeUnknown:
        order.refresh_from_db()
        return order
    except AlreadyCharged as exc:
        raise SponsorError(
            "This order has already been approved and charged, so it can't be "
            "withdrawn. Contact the editor if it shouldn't run."
        ) from exc
    return _finish_quietly(order)


def _withdraw_checkout(order):
    """Close a checkout the buyer called off; returns the order as it now is.

    The order may say "checkout" after the buyer has paid, while the return
    page and the webhook are still on their way. Expiring the session is
    refused then, and the hold is real: the order is brought up to date
    instead, so the caller can withdraw it the ordinary way and release it.
    Marking it abandoned would leave a week's hold on the card with the page
    saying nothing was charged.
    """
    if order.stripe_checkout_session_id:
        try:
            payments.expire_checkout(order.stripe_checkout_session_id)
        except STRIPE_FAILURES:
            try:
                order = sync_checkout(order)
            except STRIPE_FAILURES as exc:
                raise SponsorError(
                    "Stripe can't be reached just now, so nothing has changed. "
                    "Please try again in a few minutes."
                ) from exc
            if order.status == Status.CHECKOUT:
                raise SponsorError(
                    "The payment page is still open or finishing. Close it, "
                    "then try again in a minute."
                )
            return order
    with transaction.atomic():
        order = _locked(order.pk)
        if order.status == Status.CHECKOUT:
            order.status = Status.ABANDONED
            order.decided_at = timezone.now()
            order.save()
    return order


# ---------------------------------------------------------------------------
# Money calls
#
# A Stripe call never runs inside a database transaction. It cannot be rolled
# back, so a transaction that charged a card and then failed to commit — a
# SQLite "database is locked", a dropped connection — took the money and lost
# the decision; that happened in the first local test. It would also hold a
# write lock for the length of a network round trip.
#
# So every decision is three steps: claim the order (status PROCESSING, with
# the outcome, the moderator and the note recorded and committed), call
# Stripe, then finish (final status, audit row, buyer's mail). If Stripe
# refuses, the claim is undone and nothing happened. If finishing fails, the
# claim is already on disk, and the webhook Stripe sends for the same change —
# or housekeeping, failing that — finishes it with the moderator's name and
# note intact.
# ---------------------------------------------------------------------------


def _locked(pk):
    # `of=("self",)` because `event` is nullable, so the join is an outer one,
    # and Postgres refuses FOR UPDATE on the nullable side of an outer join.
    # SQLite ignores FOR UPDATE entirely, which is how this first shipped
    # broken: only Postgres can catch it.
    return (
        SponsorOrder.objects.select_for_update(of=("self",))
        .select_related("event")
        .get(pk=pk)
    )


def _claim(pk, outcome, *, moderator=None, note="", check=None):
    with transaction.atomic():
        order = _locked(pk)
        if check is not None:
            check(order)
        order.status = Status.PROCESSING
        order.pending_status = outcome
        order.decided_at = timezone.now()
        if moderator is not None:
            order.decided_by = moderator
        if note:
            order.decision_note = note
        order.save()
    return order


def _unclaim(order):
    """Stripe said no: put the order back exactly as the claim found it."""
    with transaction.atomic():
        order = _locked(order.pk)
        if order.status == Status.PROCESSING:
            order.status = Status.AWAITING_REVIEW
            order.pending_status = ""
            order.decided_at = None
            order.decided_by = None
            order.decision_note = ""
            order.save()
    return order


def finish(order):
    """Apply a claimed outcome: the status, the audit row, the buyer's mail.

    Idempotent — only an order still PROCESSING changes — so the action that
    claimed it, the webhook and housekeeping can all call it safely.
    """
    with transaction.atomic():
        order = _locked(order.pk)
        if order.status != Status.PROCESSING:
            return order
        outcome = order.pending_status
        order.status = outcome
        order.pending_status = ""
        order.save()
        actor = order.decided_by
        if outcome == Status.APPROVED:
            detail = (
                f"{order} · {order.starts_on:%-d %b}–{order.ends_on:%-d %b} · "
                f"{order.total or order.amount} {order.currency.upper()}"
            )
            if actor is None:
                detail += " · captured outside the queue"
            ModerationAction.record(actor, "sponsor_approved", event=order.event, detail=detail)
            _mail_buyer(order, "approved")
        elif outcome == Status.REJECTED:
            ModerationAction.record(
                actor, "sponsor_rejected", event=order.event,
                detail=f"{order}: {order.decision_note or 'no reason given'}",
            )
            _mail_buyer(order, "rejected")
        elif outcome == Status.WITHDRAWN:
            ModerationAction.record(
                order.buyer, "sponsor_withdrawn", event=order.event,
                detail=f"{order}: withdrawn by the buyer; hold released",
            )
            _mail_moderators(order, "withdrawn")
        elif outcome == Status.LAPSED:
            ModerationAction.record(
                None, "sponsor_lapsed", event=order.event,
                detail=f"{order}: the card hold ran out before a decision",
            )
            _mail_buyer(order, "lapsed")
    return order


def _finish_quietly(order):
    """`finish`, leaving a failure for the webhook or housekeeping.

    The money has moved by the time this runs, so a database error here must
    not be shown as "nothing happened". The order stays PROCESSING, which the
    queue shows, and is finished from what the claim recorded.
    """
    try:
        return finish(order)
    except DatabaseError:
        logger.exception("sponsor order %s: Stripe done, record not finished yet", order.pk)
        order.refresh_from_db()
        return order


def _release_or_unclaim(order):
    try:
        _release(order)
    except OutcomeUnknown:
        raise  # Kept claimed: see OutcomeUnknown.
    except AlreadyCharged:
        # The money was taken, so the placement is owed: record it as
        # approved, as a capture made in the dashboard is, and say so.
        order = _unclaim(order)
        try:
            _settle(order, "succeeded")
        except SponsorError:
            pass
        raise
    except SponsorError:
        _unclaim(order)
        raise


def _check_stripe(o):
    """Refuse, before claiming, a decision this site's key cannot carry out."""
    if o.is_free:
        return
    config = SponsorConfig.load()
    if not config.stripe_secret_key:
        raise SponsorError(f"Stripe can't be asked: {_stripe_said(payments.NotConfigured())}")
    if o.stripe_payment_intent_id and o.livemode == config.test_mode:
        paid = "live" if o.livemode else "test"
        stored = "test" if config.test_mode else "live"
        raise SponsorError(
            f"This order was paid in {paid} mode, and the stored Stripe key is a "
            f"{stored} key, which can't see it. Store the {paid} key again to "
            f"decide it, or capture or cancel it in the Stripe dashboard."
        )


def may_decide(order, moderator):
    """Deciding moves money, so it is its own grant, except on a trial."""
    if moderator is None:
        return False
    if order.is_trial:
        return moderator.is_moderator
    return moderator.has_perm(APPROVE_PERMISSION)


def _check_can_charge(order, moderator):
    if not may_decide(order, moderator):
        raise SponsorError(
            "Approving or rejecting a sponsorship needs the “approve and charge "
            "sponsorships” permission, because it moves money. Ask an administrator."
        )


def _check_week(o):
    """Approval's own checks for a weekly placement; the caller holds the lock."""
    if o.product == Product.NEWSLETTER:
        if not SiteConfig.load().digest_enabled:
            raise SponsorError("The weekly email is switched off, so this would not run.")
        if _issue_gone(o.starts_on):
            raise SponsorError(
                "That week's email has already gone out. Reject it to release the hold."
            )
    if week_full(o.product, o.starts_on, exclude=o.pk, approved_only=True):
        raise SponsorError(
            "That week already has all the sponsors it can take. Reject this "
            "one to release its hold."
        )


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


def approve(order, moderator, note="", seen=None):
    """Charge the held card and start the run.

    `seen` is the `content_key` of the version the moderator was looking at.
    The buyer can change an ad until it is decided, so without it a harmless
    ad could be swapped for another between the page and the button.
    """
    _check_can_charge(order, moderator)

    def check(o):
        if o.status != Status.AWAITING_REVIEW:
            raise SponsorError(f"This order is {o.get_status_display().lower()}, not awaiting review.")
        if seen is not None and seen != o.content_key:
            raise SponsorError("This was changed after you opened it. Have another look, then approve it.")
        _check_stripe(o)
        # One approval at a time: without this, two moderators approving at
        # once each count the other as still waiting, and both capture past
        # the daily limit. The lock is held until the claim commits, and a
        # claimed order counts against the limit from then on.
        SponsorConfig.objects.select_for_update().filter(pk=1).first()
        if o.ends_on < timezone.localdate():
            raise SponsorError("Its run has already ended. Reject it to release the hold.")
        if o.is_weekly:
            _check_week(o)
            return
        # A deleted event leaves `event` empty (SET_NULL), and a charge for
        # a placement with nothing to place is the one thing never owed.
        if not o.event_id or not promotable(o.event):
            raise SponsorError("The event is no longer published. Reject it, or republish the event first.")
        if _same_event_booked(o.event, o.starts_on, o.ends_on, exclude=o.pk, approved_only=True):
            raise SponsorError(
                "This event is already promoted on some of these days by another "
                "order. Reject this one to release its hold."
            )
        full = full_days(
            max(o.starts_on, timezone.localdate()), o.ends_on,
            exclude=o.pk, approved_only=True,
        )
        if full:
            raise SponsorError(
                "Approving this would go over the daily limit on "
                + ", ".join(day.strftime("%a %-d %b") for day in full)
                + ". Reject it, or raise the limit in the admin."
            )

    order = _claim(order.pk, Status.APPROVED, moderator=moderator, note=note, check=check)
    if order.is_free:
        return _finish_quietly(order)
    try:
        status = payments.capture(order.stripe_payment_intent_id)
    except STRIPE_FAILURES as exc:
        # An error is not proof that nothing happened: a capture whose reply
        # was lost on the way back has charged the card. Ask before undoing.
        status = _intent_status_or_none(order)
        if status == "succeeded":
            return _finish_quietly(order)
        if status is None and not _definite(exc):
            # No answer either way: leave it claimed for the webhook or
            # housekeeping, which the queue shows as being processed.
            logger.warning("sponsor order %s: capture outcome unknown", order.pk)
            order.refresh_from_db()
            return order
        _unclaim(order)
        raise SponsorError(f"Stripe would not take the payment: {_stripe_said(exc)}") from exc
    if status != "succeeded":
        _unclaim(order)
        raise SponsorError(f"Stripe reports the payment as {status}; not approved.")
    return _finish_quietly(order)


def reject(order, moderator, reason=""):
    """Release the hold and tell the buyer, with a reason if one was given.

    Optional because an ad sent in bad faith is not owed an explanation, and
    one is an invitation to argue. They still hear that nothing was charged.
    """
    _check_can_charge(order, moderator)
    reason = reason.strip()

    def check(o):
        if o.status != Status.AWAITING_REVIEW:
            raise SponsorError(f"This order is {o.get_status_display().lower()}, not awaiting review.")
        _check_stripe(o)

    order = _claim(order.pk, Status.REJECTED, moderator=moderator, note=reason, check=check)
    try:
        _release_or_unclaim(order)
    except OutcomeUnknown:
        order.refresh_from_db()
        return order
    return _finish_quietly(order)


def stop(order, moderator, reason):
    """Take a running or booked placement down early.

    For an ad this is the only way down: a promotion stops when its event is
    unpublished, and an ad has no event. No permission beyond moderating,
    because no money moves: a refund, if one is owed, is made in Stripe.
    """
    if not reason.strip():
        raise SponsorError("Say why, briefly. The buyer gets this with the news.")
    with transaction.atomic():
        order = _locked(order.pk)
        if not order.can_stop:
            raise SponsorError("Only a running or booked placement can be stopped.")
        order.status = Status.STOPPED
        order.decision_note = reason.strip()
        order.save(update_fields=["status", "decision_note", "updated_at"])
        ModerationAction.record(
            moderator, "sponsor_stopped", event=order.event,
            detail=f"{order}: refund in Stripe if owed. {reason.strip()}",
        )
        _mail_buyer(order, "stopped")
    return order


def _intent_status_or_none(order):
    try:
        return payments.read_intent_status(order.stripe_payment_intent_id)
    except STRIPE_FAILURES:
        logger.exception("could not read payment %s", order.stripe_payment_intent_id)
        return None


def _release(order):
    """Cancel the hold, or raise.

    Stripe refuses to cancel for more than one reason, and only one of them
    means the hold is gone. A payment already *captured* is refused too, and
    so is one this key cannot see (another mode, another account); taking
    either as "released" told a buyer nothing was charged while their card
    had been, or still was. So a refusal is followed by asking what the
    payment actually is.
    """
    intent = order.stripe_payment_intent_id
    if not intent:
        return
    try:
        payments.release(intent)
    except STRIPE_FAILURES as exc:
        # A refusal or a lost reply alike: ask what the payment now is.
        status = None if isinstance(exc, payments.NotConfigured) else _intent_status_or_none(order)
        if status == "canceled":
            logger.info("payment %s was already released", intent)
            return
        if status == "succeeded":
            raise AlreadyCharged(
                "The card had already been charged (in the Stripe dashboard, or "
                "by an earlier approval), so this is now recorded as approved. "
                "Refund it in Stripe if it shouldn't run."
            ) from exc
        if status is None and not _definite(exc):
            raise OutcomeUnknown(
                "Stripe didn't answer, so it isn't known yet whether the hold "
                "was released. It will finish by itself once Stripe replies."
            ) from exc
        raise SponsorError(f"Stripe would not release the hold: {_stripe_said(exc)}") from exc


# ---------------------------------------------------------------------------
# Webhooks and housekeeping
# ---------------------------------------------------------------------------


def _order_for(obj):
    pk = (obj.get("metadata") or {}).get("sponsor_order")
    if pk and str(pk).isdigit():
        return SponsorOrder.objects.filter(pk=int(pk)).first()
    return None


def _order_for_intent(intent_id):
    if not intent_id:
        return None
    return SponsorOrder.objects.filter(stripe_payment_intent_id=intent_id).first()


RELEASED = (Status.REJECTED, Status.WITHDRAWN, Status.LAPSED)


def _settle(order, intent_status):
    """Bring an order in line with what Stripe says its payment now is.

    Shared by the webhook and housekeeping. A claimed order is finished; one
    still awaiting review whose payment moved anyway (captured or cancelled in
    the Stripe dashboard, or the hold running out) is claimed on the spot
    with no moderator, so it gets the same audit row and mail as any other.
    """
    if intent_status == "succeeded":
        if order.status in RELEASED:
            _charged_after_release(order)
            return order
        if order.status == Status.PROCESSING and order.pending_status in RELEASED:
            # Heading for a release, but the money was taken first: the
            # placement is owed, and nobody here decided to charge it.
            with transaction.atomic():
                locked = _locked(order.pk)
                if locked.status == Status.PROCESSING:
                    logger.warning("sponsor order %s was charged while being %s", order.pk, locked.pending_status)
                    locked.pending_status = Status.APPROVED
                    locked.decided_by = None
                    locked.decision_note = ""
                    locked.save()
            order.refresh_from_db()
        if order.status == Status.AWAITING_REVIEW:
            # Money taken means the placement is owed.
            order = _claim(order.pk, Status.APPROVED, check=_still(Status.AWAITING_REVIEW))
        if order.status == Status.PROCESSING and order.pending_status == Status.APPROVED:
            return finish(order)
    elif intent_status == "canceled":
        if order.status == Status.AWAITING_REVIEW:
            order = _claim(order.pk, Status.LAPSED, check=_still(Status.AWAITING_REVIEW))
        elif order.status == Status.PROCESSING and order.pending_status == Status.APPROVED:
            # The capture never landed and the hold is gone.
            with transaction.atomic():
                locked = _locked(order.pk)
                if locked.status == Status.PROCESSING:
                    locked.pending_status = Status.LAPSED
                    locked.save(update_fields=["pending_status", "updated_at"])
            order.refresh_from_db()
        if order.status == Status.PROCESSING and order.pending_status in RELEASED:
            return finish(order)
    elif intent_status == "requires_capture" and order.status == Status.PROCESSING:
        # The Stripe step never happened: a capture to undo, or a release to retry.
        if order.pending_status == Status.APPROVED:
            return _unclaim(order)
        _release(order)
        return finish(order)
    return order


def _charged_after_release(order):
    """A charge for an order this site told its buyer was not charged.

    Nothing here can make that right on its own (refund it, or run it), so a
    person is told, once per order.
    """
    detail = f"{order}: charged in Stripe after it was {order.get_status_display().lower()}"
    if ModerationAction.objects.filter(action="sponsor_charged_after_release", detail=detail[:300]).exists():
        return
    logger.error("%s", detail)
    with transaction.atomic():
        ModerationAction.record(None, "sponsor_charged_after_release", event=order.event, detail=detail)
        _mail_moderators(order, "charged_after_release")


def _still(status):
    def check(o):
        if o.status != status:
            raise SponsorError("Already changed.")
    return check


def handle_webhook(event):
    """Apply one verified Stripe event. Unknown types are ignored.

    Every branch is idempotent: Stripe delivers at least once, and the
    buyer's return page may already have done the same work.
    """
    kind = event.type
    # A plain dict: Stripe's objects raise on `.get` and on missing keys.
    obj = event.data.object.to_dict()

    if kind in ("checkout.session.completed", "checkout.session.expired"):
        order = _order_for(obj)
        if order is not None:
            sync_checkout(order)
        return

    if kind == "payment_intent.amount_capturable_updated":
        order = _order_for(obj) or _order_for_intent(obj.get("id"))
        if order is not None:
            sync_checkout(order)
        return

    intent_id = obj.get("id") if kind.startswith("payment_intent.") else obj.get("payment_intent")
    order = _order_for_intent(intent_id)
    if order is None:
        return

    try:
        if kind == "payment_intent.succeeded":
            _settle(order, "succeeded")
        elif kind == "payment_intent.canceled":
            _settle(order, "canceled")
        elif kind == "charge.refunded" and obj.get("refunded"):
            with transaction.atomic():
                order = _locked(order.pk)
                if order.status in (Status.APPROVED, Status.STOPPED):
                    order.status = Status.REFUNDED
                    order.save(update_fields=["status", "updated_at"])
                    ModerationAction.record(
                        None, "sponsor_refunded", event=order.event,
                        detail=f"{order}: refunded in Stripe; the placement has stopped",
                    )
    except SponsorError:
        pass  # Someone else changed it between the read and the claim.


# A claim normally finishes within the same request. One older than this was
# interrupted, and Stripe is asked what actually happened.
STUCK_AFTER = timedelta(minutes=10)


def housekeeping(now=None):
    """Tidy what the webhook may have missed, and warn before holds run out.

    Returns a short summary for the housekeeping log.
    """
    now = now or timezone.now()
    done = {"abandoned": 0, "lapsed": 0, "warned": 0, "settled": 0, "reported": 0}

    # Stripe Checkout sessions expire after 24 hours.
    for order in SponsorOrder.objects.filter(
        status=Status.CHECKOUT, created_at__lt=now - timedelta(hours=25)
    ):
        # Abandoned only on Stripe's word. If Stripe can't be read, the
        # checkout may have finished with a hold nobody has recorded, and
        # dropping it from the queue would leave the card held unseen.
        try:
            order = sync_checkout(order)
        except STRIPE_FAILURES:
            logger.exception("could not read checkout for sponsor order %s", order.pk)
            continue
        if order.status != Status.CHECKOUT:
            continue
        if order.stripe_checkout_session_id:
            # Still open past its 24 hours is unexpected; shut it so it
            # cannot complete after the order is closed.
            try:
                payments.expire_checkout(order.stripe_checkout_session_id)
            except stripe.InvalidRequestError:
                pass  # Already closed.
            except STRIPE_FAILURES:
                logger.exception("could not expire checkout for sponsor order %s", order.pk)
                continue
        with transaction.atomic():
            locked = _locked(order.pk)
            if locked.status == Status.CHECKOUT:
                locked.status = Status.ABANDONED
                locked.save(update_fields=["status", "updated_at"])
                done["abandoned"] += 1

    for order in SponsorOrder.objects.filter(
        status=Status.PROCESSING, updated_at__lt=now - STUCK_AFTER
    ):
        if order.is_free:
            # Nothing to ask Stripe: the claim is the whole decision.
            finish(order)
            done["settled"] += 1
            continue
        try:
            settled = _settle(order, payments.read_intent_status(order.stripe_payment_intent_id))
        except (*STRIPE_FAILURES, SponsorError):
            logger.exception("could not settle sponsor order %s", order.pk)
            continue
        if settled.status != Status.PROCESSING:
            done["settled"] += 1
        else:
            logger.error("sponsor order %s is still processing after settling", order.pk)

    # A free order has no hold to run out, so it lapses when its dates have gone.
    for order in SponsorOrder.objects.awaiting_review().filter(
        Q(hold_expires_at__lte=now)
        | Q(hold_expires_at__isnull=True, amount=0, ends_on__lt=timezone.localdate(now))
    ):
        try:
            order = _claim(order.pk, Status.LAPSED, check=_still(Status.AWAITING_REVIEW))
        except SponsorError:
            continue
        try:
            _release_or_unclaim(order)
        except SponsorError:
            logger.exception("could not release lapsed sponsor order %s", order.pk)
            continue
        _finish_quietly(order)
        done["lapsed"] += 1

    for order in SponsorOrder.objects.awaiting_review().filter(
        hold_warned_at__isnull=True, hold_expires_at__lte=now + HOLD_WARNING
    ):
        order.hold_warned_at = now
        order.save(update_fields=["hold_warned_at", "updated_at"])
        _mail_moderators(order, "hold_ending")
        done["warned"] += 1

    done["reported"] = _report_finished(now)
    SponsorOrder.objects.filter(
        status=Status.DRAFT, updated_at__lt=now - KEEP_DRAFTS
    ).delete()
    # A picture is only worth keeping if the ad ran, or still might.
    SponsorImage.objects.filter(
        order__status__in=[
            Status.ABANDONED, Status.REJECTED, Status.WITHDRAWN, Status.LAPSED,
        ],
        order__updated_at__lt=now - KEEP_UNUSED_IMAGES,
    ).delete()
    return done


KEEP_UNUSED_IMAGES = timedelta(days=30)
KEEP_DRAFTS = timedelta(days=14)
# Not before this local hour, or every summary would land just after midnight.
REPORT_HOUR = 9


def _report_finished(now):
    """Send each buyer their results once the run is over.

    A sponsored email that never went out (switched off, or a week with too
    few events for anyone) is the site's failure and not a result: moderators
    are told someone paid for it, and the buyer is not sent a page of zeros.
    """
    from . import results

    if timezone.localtime(now).hour < REPORT_HOUR:
        return 0
    count = 0
    for pk in SponsorOrder.objects.filter(
        status=Status.APPROVED, ends_on__lt=timezone.localdate(now),
        results_sent_at__isnull=True, is_trial=False,
    ).values_list("pk", flat=True):
        with transaction.atomic():
            order = _locked(pk)
            if order.results_sent_at or order.status != Status.APPROVED:
                continue
            order.results_sent_at = now
            order.save(update_fields=["results_sent_at", "updated_at"])
            if order.product == Product.NEWSLETTER and not results.emails_sent(order):
                _mail_moderators(order, "undelivered")
            else:
                _mail_buyer(order, "finished")
        count += 1
    return count


# ---------------------------------------------------------------------------
# When the event goes away
# ---------------------------------------------------------------------------


def live_placements(event):
    """Approved promotions of `event` that are running or still to run."""
    if event is None or event.pk is None:
        return SponsorOrder.objects.none()
    return SponsorOrder.objects.filter(
        event=event, status=Status.APPROVED, ends_on__gte=timezone.localdate(),
        is_trial=False,
    )


def stop_placements(event, *, deleted=False):
    """Stop the paid placements of an event that has left the site.

    Called whenever an event is saved in any status but published, and
    before one is deleted, so every way down (Unpublish, Duplicate, the edit
    form's status, the admin) is covered. The placement could not show
    anyway; what this adds is that the order stops saying "Running" and a
    person hears that someone paid for it. Whether that is owed back is the
    editor's call — a listing taken down for breaking the rules is not the
    same as a hall that cancelled — so nothing is refunded here: the audit
    row and the moderators' mail say to refund it in Stripe if it is owed,
    and a refund made there is recorded by the webhook as usual.
    """
    stopped = []
    with transaction.atomic():
        orders = live_placements(event).select_for_update(of=("self",))
        for order in orders:
            order.status = Status.STOPPED
            order.save(update_fields=["status", "updated_at"])
            why = "deleted" if deleted else event.get_status_display().lower()
            ModerationAction.record(
                None, "sponsor_stopped", event=None if deleted else event,
                detail=(
                    f"{order}: refund in Stripe if owed. “{event.title}” was {why}, "
                    f"so its paid placement ({order.starts_on:%-d %b}–{order.ends_on:%-d %b}) stopped."
                ),
            )
            _mail_moderators(order, "stopped")
            stopped.append(order)
    return stopped


# ---------------------------------------------------------------------------
# Mail
# ---------------------------------------------------------------------------


def _mail_buyer(order, kind):
    from .tasks import email_buyer

    transaction.on_commit(lambda: email_buyer.enqueue(order.pk, kind))


def _mail_moderators(order, kind):
    if order.is_trial:
        return  # Nobody's money and no clock; the queue shows it.
    from .tasks import email_moderators

    transaction.on_commit(lambda: email_moderators.enqueue(order.pk, kind))
