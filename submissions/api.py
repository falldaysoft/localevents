"""The submitter's path for agents: JSON in, a pending listing out.

An agent scouting a council calendar used to drive `/submit/` through a
browser, typing into form fields by their position on the page — slow, and
broken by any change to the template. This takes the same fields as JSON and
sends them through the same `EventDraftForm`, `OccurrenceFormSet` and
`save_event_from_draft` the confirmation page uses, so every rule a person
filling the form meets (the all-past-dates guard, end after start, no date
listed twice, the daily cap) applies here unchanged.

A submission here skips enrichment: the agent has already read the page, and
paying a model to read it again would buy nothing. It follows that nobody
confirmed these details on the site the way a submitter confirms an
extraction, so the moderator is told which key sent each one
(`Submission.api_token`) and the agent may attach the text it read
(`source_text`) for them to check against. An agent with only a link uses
`extract` instead, which is the web form's enrichment step and leaves the
agent to confirm the result.

Authentication is a bearer token read by `token_required` below, and only
there. Only a moderator's token works here, whatever its scopes — an
ordinary account's agent goes through /mcp/, which stops it at a draft.
Every view is csrf_exempt, so a browser session must never be enough —
otherwise any page on the internet could post listings as whoever happened to
be signed in.
"""

import json
from functools import wraps

from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from accounts.models import ApiToken
from . import listing
from .forms import MAX_OCCURRENCE_ROWS
from .listing import ACCEPTED_FIELDS, MAX_SOURCE_TEXT, PayloadError, QuotaExceeded
from .models import Submission
from .services import CannotWithdraw, withdraw

def _error(status, message, **extra):
    return JsonResponse({"error": message, **extra}, status=status)


def _payload(request, check=listing.check_payload):
    """The request body as a dict, or a 400 saying what is wrong with it."""
    try:
        payload = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None, _error(400, "The body must be JSON.")
    try:
        check(payload)
    except PayloadError as exc:
        return None, _error(400, exc.message, **exc.extra)
    return payload, None


def token_required(*methods):
    """Authenticate by bearer token and refuse other methods, as JSON.

    Django's own decorators answer with a login redirect or an HTML 405, and
    an agent reading either as JSON gets a parse error that says nothing about
    what went wrong.
    """

    def decorator(view):
        @csrf_exempt
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method not in methods:
                response = _error(405, f"Use {' or '.join(methods)}.")
                response["Allow"] = ", ".join(methods)
                return response

            token, problem = _authenticate(request)
            if problem:
                return problem

            ApiToken.objects.filter(pk=token.pk).update(last_used_at=timezone.now())
            request.user = token.user
            request.api_token = token
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def _authenticate(request):
    """The request's token, or the JSON error saying why there is none."""
    scheme, _, key = request.headers.get("Authorization", "").partition(" ")
    token = ApiToken.authenticate(key.strip()) if scheme.lower() == "bearer" else None
    if token is not None and token.audience:
        # A key an app was given for /mcp/ is for /mcp/.
        token = None
    if token is None:
        return None, _error(
            401,
            "Send an API token as 'Authorization: Bearer <token>'. "
            "Tokens are made on your profile page. "
            f"GET {listing.absolute(reverse('api_index'))} describes this API.",
        )
    # Checked per request, not only when the token was made: someone
    # removed from the moderators keeps their tokens in the database,
    # and those must stop working with the role.
    if not token.user.is_moderator:
        return None, _error(403, "API tokens only work for moderators.")
    return token, None


@csrf_exempt
def index(request):
    """What this API takes, for an agent that has only been given the URL.

    The one view without a token, because a 401 is all an agent without one
    would otherwise learn, and nothing here is private: field names, the
    rules the form applies, and categories the public site already lists. A
    token, if sent, adds what is particular to its holder.
    """
    if request.method != "GET":
        response = _error(405, "Use GET.")
        response["Allow"] = "GET"
        return response

    submit = listing.absolute(reverse("api_submissions"))
    body = {
        "about": "Submit events to this site's moderation queue as JSON. "
        "A moderator approves each one before it is published. "
        f"This is {settings.SITE_BASE_URL.rstrip('/')}; a time without an "
        f"offset is its local time ({settings.TIME_ZONE}).",
        "authentication": {
            "header": "Authorization: Bearer <token>",
            "how_to_get_one": "Only a moderator's token works here. Sign in, open "
            "your profile, and create one under 'API tokens'. It is shown once. "
            "Every endpoint except this one needs it; a browser session does "
            "not count.",
        },
        "endpoints": [
            {"method": "GET", "url": listing.absolute(reverse("api_index")),
             "does": "This description. No token needed."},
            {"method": "GET", "url": listing.absolute(reverse("api_categories")),
             "does": "Active categories as {slug, name}."},
            {"method": "POST", "url": listing.absolute(reverse("api_extract")),
             "does": "Have the site read a page for you: {url} or "
             "{source_text}. 202 with a submission; see 'workflows'."},
            {"method": "GET", "url": submit,
             "does": "Your submissions, newest first."},
            {"method": "POST", "url": submit,
             "does": "Submit a listing, or check one with dry_run. 201 on success."},
            {"method": "GET", "url": submit + "<id>/",
             "does": "One of your submissions: status, decision, moderators' messages."},
            {"method": "POST", "url": submit + "<id>/",
             "does": "Send the whole listing for a submission waiting on you: "
             "after a page read ('awaiting_submitter') or a moderator's "
             "question ('info_requested', answer in 'note'). Otherwise 409."},
            {"method": "POST", "url": submit + "<id>/withdraw/",
             "does": "Take back a submission no moderator has decided on "
             "yet, with an optional {reason}. It leaves the queue and is "
             "never published. 409 once approved or rejected."},
        ],
        "workflows": {
            "you_read_the_page": "POST the listing to the submit URL with "
            "dry_run: true, then again without it.",
            "the_site_reads_the_page": "POST {url} to the extract URL. Poll "
            "the returned submission's 'api' URL until status is "
            "'awaiting_submitter' (minutes, not seconds). Check "
            "extraction.listing against the page, fix what is wrong, and POST "
            "it to that same 'api' URL. Nothing reaches the moderators until "
            "you do. Pages that need a login or JavaScript usually read "
            "badly; send source_text with the event's words instead.",
        },
        "listing": {
            "title": "string, required",
            "occurrences": "required: list of {start, end?, note?}. ISO 8601; "
            f"a time without an offset is local ({settings.TIME_ZONE}). At "
            f"most {MAX_OCCURRENCE_ROWS}. A festival running Friday to Sunday "
            "is one occurrence whose end is on a later day, not three. A "
            "listing whose dates have all passed is refused (usually the "
            "wrong year), as is the same start twice.",
            "summary": "string, one line",
            "description": "string, plain text; line breaks are kept",
            "venue_name": "string",
            "venue_address": "string, street address",
            "venue_city": "string",
            "organizer_name": "string",
            "categories": "list of slugs, from 'categories' below",
            "is_series": "boolean: a weekly class, club or market",
            "is_free": "boolean",
            "price_note": "string",
            "is_family_friendly": "boolean",
            "accessibility_notes": "string",
            "keywords": "string of comma-separated words, or a list of "
            "strings: other words a reader might search for that the title "
            "does not say (a potters' guild sale: pottery, ceramics, "
            "crafts). Never shown, only searched.",
            "source_url": "string, the page the event was read from",
            "ticket_url": "string",
            "source_text": f"string up to {MAX_SOURCE_TEXT} characters: the "
            "event's own words as you read them, for the moderator to check "
            "the listing against. Please send it.",
            "note": "string, a message to the moderators",
            "dry_run": "boolean: validate and look for duplicates, write nothing",
        },
        "rules": [
            "Unknown fields are refused by name, so check spelling.",
            "Before submitting, POST with dry_run: true. If "
            "possible_duplicates is not empty, skip the event or explain in "
            "'note' why it is different.",
            "Errors come back as JSON with 'error' and, for a listing that "
            "failed validation, 'errors' keyed by field. Per-date problems "
            "are under errors.occurrences_rows, keyed by position from \"0\".",
        ],
        "example": {
            "title": "Poetry night",
            "summary": "Open readings, all welcome.",
            "occurrences": [
                {"start": "2026-11-06T19:00", "end": "2026-11-06T21:00"},
                {"start": "2026-11-13T19:00", "end": "2026-11-13T21:00",
                 "note": "Guest reader"},
            ],
            "venue_name": "Parish Hall",
            "venue_address": "1 Church St",
            "venue_city": "Sampletown",
            "is_free": True,
            "source_url": "https://example.org/events/poetry-night",
            "source_text": "The event's own words, as you read them.",
        },
        "statuses": {
            "new": "queued for the site to read",
            "enriching": "the site is reading the page",
            "awaiting_submitter": "read; waiting for you to check and send it",
            "pending_review": "waiting for a moderator",
            "info_requested": "a moderator asked something; see 'messages' and resubmit",
            "approved": "published; event.url is its page",
            "rejected": "see decision_note",
            "withdrawn": "withdrawn by the submitter",
        },
        "categories": listing.categories(),
    }

    # Read but never required. A bad token is ignored rather than refused:
    # this page answers everyone, and the next request will report it.
    token, _ = _authenticate(request)
    if token is not None:
        body["token"] = {
            "name": token.name,
            "submissions_left_today": listing.submissions_left(token.user),
        }
    return JsonResponse(body)


@token_required("GET")
def categories(request):
    return JsonResponse({"categories": listing.categories()})


@token_required("GET", "POST")
def submissions(request):
    if request.method == "GET":
        mine = Submission.objects.filter(submitted_by=request.user).select_related(
            "event"
        )[:100]
        return JsonResponse({"submissions": [listing.submission_json(s) for s in mine]})

    payload, problem = _payload(request)
    if problem:
        return problem

    cleaned, errors = listing.validate(payload)
    if errors:
        return _error(400, "The listing did not validate.", errors=errors)

    duplicates = listing.duplicates(cleaned)
    if payload.get("dry_run"):
        return JsonResponse({"valid": True, "possible_duplicates": duplicates})

    try:
        listing.check_quota(request.user)
    except QuotaExceeded as exc:
        return _error(429, str(exc))

    submission = listing.create(
        request.user, cleaned, payload, token=request.api_token
    )

    return JsonResponse(
        {
            "submission": listing.submission_json(submission),
            "possible_duplicates": duplicates,
        },
        status=201,
    )


@token_required("POST")
def extract(request):
    """Have the site read a page, for an agent that has only the link.

    This is the web form's first step, not a shortcut past its second: the
    extraction is parked on the submission exactly as it is for a person, and
    nothing reaches the queue until the agent sends the listing back to the
    submission's own URL. The agent stands where the submitter would, checking
    a model's reading before a moderator is asked to trust it.
    """
    payload, problem = _payload(request, lambda body: None)
    if problem:
        return problem
    try:
        submission = listing.extract(request.user, payload, token=request.api_token)
    except PayloadError as exc:
        return _error(400, exc.message, **exc.extra)
    except QuotaExceeded as exc:
        return _error(429, str(exc))
    return JsonResponse({"submission": listing.submission_json(submission)}, status=202)


@token_required("GET", "POST")
def submission_detail(request, pk):
    """Read one of your submissions, or answer a moderator's question.

    A POST carries the whole listing again, exactly as a first submission
    does — it is the confirmation page's resubmit, which updates the event
    rather than making a second one.
    """
    submission = (
        Submission.objects.filter(pk=pk, submitted_by=request.user)
        .select_related("event")
        .first()
    )
    if submission is None:
        return _error(404, "No submission of yours has that id.")
    if submission.is_stranded:
        submission.recover_from_stranding()

    if request.method == "GET":
        return JsonResponse({"submission": listing.submission_json(submission)})

    if not submission.is_editable_by_submitter:
        return _error(
            409,
            f"This submission is '{submission.status}', and can only be "
            "sent while it is waiting on you: 'awaiting_submitter' after a "
            "page read, or 'info_requested' after a moderator's question.",
            submission=listing.submission_json(submission),
        )

    payload, problem = _payload(request)
    if problem:
        return problem
    cleaned, errors = listing.validate(payload)
    if errors:
        return _error(400, "The listing did not validate.", errors=errors)
    if payload.get("dry_run"):
        return JsonResponse(
            {
                "valid": True,
                # Its own event is not a duplicate of itself.
                "possible_duplicates": listing.duplicates(cleaned, exclude=submission.event_id),
            }
        )

    listing.resubmit(submission, cleaned, payload)

    return JsonResponse({"submission": listing.submission_json(submission)})


@token_required("POST")
def withdraw_submission(request, pk):
    """Take back a submission no moderator has decided on yet.

    The body is optional: {"reason": "..."} is kept as the decision note.
    """
    submission = Submission.objects.filter(pk=pk, submitted_by=request.user).first()
    if submission is None:
        return _error(404, "No submission of yours has that id.")
    payload, problem = _payload(
        request, lambda body: listing.check_fields(body, {"reason"})
    )
    if problem:
        return problem
    reason = payload.get("reason", "")
    if not isinstance(reason, str):
        return _error(400, "'reason' must be a string.")
    try:
        withdraw(
            submission, request.user, reason=reason, token=request.api_token
        )
    except CannotWithdraw as exc:
        submission.refresh_from_db()
        return _error(409, str(exc), submission=listing.submission_json(submission))
    return JsonResponse({"submission": listing.submission_json(submission)})
