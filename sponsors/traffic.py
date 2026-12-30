"""How much a sponsor can expect, from what this site has actually measured.

The front page's readers are counted every day, whether or not anything is
sponsored, on the same terms as a sponsor's own results (`results.is_reader`),
so the estimate and the result are the same kind of number. Emails come from
the last issue that went out.

Every figure is rounded down, and with less than a week of history there is no
estimate at all: someone is deciding whether to pay on the strength of it.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.db.models import F, Min, Sum
from django.utils import timezone

from .models import FrontPageDay
from .results import is_reader

logger = logging.getLogger("sponsors")

WINDOW_DAYS = 28
MIN_DAYS = 7


def record_front_page(request, *, unfiltered, ad_room):
    """Count one reader opening the front page.

    Two tallies because two things are sold: an ad shows on any first page
    with listings on it, filtered or not, while a promoted event is only sure
    to be on the unfiltered one.
    """
    if request.headers.get("HX-Request") or not is_reader(request):
        return
    changes = {}
    if unfiltered:
        changes["plain_views"] = F("plain_views") + 1
    if ad_room:
        changes["ad_views"] = F("ad_views") + 1
    if not changes:
        return
    today = timezone.localdate()
    try:
        with transaction.atomic():
            if not FrontPageDay.objects.filter(day=today).update(**changes):
                FrontPageDay.objects.get_or_create(day=today)
                FrontPageDay.objects.filter(day=today).update(**changes)
    except DatabaseError:
        logger.exception("could not count a front page view")


@dataclass
class Estimate:
    # None means not known, which is not the same as none.
    views: int | None = None
    emails: int | None = None
    basis_days: int = 0


def round_down(value):
    """1,287 as 1,200: two figures is all the precision an average has."""
    value = int(value)
    if value < 10:
        return value
    step = 10 ** (len(str(value)) - 2) if value >= 100 else 10
    return value // step * step


def _per_day(field):
    """(average a day, days it is based on), over up to four whole weeks.

    The day counting began was only partly counted, and so is today, so
    neither is used. A day with no row had no readers, and counts as zero.
    """
    today = timezone.localdate()
    began = FrontPageDay.objects.aggregate(day=Min("day"))["day"]
    if began is None:
        return None, 0
    start = max(began + timedelta(days=1), today - timedelta(days=WINDOW_DAYS))
    days = (today - start).days
    if days < MIN_DAYS:
        return None, 0
    total = FrontPageDay.objects.filter(day__gte=start, day__lt=today).aggregate(n=Sum(field))["n"]
    return (total or 0) / days, days


def readers_per_issue():
    """How many got the last issue, or who would get the first."""
    from digest.models import DigestDelivery, DigestRun, Subscriber

    run = DigestRun.objects.filter(finished_at__isnull=False).order_by("-send_date").first()
    if run is not None:
        sent = run.deliveries.filter(status=DigestDelivery.Status.SENT).count()
        if sent:
            return sent
    return Subscriber.objects.active().count() or None


def for_ad():
    average, days = _per_day("ad_views")
    return Estimate(views=None if average is None else round_down(average * 7), basis_days=days)


def for_newsletter():
    readers = readers_per_issue()
    return Estimate(emails=round_down(readers) if readers else None)


def for_promotion(event, first, last):
    """The front page over the run, and any issue the event would be in.

    An issue lists the seven days after it, so a promotion three weeks before
    a concert is not in that week's email and must not be sold as if it were.
    """
    average, days = _per_day("plain_views")
    length = (last - first).days + 1
    found = Estimate(
        views=None if average is None else round_down(average * length), basis_days=days
    )
    issues = issues_with(event, first, last)
    readers = readers_per_issue() if issues else None
    if readers:
        found.emails = round_down(readers * issues)
    return found


def issues_with(event, first, last):
    """How many weekly emails will carry this event between two days."""
    from core.models import SiteConfig

    config = SiteConfig.load()
    if not config.digest_enabled:
        return 0
    on = [
        (timezone.localdate(o.start), timezone.localdate(o.end or o.start))
        for o in event.upcoming_occurrences()
    ]
    issues, day = 0, first
    while day <= last:
        if day.weekday() == config.digest_weekday and any(
            start < day + timedelta(days=7) and end >= day for start, end in on
        ):
            issues += 1
        day += timedelta(days=1)
    return issues


def front_page_week():
    """The front page's weekly readers, for the page that says what is sold."""
    average, _days = _per_day("plain_views")
    return None if average is None else round_down(average * 7)
