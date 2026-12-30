"""What a sponsor got for their money: counting it, and adding it up.

Three figures, each chosen because it can be stood behind:

- **Times shown** is full page loads that had the placement on them. A search
  box that refetches as someone types is one reader looking once, so those
  partial reloads are not counted.
- **Emails sent** comes from the deliveries themselves. Opens are not
  measured: that takes a hidden image that reports on each reader, and mail
  apps that fetch every image for privacy make the figure meaningless anyway.
- **Clicks** go through `/sponsor/go/`, once per reader per hour.

Crawlers, link previews, moderators and the sponsor themselves are left out
of all of them. An undercount is a fair thing to show someone who paid; an
overcount is not. No reader is recorded, only totals (see `SponsorStat`).
"""

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta

from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Count, F, Sum
from django.utils import timezone

from events.interest import client_ip

from .models import SponsorOrder, SponsorStat

logger = logging.getLogger("sponsors")

Surface = SponsorStat.Surface

# Things that fetch pages and are not somebody reading one. Unlike the star,
# which hides behind a POST, a page view and a link are plain GETs that every
# crawler and chat preview makes, so here the name it gives has to do.
_NOT_A_READER = re.compile(
    r"bot|crawl|spider|slurp|preview|facebookexternalhit|embedly|monitor|"
    r"scan|headless|curl|wget|python|httpx|go-http|java/|okhttp",
    re.IGNORECASE,
)
CLICK_WINDOW = 60 * 60


def is_reader(request):
    agent = request.headers.get("User-Agent", "")
    purpose = request.headers.get("Sec-Purpose", "") + request.headers.get("Purpose", "")
    return (
        request.method == "GET"
        and bool(agent)
        and not _NOT_A_READER.search(agent)
        and "prefetch" not in purpose
        and not getattr(request.user, "is_moderator", False)
    )


def _add(order_id, surface, **amounts):
    """Add to today's row. A count is never worth an error page to a reader."""
    key = {"order_id": order_id, "day": timezone.localdate(), "surface": surface}
    changes = {name: F(name) + n for name, n in amounts.items()}
    try:
        with transaction.atomic():
            if not SponsorStat.objects.filter(**key).update(**changes):
                SponsorStat.objects.get_or_create(**key)
                SponsorStat.objects.filter(**key).update(**changes)
    except DatabaseError:
        logger.exception("could not count %s for sponsor order %s", amounts, order_id)


def record_page(request, listing, ads=()):
    """Count one view of every paid placement on the page being rendered."""
    if request.headers.get("HX-Request") or not is_reader(request):
        return
    ids = {e.sponsor_order_id for e in listing["featured"] if getattr(e, "is_sponsored", False)}
    ids |= {ad.pk for ad in ads}
    if not ids:
        return
    if request.user.is_authenticated:
        ids -= set(
            SponsorOrder.objects.filter(pk__in=ids, buyer=request.user).values_list("pk", flat=True)
        )
    for order_id in ids:
        _add(order_id, Surface.SITE, views=1)


def record_click(request, order, surface):
    if not is_reader(request) or order.buyer_id == request.user.pk:
        return
    # Hashed because a cache key is still somewhere an address would sit.
    who = hashlib.sha256(
        f"{client_ip(request)}|{request.headers.get('User-Agent', '')}".encode()
    ).hexdigest()
    if cache.add(f"sponsor-click:{order.pk}:{who}", 1, timeout=CLICK_WINDOW):
        _add(order.pk, surface, clicks=1)


# ---------------------------------------------------------------------------
# Adding it up
# ---------------------------------------------------------------------------


@dataclass
class Results:
    views: int = 0
    emails: int = 0
    site_clicks: int = 0
    email_clicks: int = 0
    # Readers who starred a promoted event during its run; None for an ad.
    interested: int | None = None
    days: list = field(default_factory=list)

    @property
    def clicks(self):
        return self.site_clicks + self.email_clicks

    @property
    def shown(self):
        return self.views + self.emails

    @property
    def rate(self):
        """Clicks per hundred times shown or sent, or None with nothing shown."""
        return round(100 * self.clicks / self.shown, 1) if self.shown else None


def _sent(order_ids):
    from digest.models import DigestDelivery

    return DigestDelivery.objects.filter(
        sponsor_orders__in=order_ids, status=DigestDelivery.Status.SENT
    )


def emails_sent(order):
    return _sent([order.pk]).count()


def for_orders(orders):
    """{order id: Results} without the day-by-day rows, in two queries."""
    results = {o.pk: Results() for o in orders}
    for row in (
        SponsorStat.objects.filter(order__in=results).order_by()
        .values("order_id", "surface").annotate(v=Sum("views"), c=Sum("clicks"))
    ):
        found = results[row["order_id"]]
        found.views += row["v"]
        if row["surface"] == Surface.EMAIL:
            found.email_clicks += row["c"]
        else:
            found.site_clicks += row["c"]
    for row in (
        _sent(list(results)).order_by().values("sponsor_orders").annotate(n=Count("pk"))
    ):
        # The join can bring along another buyer's placement in the same email.
        if row["sponsor_orders"] in results:
            results[row["sponsor_orders"]].emails = row["n"]
    return results


def for_order(order):
    """Everything known about one placement, day by day up to today."""
    found = for_orders([order])[order.pk]
    if order.event_id:
        found.interested = order.event.interests.filter(
            created_at__date__gte=order.starts_on, created_at__date__lte=order.ends_on
        ).count()

    rows = {}
    def row(day):
        return rows.setdefault(day, {"day": day, "views": 0, "emails": 0, "clicks": 0})

    for stat in order.stats.all():
        row(stat.day)["views"] += stat.views
        row(stat.day)["clicks"] += stat.clicks
    for sent in (
        _sent([order.pk]).order_by().values("run__send_date").annotate(n=Count("pk"))
    ):
        row(sent["run__send_date"])["emails"] += sent["n"]

    if order.has_results:
        # Quiet days are shown as zeros: a gap would read as a fault. A late
        # click on last week's email can fall after the end, and is kept.
        first = max(order.results_from, order.measured_from or order.results_from)
        last = min(order.ends_on, timezone.localdate())
        if order.status != SponsorOrder.Status.APPROVED:
            last = min(last, timezone.localdate(order.updated_at))
        while first <= last:
            row(first)
            first += timedelta(days=1)
    found.days = [rows[day] for day in sorted(rows)]
    return found


def total(results):
    """One Results summing many, for the summary page."""
    summed = Results()
    for r in results:
        summed.views += r.views
        summed.emails += r.emails
        summed.site_clicks += r.site_clicks
        summed.email_clicks += r.email_clicks
    return summed
