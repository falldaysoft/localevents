"""Paid placements: what is for sale, and each purchase.

Every purchase is held, not charged, until a moderator approves it. Stripe
Checkout runs with `capture_method=manual`, so the buyer's card is authorised
when they pay and only captured on approval; a rejection releases the hold.
Nobody is refunded, because nobody was charged — and the processing fee that
Stripe keeps on a refund is never spent on a placement the site turned down.

The catch is that a card hold lasts about seven days. An order that waits
longer than that lapses on Stripe's side and cannot be approved, which is
why the queue shows each order's deadline and housekeeping warns before it.
"""

import hashlib
import json
import secrets
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone

from core.limits import URL_MAX_LENGTH
from core.models import SingletonModel

from . import crypto

# Stripe's own figure for online card payments is seven days. A day short of
# it, so an approval pressed in the last hours is not racing the expiry.
HOLD_DAYS = 6
# When the queue starts calling an order urgent and housekeeping mails the
# moderators about it.
HOLD_WARNING = timedelta(days=2)


class SponsorConfig(SingletonModel):
    """Prices, limits and the Stripe account, editable without a redeploy.

    The Stripe keys are here rather than in the environment so that they never
    pass through a deploy or a CI variable. They are encrypted with a key
    derived from `SECRET_KEY` (see `sponsors.crypto`), never shown again once
    saved, and the admin for this model is superuser-only: whoever holds the
    secret key can move money.
    """

    enabled = models.BooleanField(
        default=False,
        verbose_name="sponsorships on sale",
        help_text="Off: the Promote buttons and the sponsor page are hidden and "
        "nothing new can be bought. Placements already approved keep running.",
    )

    stripe_secret_key_enc = models.TextField(blank=True, editable=False)
    stripe_webhook_secret_enc = models.TextField(blank=True, editable=False)
    stripe_webhook_endpoint_id = models.CharField(
        max_length=100, blank=True, editable=False
    )
    moderator_trial = models.BooleanField(
        default=False, verbose_name="let moderators try it first",
        help_text="While sponsorships are off, moderators can book and approve "
        "them as a trial. No card is asked for, and only moderators see the "
        "result. Does nothing once sponsorships are on sale.",
    )
    stripe_account_name = models.CharField(
        max_length=200, blank=True, editable=False,
        help_text="As Stripe reported it on the last connection test.",
    )

    currency = models.CharField(
        max_length=3, default="cad",
        help_text="Three-letter ISO code, lower case, e.g. cad or usd.",
    )
    automatic_tax = models.BooleanField(
        default=False,
        verbose_name="charge sales tax with Stripe Tax",
        help_text="Stripe works out the tax from the buyer's address and adds "
        "it at checkout. Turn on only once Stripe Tax is set up, with your "
        "registrations, in the Stripe dashboard — otherwise checkout fails.",
    )
    tax_code = models.CharField(
        max_length=40, blank=True,
        help_text="Optional Stripe product tax code (txcd_…). Blank uses the "
        "default from your Stripe Tax settings.",
    )

    promote_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("25.00"),
        verbose_name="promote an event: price",
        help_text="Before tax, for one promotion. 0 gives them away, with no card asked for.",
    )
    promote_max_days = models.PositiveSmallIntegerField(
        default=14, validators=[MinValueValidator(1)],
        verbose_name="promote an event: longest run (days)",
    )
    promote_daily_slots = models.PositiveSmallIntegerField(
        default=2, validators=[MinValueValidator(1)],
        verbose_name="promote an event: promotions per day",
        help_text="How many sponsored events may run on the same day. Keeps "
        "paid placements rare enough to leave room for your own picks.",
    )

    # Each of the two below is its own switch, off until someone turns it on:
    # a site already selling promotions must not start selling something else
    # because it was upgraded.
    newsletter_enabled = models.BooleanField(
        default=False,
        verbose_name="sell the weekly email's sponsor spot",
        help_text="One sponsor per issue. Also needs the weekly email switched on.",
    )
    newsletter_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("50.00"),
        verbose_name="weekly email sponsor: price per issue",
        help_text="Before tax. 0 gives them away, with no card asked for.",
    )
    ad_enabled = models.BooleanField(
        default=False, verbose_name="sell front page ads",
        help_text="A picture, a headline and a link, among the listings on "
        "the front page for a week.",
    )
    ad_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("40.00"),
        verbose_name="front page ad: price per week",
        help_text="Before tax. 0 gives them away, with no card asked for.",
    )
    ad_weekly_slots = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(3)],
        verbose_name="front page ad: ads per week",
        help_text="How many ads may share the front page in one week, up to 3.",
    )
    weeks_ahead = models.PositiveSmallIntegerField(
        default=8, validators=[MinValueValidator(1), MaxValueValidator(26)],
        verbose_name="weeks on the booking calendar",
        help_text="How far ahead the weekly email and front page ads can be booked.",
    )
    max_bookings = models.PositiveSmallIntegerField(
        default=2, validators=[MinValueValidator(1)],
        verbose_name="bookings per advertiser",
        help_text="How many of each kind one advertiser can have booked or running at a "
        "time. Leaves room for others, and for a new price to take effect.",
    )
    house_ads = models.BooleanField(
        default=True, verbose_name="invite advertisers into empty spots",
        help_text="A small “Your business here” among the listings in a week "
        "with no ad booked, and a line at the foot of a weekly email with no "
        "sponsor. Only for what is on sale, and never on a search.",
    )
    terms_page = models.ForeignKey(
        "content.Page", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name="sponsor terms page",
        help_text="A published page to use as the terms buyers agree to. Blank "
        "uses the built-in terms.",
    )

    class Meta:
        verbose_name = "sponsorship settings"
        verbose_name_plural = "sponsorship settings"

    def __str__(self):
        return "Sponsorship settings"

    @property
    def stripe_secret_key(self):
        return crypto.decrypt(self.stripe_secret_key_enc)

    @stripe_secret_key.setter
    def stripe_secret_key(self, value):
        self.stripe_secret_key_enc = crypto.encrypt(value)

    @property
    def stripe_webhook_secret(self):
        return crypto.decrypt(self.stripe_webhook_secret_enc)

    @stripe_webhook_secret.setter
    def stripe_webhook_secret(self, value):
        self.stripe_webhook_secret_enc = crypto.encrypt(value)

    @property
    def stripe_ready(self):
        """A key and a webhook: enough to take a payment and hear about it."""
        return bool(self.stripe_secret_key and self.stripe_webhook_secret)

    # Set by `load_for`, for one person's visit; never stored.
    trial = False

    @classmethod
    def load_for(cls, user):
        """The settings as `user` meets them: open, closed, or on trial."""
        config = cls.load()
        config.trial = bool(
            config.moderator_trial and not config.on_sale
            and getattr(user, "is_authenticated", False) and user.is_moderator
        )
        return config

    @property
    def on_sale(self):
        return self.trial or (self.enabled and self.stripe_ready)

    def sells(self, product):
        """Is this one product on sale right now?"""
        if not self.on_sale:
            return False
        if product == SponsorOrder.Product.NEWSLETTER:
            from core.models import SiteConfig

            # Selling a spot in an email nobody is sent would take money for
            # nothing, so the weekly email's own switch counts too.
            # A trial shows everything there is to switch on.
            return (self.newsletter_enabled or self.trial) and SiteConfig.load().digest_enabled
        if product == SponsorOrder.Product.TIMELINE_AD:
            return self.ad_enabled or self.trial
        return True

    def price_of(self, product):
        return {
            SponsorOrder.Product.PROMOTE_EVENT: self.promote_price,
            SponsorOrder.Product.NEWSLETTER: self.newsletter_price,
            SponsorOrder.Product.TIMELINE_AD: self.ad_price,
        }[product]

    def weekly_slots(self, product):
        """How many of a weekly product fit in one week."""
        return 1 if product == SponsorOrder.Product.NEWSLETTER else self.ad_weekly_slots

    @property
    def test_mode(self):
        key = self.stripe_secret_key
        return key.startswith(("sk_test_", "rk_test_"))

    @property
    def key_hint(self):
        """Enough of the stored key to recognise it, never enough to use it."""
        if not self.stripe_secret_key_enc:
            return "none stored"
        key = self.stripe_secret_key
        if not key:
            return "stored, but unreadable — SECRET_KEY has changed; paste it again"
        mode = "test" if self.test_mode else "live"
        return f"{mode} key ending …{key[-4:]}"


class SponsorOrderQuerySet(models.QuerySet):
    # A moderator's trial takes no slot and never runs in public, so the three
    # questions everything else is built on leave it out unless asked.

    def awaiting_review(self):
        return self.filter(status=SponsorOrder.Status.AWAITING_REVIEW)

    def holding_a_slot(self, trial=False):
        """Orders that count against a day's limit: approved, or about to be."""
        return self.filter(
            is_trial=trial,
            status__in=[
                SponsorOrder.Status.AWAITING_REVIEW,
                SponsorOrder.Status.PROCESSING,
                SponsorOrder.Status.APPROVED,
            ]
        )

    def approved_or_approving(self):
        return self.filter(is_trial=False).filter(
            models.Q(status=SponsorOrder.Status.APPROVED)
            | models.Q(
                status=SponsorOrder.Status.PROCESSING,
                pending_status=SponsorOrder.Status.APPROVED,
            )
        )

    def overlapping(self, first, last):
        return self.filter(starts_on__lte=last, ends_on__gte=first)

    def running_on(self, day, trial=False):
        """What is running that day; `trial` adds what only moderators see."""
        orders = self if trial else self.filter(is_trial=False)
        return orders.filter(
            status=SponsorOrder.Status.APPROVED, starts_on__lte=day, ends_on__gte=day
        )


class SponsorOrder(models.Model):
    """One purchase, from checkout to the end of its run."""

    class Product(models.TextChoices):
        PROMOTE_EVENT = "promote_event", "Promote an event"
        # Both are sold by the week, Monday to Sunday, and both carry the
        # buyer's own words rather than a listing's.
        NEWSLETTER = "newsletter", "Weekly email sponsor"
        TIMELINE_AD = "timeline_ad", "Front page ad"

    class Status(models.TextChoices):
        # Being written: the buyer is looking at how it would appear, and
        # nobody else can see it. No money and no slot is involved yet.
        DRAFT = "draft", "Draft"
        # Sent to Stripe Checkout and not back yet.
        CHECKOUT = "checkout", "At checkout"
        # Card held; a moderator decides.
        AWAITING_REVIEW = "awaiting_review", "Awaiting review"
        # A decision is recorded and its Stripe call is under way, or was
        # interrupted; `pending_status` says where it is heading. See the
        # "Money calls" note in services.py.
        PROCESSING = "processing", "Being processed"
        # Charged. Runs between starts_on and ends_on.
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Not accepted"
        # The buyer called it off before a decision.
        WITHDRAWN = "withdrawn", "Withdrawn"
        # Checkout was never finished.
        ABANDONED = "abandoned", "Not completed"
        # The hold ran out before anyone decided.
        LAPSED = "lapsed", "Lapsed"
        # Approved, charged, then refunded from the Stripe dashboard.
        REFUNDED = "refunded", "Refunded"
        # Approved and charged, then the event left the site, so the
        # placement stopped early. Refunded or not is the editor's call.
        STOPPED = "stopped", "Stopped early"

    product = models.CharField(
        max_length=20, choices=Product.choices, default=Product.PROMOTE_EVENT
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.CHECKOUT
    )
    pending_status = models.CharField(
        max_length=20, choices=Status.choices, blank=True,
        help_text="While processing: the status the decision is heading to.",
    )
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="sponsor_orders",
    )
    event = models.ForeignKey(
        "events.Event", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="sponsor_orders",
    )
    starts_on = models.DateField()
    ends_on = models.DateField()
    buyer_note = models.TextField(
        blank=True, help_text="Anything the buyer wanted the editor to know."
    )

    # What a weekly placement says. Blank on a promotion, which shows the
    # listing itself. The picture is a row of its own (SponsorImage).
    headline = models.CharField(max_length=80, blank=True)
    body = models.CharField(max_length=240, blank=True)
    link_url = models.URLField(max_length=URL_MAX_LENGTH, blank=True)
    image_alt = models.CharField(max_length=200, blank=True)

    currency = models.CharField(max_length=3)
    amount = models.DecimalField(
        max_digits=8, decimal_places=2, help_text="Before tax."
    )
    tax_amount = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    total = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="What the card was held for, tax included.",
    )
    # Before any code. Null on orders from before there were codes.
    list_price = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    code = models.ForeignKey(
        "SponsorCode", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="orders",
    )
    livemode = models.BooleanField(default=False)
    is_trial = models.BooleanField(
        default=False, help_text="Made by a moderator trying it out before it "
        "was on sale. Free, and shown only to moderators.",
    )

    stripe_checkout_session_id = models.CharField(
        max_length=255, blank=True, db_index=True
    )
    stripe_payment_intent_id = models.CharField(
        max_length=255, blank=True, db_index=True
    )

    authorized_at = models.DateTimeField(null=True, blank=True)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    hold_warned_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
    )
    decision_note = models.TextField(
        blank=True, help_text="Sent to the buyer with the decision."
    )

    # The first day this order's results were counted from, when that is not
    # its first day: it was already running when counting was introduced.
    measured_from = models.DateField(null=True, blank=True)
    # When its end was dealt with: the buyer's summary, or the moderators'
    # warning that a paid email never went out.
    results_sent_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SponsorOrderQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "starts_on", "ends_on"])]
        # Approving charges a card, so it is its own grant rather than part
        # of being a moderator: every moderator sees the queue, and only
        # those given this (superusers have it already) decide.
        permissions = [
            ("approve_sponsororder", "Can approve and charge, or reject, sponsorships"),
        ]

    def __str__(self):
        return f"{self.get_product_display()} #{self.pk}{' (trial)' if self.is_trial else ''}"

    @property
    def days(self):
        return (self.ends_on - self.starts_on).days + 1

    @property
    def hold_urgent(self):
        return (
            self.status == self.Status.AWAITING_REVIEW
            and self.hold_expires_at is not None
            and self.hold_expires_at - timezone.now() <= HOLD_WARNING
        )

    @property
    def is_running(self):
        today = timezone.localdate()
        return (
            self.status == self.Status.APPROVED
            and self.starts_on <= today <= self.ends_on
        )

    @property
    def is_free(self):
        """Given away, so there is no card, no hold and nothing in Stripe."""
        return self.amount == 0 and not self.stripe_payment_intent_id

    @property
    def noun(self):
        """What the buyer would call it."""
        return {
            self.Product.NEWSLETTER: "message", self.Product.TIMELINE_AD: "ad",
        }.get(self.product, "promotion")

    @property
    def is_weekly(self):
        return self.product in (self.Product.NEWSLETTER, self.Product.TIMELINE_AD)

    @property
    def is_newsletter(self):
        return self.product == self.Product.NEWSLETTER

    @property
    def has_started(self):
        return self.starts_on <= timezone.localdate()

    @property
    def issue_date(self):
        """The day the sponsored email is due out; None for anything else."""
        from .services import issue_date

        return issue_date(self.starts_on) if self.is_newsletter else None

    @property
    def results_from(self):
        """An email's week starts on Monday, but there is nothing to count
        until it is sent, and a table of zeros reads as a failure."""
        return self.issue_date or self.starts_on

    @property
    def has_results(self):
        """Did this ever run? Only then is there anything to report."""
        return self.results_from <= timezone.localdate() and self.status in (
            self.Status.APPROVED, self.Status.STOPPED, self.Status.REFUNDED,
        )

    @property
    def can_stop(self):
        return self.status == self.Status.APPROVED and self.ends_on >= timezone.localdate()

    @property
    def link_host(self):
        """The bare domain, so a reader sees where a link goes before pressing."""
        return (urlsplit(self.link_url).hostname or "").removeprefix("www.")

    @property
    def content_key(self):
        """Changes whenever what readers would see does.

        Sent with the Approve button, so that what gets approved is what the
        moderator read. Empty for a promotion: its listing was moderated
        already and the buyer cannot change it here.
        """
        if not self.is_weekly:
            return ""
        picture = SponsorImage.objects.filter(order=self).values_list("checksum", flat=True).first()
        parts = [self.headline, self.body, self.link_url, picture or ""]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]

    @property
    def image_url(self):
        return reverse("sponsor_image", args=[self.pk])

    @property
    def description(self):
        if self.event_id:
            return f"Sponsored listing: {self.event.title}"
        if self.headline:
            return f"{self.get_product_display()}: {self.headline}"
        return self.get_product_display()

    def mark_authorized(self, now=None):
        now = now or timezone.now()
        self.status = self.Status.AWAITING_REVIEW
        self.authorized_at = now
        self.hold_expires_at = now + timedelta(days=HOLD_DAYS)


def new_code():
    """Easy to read out: no letters or digits that pass for one another."""
    return "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(8))


class SponsorCode(models.Model):
    """A free placement or a discount, to hand to someone.

    One shop's free week, starter credits (several uses each), or a giveaway
    (many people, once each). A free order skips the card and Stripe entirely,
    and is reviewed like any other.
    """

    code = models.CharField(
        max_length=30, unique=True, default=new_code,
        help_text="What people type, or follow in the link. Capitals and spaces don't matter.",
    )
    percent_off = models.PositiveSmallIntegerField(
        default=100, validators=[MinValueValidator(1), MaxValueValidator(100)],
        help_text="100 is free, with no card asked for.",
    )
    product = models.CharField(
        max_length=20, choices=SponsorOrder.Product.choices, blank=True,
        help_text="Blank works for anything on sale.",
    )
    max_uses = models.PositiveIntegerField(
        null=True, blank=True, default=1, verbose_name="uses in all",
        help_text="Blank for no limit.",
    )
    uses_per_person = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1)],
        help_text="More than one makes it a set of credits.",
    )
    expires_on = models.DateField(
        null=True, blank=True, help_text="The last day it can be used. Blank for no end.",
    )
    is_active = models.BooleanField(default=True, verbose_name="active")
    note = models.CharField(
        max_length=200, blank=True, help_text="Who it's for. Only seen here.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "promo code"

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.code = "".join(self.code.split()).upper()
        super().save(*args, **kwargs)

    @property
    def is_live(self):
        return self.is_active and (
            self.expires_on is None or self.expires_on >= timezone.localdate()
        )


class SponsorImage(models.Model):
    """A front page ad's picture, normalised by `content.images` like any upload.

    Not a row in the media library: that serves every image to anyone who
    guesses its number, and this one was uploaded by a stranger and nobody has
    approved it yet. `views.ad_image` decides who may see it. Its own table
    rather than a column on the order, so that no list of orders can load
    the bytes by accident.
    """

    order = models.OneToOneField(
        SponsorOrder, on_delete=models.CASCADE, related_name="image"
    )
    data = models.BinaryField(editable=False)
    content_type = models.CharField(max_length=40, editable=False)
    checksum = models.CharField(max_length=64, editable=False)

    def __str__(self):
        return f"Picture for order {self.order_id}"


class SponsorStat(models.Model):
    """One placement's views and clicks in one place on one local day.

    Totals only. Who looked is never stored, so there is nothing here to leak
    and nothing to ask a reader's consent for. Emails sent are not counted
    here: `DigestDelivery.sponsor_orders` already says exactly which emails
    carried the placement.
    """

    class Surface(models.TextChoices):
        SITE = "site", "On the site"
        EMAIL = "email", "In the weekly email"

    order = models.ForeignKey(
        SponsorOrder, on_delete=models.CASCADE, related_name="stats"
    )
    day = models.DateField()
    surface = models.CharField(max_length=10, choices=Surface.choices)
    views = models.PositiveIntegerField(default=0)
    clicks = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["day", "surface"]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "day", "surface"], name="one_stat_per_order_day_surface"
            )
        ]

    def __str__(self):
        return f"{self.order_id} {self.day} {self.surface}"


class FrontPageDay(models.Model):
    """How many readers opened the front page on one day; see `traffic`."""

    day = models.DateField(unique=True)
    plain_views = models.PositiveIntegerField(default=0)
    ad_views = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-day"]

    def __str__(self):
        return f"{self.day}: {self.plain_views}"
