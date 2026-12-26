"""What a listing sent by a program is, and how one becomes a submission.

The JSON API, the MCP tools and inbound email all take an event as a plain
dict and must agree about what a valid one is. The agreement is this module:
the dict is translated into what a browser would post and run through the
confirmation page's own `EventDraftForm` and `OccurrenceFormSet`, then saved
with `save_event_from_draft`, so a rule added to the form reaches every way
in at once. Two paths that validated separately would drift.

Nothing here knows about HTTP. Functions take dicts and model instances and
return `(result, errors)` or plain data; the callers decide whether a problem
is a 400, a tool error or a line in a reply email.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.utils import timezone
from django.urls import reverse

from events.duplicates import find_duplicates
from events.models import Category, Event

from .forms import MAX_OCCURRENCE_ROWS, EventDraftForm, OccurrenceFormSet
from .models import Submission, SubmissionMessage, SubmissionQuota
from .services import save_event_from_draft
from .sources import advice_for
from .tasks import enrich_submission

# The fields an agent may send, beyond `occurrences` and `categories`, which
# need translating. Anything else is refused by name: an agent that misspells
# `venue_adress` should hear about it, not publish a listing with no address.
TEXT_FIELDS = (
    "title", "summary", "description", "venue_name", "venue_address",
    "venue_city", "organizer_name", "price_note", "accessibility_notes",
    "keywords", "source_url", "ticket_url",
)
BOOLEAN_FIELDS = ("is_series", "is_free", "is_family_friendly")
OTHER_FIELDS = ("occurrences", "categories", "source_text", "note", "dry_run")
ACCEPTED_FIELDS = set(TEXT_FIELDS + BOOLEAN_FIELDS + OTHER_FIELDS)

# Matches the form's cap on pasted text, for the same reason.
MAX_SOURCE_TEXT = 10_000


def absolute(path):
    return f"{settings.SITE_BASE_URL.rstrip('/')}{path}"


class PayloadError(Exception):
    """The dict is not a listing at all: wrong shape, or a field nobody takes.

    Separate from validation errors, which are keyed by field. `extra` is
    whatever helps the sender fix it, such as the accepted field names.
    """

    def __init__(self, message, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra


def check_fields(payload, accepted):
    """Refuse anything but a dict holding only `accepted` keys."""
    if not isinstance(payload, dict):
        raise PayloadError("The body must be a JSON object.")
    unknown = sorted(set(payload) - set(accepted))
    if unknown:
        raise PayloadError(
            f"Unknown fields: {', '.join(unknown)}.", accepted=sorted(accepted)
        )


def check_payload(payload):
    """Raise PayloadError unless this dict has the shape of a listing."""
    check_fields(payload, ACCEPTED_FIELDS)
    for name in ("source_text", "note"):
        if not isinstance(payload.get(name, ""), str):
            raise PayloadError(f"'{name}' must be a string.")
    if len(payload.get("source_text", "")) > MAX_SOURCE_TEXT:
        raise PayloadError(
            f"'source_text' is limited to {MAX_SOURCE_TEXT} characters."
        )


def categories():
    return [
        {"slug": c.slug, "name": c.name}
        for c in Category.objects.filter(is_active=True)
    ]


def create(user, cleaned, payload, *, token=None):
    """A new submission from a validated listing, sent on to the moderators.

    Created already past enrichment: the draft is empty because nothing was
    extracted, and the event itself is what the moderator reviews.
    """
    with transaction.atomic():
        submission = Submission.objects.create(
            submitted_by=user,
            api_token=token,
            source_url=cleaned.get("source_url", ""),
            pasted_text=payload.get("source_text", ""),
            source_advice=advice_for(cleaned.get("source_url", "")),
            status=Submission.Status.AWAITING_SUBMITTER,
        )
        save(submission, cleaned, payload)
    return submission


class QuotaExceeded(Exception):
    """Today's cap on submissions, or on page reads, has been reached."""


def check_quota(user, *, reading=False):
    quota = SubmissionQuota.for_user(user)
    if not quota.may_submit():
        raise QuotaExceeded("You have reached today's submission limit.")
    if reading and not quota.may_enrich():
        raise QuotaExceeded("You have used today's page reads.")


def park(user, cleaned, payload, *, token=None):
    """A validated listing kept as a draft for its owner to confirm.

    For an agent whose owner is not a moderator. Nothing an agent wrote may
    reach the queue on its own say-so, so this stops exactly where a page
    read stops: `AWAITING_SUBMITTER`, no event, the details waiting on the
    confirmation page for a person to check and send. The draft is written
    in the extractor's shape so that page needs no second way of reading one.
    """
    draft = {
        name: cleaned[name]
        for name in TEXT_FIELDS + BOOLEAN_FIELDS
        if cleaned.get(name) not in (None, "")
    }
    draft["category_slugs"] = [c.slug for c in cleaned.get("categories") or []]
    draft["occurrences"] = [
        {
            key: _local_iso(row[key]) if key != "note" else row[key]
            for key in ("start", "end", "note")
            if row.get(key)
        }
        for row in cleaned["occurrences"]
    ]
    with transaction.atomic():
        submission = Submission.objects.create(
            submitted_by=user,
            api_token=token,
            source_url=cleaned.get("source_url", ""),
            pasted_text=payload.get("source_text", ""),
            source_advice=advice_for(cleaned.get("source_url", "")),
            status=Submission.Status.AWAITING_SUBMITTER,
            draft=draft,
            enrichment_message="Drafted by your agent. Check it before sending.",
        )
        note = payload.get("note", "").strip()
        if note:
            SubmissionMessage.objects.create(
                submission=submission, author=user, body=note
            )
    return submission


def _local_iso(value):
    return timezone.localtime(value).replace(tzinfo=None).isoformat(timespec="minutes")


def extract(user, payload, *, token=None):
    """Have the site read a page; the result parks for whoever asked to check."""
    check_fields(payload, {"url", "source_text"})
    url = payload.get("url", "")
    text = payload.get("source_text", "")
    if not isinstance(url, str) or not isinstance(text, str):
        raise PayloadError("'url' and 'source_text' must be strings.")
    url, text = url.strip(), text.strip()
    if not (url or text):
        raise PayloadError("Send a 'url' to read, or the event's 'source_text'.")
    if url:
        try:
            URLValidator(schemes=["http", "https"])(url)
        except ValidationError:
            raise PayloadError("'url' must be an http or https link.") from None
    if len(text) > MAX_SOURCE_TEXT:
        raise PayloadError(
            f"'source_text' is limited to {MAX_SOURCE_TEXT} characters."
        )
    check_quota(user, reading=True)

    submission = Submission.objects.create(
        submitted_by=user,
        api_token=token,
        source_url=url,
        pasted_text=text,
        source_advice=advice_for(url),
        status=Submission.Status.NEW,
    )
    enrich_submission.enqueue(submission.pk)
    return submission


def resubmit(submission, cleaned, payload):
    """Send the whole listing again for a submission waiting on its owner."""
    with transaction.atomic():
        if "source_text" in payload:
            submission.pasted_text = payload["source_text"]
            submission.save(update_fields=["pasted_text", "updated_at"])
        save(submission, cleaned, payload)
    return submission


def validate(payload):
    """Run the payload through the confirmation page's own form and formset.

    Returns (cleaned data, None) or (None, errors). The payload is translated
    into what a browser would post, rather than validated separately, so the
    two paths cannot disagree about what a valid listing is.
    """
    errors = {}

    data = {}
    for name in TEXT_FIELDS:
        value = payload.get(name)
        if value is None:
            continue
        # A list of words is the natural JSON for keywords, so take it as well
        # as the form's comma-separated string.
        if (
            name == "keywords"
            and isinstance(value, list)
            and all(isinstance(item, str) for item in value)
        ):
            value = ", ".join(value)
        if not isinstance(value, str):
            errors[name] = ["Must be a string."]
            continue
        data[name] = value
    for name in BOOLEAN_FIELDS:
        value = payload.get(name, False)
        if not isinstance(value, bool):
            errors[name] = ["Must be true or false."]
        elif value:
            # A checkbox posts something when ticked and nothing when not.
            data[name] = "on"

    slugs = payload.get("categories") or []
    if not isinstance(slugs, list) or not all(isinstance(s, str) for s in slugs):
        errors["categories"] = ["Must be a list of category slugs."]
    else:
        found = dict(
            Category.objects.filter(slug__in=slugs, is_active=True).values_list(
                "slug", "pk"
            )
        )
        missing = [s for s in slugs if s not in found]
        if missing:
            errors["categories"] = [
                f"Unknown category: {', '.join(missing)}. "
                "See the categories endpoint for the list."
            ]
        data["categories"] = [str(found[s]) for s in slugs if s in found]

    rows = payload.get("occurrences")
    if not isinstance(rows, list) or not rows:
        errors["occurrences"] = ["Give at least one date: [{\"start\": ...}]."]
        rows = []
    elif len(rows) > MAX_OCCURRENCE_ROWS:
        # The formset's max_num only limits the rows it renders; bound data
        # beyond it would be accepted without validate_max.
        errors["occurrences"] = [f"No more than {MAX_OCCURRENCE_ROWS} dates."]
        rows = []
    elif not all(isinstance(row, dict) for row in rows):
        errors["occurrences"] = ["Each date must be an object with a 'start'."]
        rows = []

    dates_data = {
        "dates-TOTAL_FORMS": str(len(rows)),
        "dates-INITIAL_FORMS": "0",
        "dates-MIN_NUM_FORMS": "0",
        "dates-MAX_NUM_FORMS": str(MAX_OCCURRENCE_ROWS),
    }
    for index, row in enumerate(rows):
        for key in ("start", "end", "note"):
            value = row.get(key)
            if value is not None:
                dates_data[f"dates-{index}-{key}"] = str(value)

    # The form's URL fields also take ftp:, which no listing needs and a
    # reader should never be sent to.
    for name in ("source_url", "ticket_url"):
        if data.get(name, "").strip() and name not in errors:
            try:
                URLValidator(schemes=["http", "https"])(data[name].strip())
            except ValidationError:
                errors[name] = ["Must be an http or https link."]

    form = EventDraftForm(data)
    dates = OccurrenceFormSet(dates_data, prefix="dates")

    if not form.is_valid():
        for name, messages in form.errors.items():
            errors.setdefault(name, []).extend(messages)
    if rows and not dates.is_valid():
        row_errors = {
            str(index): row
            for index, row in enumerate(dates.errors)
            if row
        }
        if row_errors:
            errors["occurrences_rows"] = row_errors
        if dates.non_form_errors():
            errors.setdefault("occurrences", []).extend(dates.non_form_errors())

    if errors:
        return None, errors
    return {**form.cleaned_data, "occurrences": dates.dates()}, None


def save(submission, cleaned, payload):
    note = payload.get("note", "").strip()
    if note:
        SubmissionMessage.objects.create(
            submission=submission, author=submission.submitted_by, body=note
        )
    save_event_from_draft(submission, cleaned)
    submission.refresh_from_db()


def duplicates(cleaned, exclude=None):
    matches = find_duplicates(
        cleaned["title"],
        cleaned.get("source_url", ""),
        [(row["start"], row.get("end")) for row in cleaned["occurrences"]],
        exclude_pk=exclude,
    )
    return [
        {
            "title": match["event"].title,
            "status": match["event"].status,
            "reason": match["reason"],
            "url": event_url(match["event"]),
        }
        for match in matches
    ]


def event_url(event):
    """The public page, only once there is one to see."""
    if event.status != Event.Status.PUBLISHED:
        return None
    return absolute(reverse("event_detail", args=[event.slug]))


def submissions_left(user):
    quota = SubmissionQuota.for_user(user)
    if quota.is_exempt:
        return None
    return max(quota.submissions_per_day - quota.submissions_today(), 0)


def submission_json(submission):
    event = submission.event
    body = {
        "id": submission.pk,
        "status": submission.status,
        "status_display": submission.get_status_display(),
        "title": submission.display_title,
        "created_at": submission.created_at.isoformat(),
        "decision_note": submission.decision_note,
        "event": event and {
            "status": event.status,
            "url": event_url(event),
        },
        "messages": [
            {
                "from": "moderator" if m.is_from_moderator else "submitter",
                "body": m.body,
                "created_at": m.created_at.isoformat(),
            }
            for m in submission.messages.all()
        ],
        "review_url": absolute(reverse("submission_detail", args=[submission.pk])),
        "api": absolute(reverse("api_submission", args=[submission.pk])),
    }
    if submission.status in {Submission.Status.NEW, Submission.Status.ENRICHING}:
        body["next"] = (
            "The site is reading the page. Poll this submission's 'api' URL; "
            "a read can take several minutes."
        )
    elif submission.status == Submission.Status.AWAITING_SUBMITTER and not event:
        body["extraction"] = {
            "failed": submission.enrichment_failed,
            "message": submission.enrichment_message,
            # What the model was unsure of, for the agent rather than the
            # listing: posted back as a field it would be refused.
            "notes": (submission.draft or {}).get("notes_for_submitter", ""),
            "listing": listing_from_draft(submission),
        }
        body["next"] = (
            "Check extraction.listing against the page, correct it, and POST "
            "it to this submission's 'api' URL to send it to the moderators. "
            "Nothing is queued until you do."
        )
    return body


def listing_from_draft(submission):
    """An extracted draft in the shape the submit endpoints take.

    So the agent's confirmation is a round trip: read it, fix it, post it
    back. Fields the draft has but a listing does not (prices, ages, the
    image) are left out rather than refused on the way back in.
    """
    draft = submission.draft or {}
    listing = {
        name: draft[name]
        for name in TEXT_FIELDS + BOOLEAN_FIELDS
        if draft.get(name) not in (None, "")
    }
    # An extraction says what a page contains, never where it was.
    if submission.source_url:
        listing.setdefault("source_url", submission.source_url)
    slugs = draft.get("category_slugs") or []
    listing["categories"] = list(
        Category.objects.filter(slug__in=slugs, is_active=True).values_list(
            "slug", flat=True
        )
    )
    listing["occurrences"] = [
        {key: row[key] for key in ("start", "end", "note") if row.get(key)}
        for row in draft.get("occurrences") or []
        if row.get("start")
    ]
    return listing
