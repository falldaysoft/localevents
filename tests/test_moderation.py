"""The moderators' side.

Two properties carry this file. First, a decision is never partial: the event,
the submission, the audit row and the submitter's email move together or not at
all — a queue that publishes an event and forgets to close the submission looks
fine until a moderator decides the same thing twice.

Second, and structural: the crowd nominates and a human decides. Interest may
rank an event inside the Rising queue and may never, on its own, move it
between prominence tiers. That bound is the reason anonymous interest with weak
deduplication is a safe signal to collect at all, so it is tested directly
rather than left as a comment.
"""

import re
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from events.models import Category, Event, Interest, Occurrence, Venue
from moderation import services
from submissions.models import ModerationAction, Submission, SubmissionMessage


@pytest.fixture
def signed_in_mod(client, moderator):
    client.force_login(moderator)
    return client


@pytest.fixture
def decide(signed_in_mod, django_capture_on_commit_callbacks):
    """POST a decision, and let the callbacks it queues actually run.

    A decision queues the submitter's email with `transaction.on_commit`, so a
    decision that rolls back never emails anyone. pytest-django wraps each test
    in a transaction it never commits — so without this, the mail assertions
    below would pass vacuously against an empty outbox.
    """

    def _decide(name, target, data=None):
        pk = getattr(target, "pk", target)
        with django_capture_on_commit_callbacks(execute=True):
            return signed_in_mod.post(reverse(name, args=[pk]), data or {})

    return _decide


def _pending(submitter, title="Spring Choir Concert", **event_kwargs):
    """A submission that has been confirmed and is waiting for a decision."""
    event = Event.objects.create(
        title=title,
        status=Event.Status.PENDING,
        source=Event.Source.SUBMISSION,
        submitted_by=submitter,
        **event_kwargs,
    )
    Occurrence.objects.create(event=event, start=timezone.now() + timedelta(days=10))
    return Submission.objects.create(
        submitted_by=submitter,
        status=Submission.Status.PENDING_REVIEW,
        event=event,
        source_url="https://example.org/e",
    )


# --- who may look -----------------------------------------------------------


@pytest.mark.django_db
def test_the_queue_is_closed_to_anonymous_visitors(client):
    response = client.get(reverse("mod_queue"))
    assert response.status_code == 302
    assert "login" in response["Location"]


@pytest.mark.django_db
def test_a_signed_in_non_moderator_is_refused(client, submitter):
    client.force_login(submitter)
    assert client.get(reverse("mod_queue")).status_code == 403


@pytest.mark.django_db
def test_a_submitter_cannot_approve_their_own_event(client, submitter):
    """The obvious attack, and the reason every view is behind one decorator."""
    submission = _pending(submitter)
    client.force_login(submitter)

    response = client.post(
        reverse("mod_approve", args=[submission.pk]),
        {"prominence": Event.Prominence.FEATURED, "listing_type": "one_off"},
    )

    assert response.status_code == 403
    submission.event.refresh_from_db()
    assert submission.event.status == Event.Status.PENDING


@pytest.mark.django_db
def test_a_moderator_sees_the_pending_queue(signed_in_mod, submitter):
    _pending(submitter, title="Riverside Barbecue")
    body = signed_in_mod.get(reverse("mod_queue")).content.decode()
    assert "Riverside Barbecue" in body


def test_a_queue_row_says_when_the_event_is(signed_in_mod, submitter):
    from events.templatetags.event_dates import occurrence_when

    submission = _pending(submitter, title="Riverside Barbecue")
    first = submission.event.occurrences.get()
    for days in (17, 24):
        Occurrence.objects.create(
            event=submission.event, start=first.start + timedelta(days=days)
        )
    when = occurrence_when(first.start, with_year=first.start.year != timezone.now().year)

    body = signed_in_mod.get(reverse("mod_queue")).content.decode()
    assert f"{when} · +2 more dates" in body


@pytest.mark.django_db
def test_the_date_summary_flags_a_listing_whose_dates_have_all_gone_by(submitter):
    from events.templatetags.event_dates import dates_summary

    submission = _pending(submitter)
    occurrence = submission.event.occurrences.get()
    occurrence.start = timezone.now() - timedelta(days=400)
    occurrence.save()

    summary = dates_summary(submission.event.occurrences.all())
    assert summary.endswith("(past)")
    assert str(timezone.localtime(occurrence.start).year) in summary


def test_a_queue_row_with_no_dates_says_so(signed_in_mod, submitter):
    _pending(submitter).event.occurrences.all().delete()
    body = signed_in_mod.get(reverse("mod_queue")).content.decode()
    assert "No dates recorded." in body


# --- assignment -------------------------------------------------------------


@pytest.mark.django_db
def test_assignment_is_a_toggle(signed_in_mod, moderator, submitter):
    submission = _pending(submitter)

    signed_in_mod.post(reverse("mod_assign", args=[submission.pk]))
    submission.refresh_from_db()
    assert submission.assigned_to == moderator

    signed_in_mod.post(reverse("mod_assign", args=[submission.pk]))
    submission.refresh_from_db()
    assert submission.assigned_to is None


@pytest.mark.django_db
def test_someone_elses_assignment_never_blocks_a_decision(
    signed_in_mod, submitter, django_user_model
):
    """A queue that can be locked by a volunteer who then goes on holiday is
    worse than one that occasionally doubles up."""
    other = django_user_model.objects.create_user(
        username="other-mod", email="other-mod@example.com", password="pw"
    )
    submission = _pending(submitter)
    submission.assigned_to = other
    submission.save()

    signed_in_mod.post(
        reverse("mod_approve", args=[submission.pk]),
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )

    submission.refresh_from_db()
    assert submission.status == Submission.Status.APPROVED


# --- approving --------------------------------------------------------------


@pytest.mark.django_db
def test_approving_publishes_at_the_moderators_prominence(
    decide, moderator, submitter
):
    submission = _pending(submitter)
    category = Category.objects.filter(is_active=True).first()  # seeded

    decide(
        "mod_approve",
        submission,
        {
            "prominence": Event.Prominence.FEATURED,
            "listing_type": Event.ListingType.SERIES,
            "categories": [category.pk],
        },
    )

    event = Event.objects.get()
    assert event.status == Event.Status.PUBLISHED
    assert event.prominence == Event.Prominence.FEATURED
    assert event.published_at is not None
    assert list(event.categories.all()) == [category]

    submission.refresh_from_db()
    assert submission.status == Submission.Status.APPROVED
    assert submission.decided_by == moderator
    assert submission.decided_at is not None


@pytest.mark.django_db
def test_approving_a_series_generates_its_renewal_token(signed_in_mod, submitter):
    """Event.save() derives the token. A partial save would compute and drop it,
    leaving a series that can never be renewed in one click."""
    submission = _pending(submitter)

    signed_in_mod.post(
        reverse("mod_approve", args=[submission.pk]),
        {
            "prominence": Event.Prominence.BACKGROUND,
            "listing_type": Event.ListingType.SERIES,
        },
    )

    assert Event.objects.get().renewal_token


@pytest.mark.django_db
def test_approving_writes_an_audit_row_and_emails_the_submitter(
    decide, moderator, submitter
):
    submission = _pending(submitter)

    decide(
        "mod_approve",
        submission,
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )

    action = ModerationAction.objects.filter(action="approved").get()
    assert action.actor == moderator
    assert action.event_id == submission.event_id

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [submitter.email]
    assert "Spring Choir Concert" in mail.outbox[0].body


@pytest.mark.django_db
def test_a_moderator_approving_their_own_listing_is_not_emailed(decide, moderator):
    submission = _pending(moderator)

    decide(
        "mod_approve",
        submission,
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )

    submission.event.refresh_from_db()
    assert submission.event.status == Event.Status.PUBLISHED
    assert ModerationAction.objects.filter(action="approved").exists()
    assert mail.outbox == []


@pytest.mark.django_db
def test_a_submission_with_no_event_cannot_be_approved(decide, submitter):
    """Someone who started a submission and never finished it has nothing to
    publish. Approving that is a mistake, not a decision."""
    submission = Submission.objects.create(
        submitted_by=submitter, status=Submission.Status.PENDING_REVIEW
    )

    decide(
        "mod_approve",
        submission,
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )

    submission.refresh_from_db()
    assert submission.status == Submission.Status.PENDING_REVIEW
    assert Event.objects.count() == 0
    assert mail.outbox == []


# --- declining --------------------------------------------------------------


@pytest.mark.django_db
def test_rejecting_never_publishes_and_carries_the_reason(decide, submitter):
    submission = _pending(submitter)

    decide(
        "mod_reject", submission, {"reason": "This is next county over, sorry."}
    )

    submission.refresh_from_db()
    assert submission.status == Submission.Status.REJECTED
    assert submission.event.status == Event.Status.REJECTED
    assert Event.objects.published().count() == 0
    assert "next county" in submission.decision_note
    assert "next county" in mail.outbox[0].body


@pytest.mark.django_db
def test_a_rejection_without_a_reason_is_refused(decide, submitter):
    """A bare 'no' from a community site reads as arbitrary."""
    submission = _pending(submitter)

    decide("mod_reject", submission, {"reason": ""})

    submission.refresh_from_db()
    assert submission.status == Submission.Status.PENDING_REVIEW
    assert mail.outbox == []


# --- asking a question, and the round trip ----------------------------------


@pytest.mark.django_db
def test_requesting_info_hands_the_submission_back_with_the_question(
    decide, moderator, submitter
):
    submission = _pending(submitter)

    decide(
        "mod_request_info", submission, {"body": "Which entrance should people use?"}
    )

    submission.refresh_from_db()
    assert submission.status == Submission.Status.INFO_REQUESTED
    assert submission.is_editable_by_submitter

    message = SubmissionMessage.objects.get()
    assert message.is_from_moderator and message.author == moderator
    assert message.emailed_at is not None  # the task ran and stamped it

    assert "Which entrance" in mail.outbox[0].body


@pytest.mark.django_db
def test_the_submitter_sees_the_question_and_answering_does_not_fork_the_event(
    client, signed_in_mod, submitter
):
    """The bug this guards against is silent and expensive.

    A second confirmation used to create a *second* event, leaving the
    moderator's queue entry pointing at the abandoned first one — so the answer
    to their question landed in a row nobody was looking at.
    """
    submission = _pending(submitter, title="Spring Choir Concert")
    original_event_id = submission.event_id

    signed_in_mod.post(
        reverse("mod_request_info", args=[submission.pk]),
        {"body": "Which entrance should people use?"},
    )

    client.force_login(submitter)
    page = client.get(reverse("submission_detail", args=[submission.pk]))
    assert "Which entrance" in page.content.decode()
    # Prefilled from the event, not the (empty) original extraction.
    assert page.context["form"].initial["title"] == "Spring Choir Concert"

    start = timezone.now() + timedelta(days=12)
    client.post(
        reverse("submission_detail", args=[submission.pk]),
        {
            "title": "Spring Choir Concert",
            "summary": "",
            "description": "",
            "venue_name": "Community Hall",
            "venue_address": "",
            "venue_city": "Anytown",
            "organizer_name": "",
            "price_note": "",
            "accessibility_notes": "",
            "source_url": "",
            "ticket_url": "",
            "reply": "The side door on River Road.",
            "dates-TOTAL_FORMS": "1",
            "dates-INITIAL_FORMS": "1",
            "dates-MIN_NUM_FORMS": "0",
            "dates-MAX_NUM_FORMS": "60",
            "dates-0-start": start.strftime("%Y-%m-%d %H:%M"),
            "dates-0-end": "",
            "dates-0-note": "",
        },
    )

    assert Event.objects.count() == 1
    submission.refresh_from_db()
    assert submission.event_id == original_event_id
    assert submission.status == Submission.Status.PENDING_REVIEW
    assert submission.event.venue.name == "Community Hall"

    # The corrected date replaces the old one rather than joining it.
    assert Occurrence.objects.filter(event_id=original_event_id).count() == 1

    reply = SubmissionMessage.objects.filter(is_from_moderator=False).get()
    assert "side door" in reply.body


# --- the region gate --------------------------------------------------------


@pytest.mark.django_db
def test_a_venue_outside_the_region_is_flagged_not_blocked(
    signed_in_mod, submitter, settings
):
    """Plenty of communities care about something just over the county line."""
    settings.MAP_BBOX = [0.0, 0.0, 1.0, 1.0]
    venue = Venue.objects.create(
        name="Far Hall", latitude=50.0, longitude=50.0,
        geocode_status=Venue.GeocodeStatus.OK,
    )
    submission = _pending(submitter, venue=venue)

    body = signed_in_mod.get(
        reverse("mod_submission", args=[submission.pk])
    ).content.decode()
    assert "Outside the region" in body

    signed_in_mod.post(
        reverse("mod_approve", args=[submission.pk]),
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )
    assert Event.objects.get().status == Event.Status.PUBLISHED


@pytest.mark.django_db
def test_a_pending_listing_can_be_corrected_from_the_queue(signed_in_mod, submitter):
    """The typo is noticed here, so the way to fix it has to be here.

    `mod_event_edit` was only ever linked from the event's public page — which
    an unapproved event does not have. A moderator who spotted a wrong title in
    the queue had no route to the form at all, and the alternatives were
    declining a good submission or handing out a staff account for the admin.
    """
    submission = _pending(submitter, title="Spring Choir Concert - Day 1")
    event = submission.event

    body = signed_in_mod.get(
        reverse("mod_submission", args=[submission.pk])
    ).content.decode()
    assert reverse("mod_event_edit", args=[event.pk]) in body

    # And the screen it reaches is not a dead end: a save on an unpublished
    # event lands straight back on it, so it has to offer the way back.
    edit = signed_in_mod.get(
        reverse("mod_event_edit", args=[event.pk])
    ).content.decode()
    assert reverse("mod_submission", args=[submission.pk]) in edit


# --- Rising -----------------------------------------------------------------


def _published(title, prominence, interest, days=5):
    event = Event.objects.create(
        title=title, status=Event.Status.PUBLISHED, prominence=prominence
    )
    Occurrence.objects.create(event=event, start=timezone.now() + timedelta(days=days))
    for n in range(interest):
        Interest.objects.create(event=event, fingerprint=f"{title}-{n}")
    event.refresh_from_db()
    return event


# The bound this queue relies on — that interest cannot move an event between
# tiers by itself — is `test_events.py::test_interest_cannot_change_an_events_
# prominence`. What is tested here is the ranking built on top of it.


@pytest.mark.django_db
def test_rising_ranks_within_a_tier_not_across_tiers(db):
    """Raw counts would only rediscover that featured events get more attention.

    The background event here has far *fewer* marks than the listed one, but is
    doing much better for where it sits — which is the promotion a moderator
    should be shown.
    """
    _published("Quiet Program A", Event.Prominence.BACKGROUND, interest=1)
    _published("Quiet Program B", Event.Prominence.BACKGROUND, interest=1)
    standout = _published("Knitting Group", Event.Prominence.BACKGROUND, interest=30)
    _published("Big Concert", Event.Prominence.LISTED, interest=40)
    _published("Other Concert", Event.Prominence.LISTED, interest=40)

    ranked = services.rising_events()

    assert ranked[0] == standout
    assert ranked[0].rising_score > 1
    # The two quiet programs sit below their tier average, so they are not
    # rising and do not belong under this heading at all.
    assert "Quiet Program A" not in [e.title for e in ranked]


@pytest.mark.django_db
def test_a_handful_of_marks_never_reaches_the_queue(db):
    """The small-sample artifact, seen in a live run.

    Promote the one busy event out of a tier and whatever remains *becomes*
    that tier's average — so the next event with two marks reads as "twice the
    average". The ratio is right and the conclusion is nonsense, so an absolute
    floor sits in front of it.
    """
    _published("Thursday Chess Club", Event.Prominence.BACKGROUND, interest=2)

    assert services.rising_events() == []


@pytest.mark.django_db
def test_rising_leaves_out_featured_and_finished_events(db):
    _published("Already Featured", Event.Prominence.FEATURED, interest=50)
    past = _published("Last Month's Fair", Event.Prominence.LISTED, interest=50)
    past.occurrences.update(start=timezone.now() - timedelta(days=30))

    assert services.rising_events() == []


@pytest.mark.django_db
def test_promoting_moves_exactly_one_tier_and_is_recorded(
    signed_in_mod, moderator
):
    event = _published("Knitting Group", Event.Prominence.BACKGROUND, interest=30)

    signed_in_mod.post(reverse("mod_promote", args=[event.pk]))
    event.refresh_from_db()
    assert event.prominence == Event.Prominence.LISTED

    signed_in_mod.post(reverse("mod_promote", args=[event.pk]))
    event.refresh_from_db()
    assert event.prominence == Event.Prominence.FEATURED

    # And no further — there is nowhere above featured.
    signed_in_mod.post(reverse("mod_promote", args=[event.pk]))
    event.refresh_from_db()
    assert event.prominence == Event.Prominence.FEATURED

    actions = ModerationAction.objects.filter(action="promoted")
    assert actions.count() == 2
    assert all(a.actor == moderator for a in actions)


# --- the log ----------------------------------------------------------------


@pytest.mark.django_db
def test_the_audit_log_shows_who_decided_what(signed_in_mod, moderator, submitter):
    submission = _pending(submitter, title="Riverside Barbecue")
    signed_in_mod.post(
        reverse("mod_approve", args=[submission.pk]),
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )

    body = signed_in_mod.get(reverse("mod_audit")).content.decode()
    assert "approved" in body
    assert moderator.display_name in body
    assert "Riverside Barbecue" in body


# --- rendering hygiene ------------------------------------------------------


@pytest.mark.django_db
def test_no_template_syntax_leaks_into_a_moderation_page(signed_in_mod, submitter):
    """The same guard `tests/test_browse.py` puts on the public pages.

    Django's `{# ... #}` is single-line only, and one wrapped over two lines
    renders as visible body text. It happened on the public side once and
    happened again on this page during the build — a check per page area is
    cheaper than remembering.

    The event screens were added to this list after a two-line comment on the
    edit form was found rendering to the page. It had been there since the
    form was written: the guard existed, and simply did not cover that URL.
    """
    submission = _pending(submitter)
    event = submission.event
    pages = [
        reverse("mod_queue"),
        reverse("mod_events"),
        reverse("mod_rising"),
        reverse("mod_audit"),
        reverse("mod_refreshes"),
        reverse("mod_submission", args=[submission.pk]),
        reverse("mod_event_edit", args=[event.pk]),
        reverse("mod_event_dates", args=[event.pk]),
        reverse("mod_event_refresh", args=[event.pk]),
    ]

    for url in pages:
        body = signed_in_mod.get(url).content.decode()
        for marker in ("{#", "#}", "{% ", " %}"):
            assert marker not in body, f"raw template syntax {marker!r} in {url}"


@pytest.mark.django_db
def test_the_decision_panels_need_no_javascript(signed_in_mod, submitter):
    """Alpine cannot run here and the queue must not quietly depend on it.

    This project's CSP withholds 'unsafe-eval'; Alpine's standard build
    compiles every `x-` expression with the Function constructor, so it loads
    and then silently does nothing. Native <details> is what actually works,
    and three disclosure panels are not worth opening eval to script on a site
    that renders text strangers submitted.
    """
    submission = _pending(submitter)
    body = signed_in_mod.get(
        reverse("mod_submission", args=[submission.pk])
    ).content.decode()

    assert "x-show" not in body and "x-data" not in body
    assert body.count("<details") == 3


# --- one-click approve from the queue ---------------------------------------


def _from_agent(submitter, moderator, **event_kwargs):
    """A pending submission that a moderator's agent sent through /api/."""
    from accounts.models import ApiToken

    token, _ = ApiToken.issue(moderator, "Calendar scout")
    submission = _pending(submitter, **event_kwargs)
    submission.api_token = token
    submission.save(update_fields=["api_token"])
    return submission


@pytest.mark.django_db
def test_only_agent_rows_carry_an_approve_button(signed_in_mod, moderator, submitter):
    """The button skips the review screen, so it is offered only where the
    review already happened: a listing the moderator's own agent read."""
    by_hand = _pending(submitter, title="Hand Typed")
    by_agent = _from_agent(submitter, moderator, title="Scouted")

    body = signed_in_mod.get(reverse("mod_queue")).content.decode()

    assert reverse("mod_quick_approve", args=[by_agent.pk]) in body
    assert reverse("mod_quick_approve", args=[by_hand.pk]) not in body
    assert "x-data" not in body


@pytest.mark.django_db
def test_quick_approve_publishes_as_drafted_and_swaps_the_row(
    signed_in_mod, moderator, submitter, django_capture_on_commit_callbacks
):
    submission = _from_agent(
        submitter, moderator, prominence=Event.Prominence.BACKGROUND
    )

    with django_capture_on_commit_callbacks(execute=True):
        response = signed_in_mod.post(
            reverse("mod_quick_approve", args=[submission.pk]),
            HTTP_HX_REQUEST="true",
        )

    assert response.status_code == 200
    event = Event.objects.get()
    assert event.status == Event.Status.PUBLISHED
    assert event.prominence == Event.Prominence.BACKGROUND
    assert Submission.objects.get().status == Submission.Status.APPROVED
    assert ModerationAction.objects.filter(action="approved", event=event).exists()
    assert len(mail.outbox) == 1

    body = response.content.decode()
    # The row comes back decided, not reloaded: a link to the live listing,
    # no button, and the Queue badge riding along out of band.
    assert body.lstrip().startswith("<li")
    assert reverse("event_detail", args=[event.slug]) in body
    assert reverse("mod_quick_approve", args=[submission.pk]) not in body
    assert 'id="queue-review-count" hx-swap-oob="true"' in body


@pytest.mark.django_db
def test_the_row_offers_every_tier_and_the_press_decides_it(
    signed_in_mod, moderator, submitter
):
    """The one editorial call on approval is the tier, so the row's buttons
    *are* the tiers — pressing Quiet publishes as Quiet, whatever was drafted."""
    submission = _from_agent(submitter, moderator)
    body = signed_in_mod.get(reverse("mod_queue")).content.decode()
    for value, short, _ in services.TIER_BUTTONS:
        assert f'type="radio" name="tier" value="{value}"' in body and short in body
    # Choosing and approving are two acts: the drafted tier is pre-selected,
    # and one button, not four, does the publishing.
    drafted = re.search(
        rf'<input type="radio" name="tier" value="{int(Event.Prominence.LISTED)}"[^>]*>', body
    ).group(0)
    assert "checked" in drafted
    assert body.count(">Approve</button>") == 1

    signed_in_mod.post(
        reverse("mod_quick_approve", args=[submission.pk]),
        {"tier": Event.Prominence.QUIET},
        HTTP_HX_REQUEST="true",
    )
    event = Event.objects.get()
    assert event.status == Event.Status.PUBLISHED
    assert event.prominence == Event.Prominence.QUIET


@pytest.mark.django_db
def test_quick_approve_refuses_a_tier_that_does_not_exist(decide, moderator, submitter):
    submission = _from_agent(submitter, moderator)
    response = decide("mod_quick_approve", submission, {"tier": "9"})
    assert response.status_code == 400
    assert Event.objects.get().status == Event.Status.PENDING


@pytest.mark.django_db
def test_quick_approve_without_htmx_falls_back_to_a_redirect(decide, moderator, submitter):
    submission = _from_agent(submitter, moderator)

    response = decide("mod_quick_approve", submission)

    assert response.status_code == 302
    assert response.url == reverse("mod_queue")
    assert Event.objects.get().status == Event.Status.PUBLISHED


@pytest.mark.django_db
def test_quick_approve_refuses_a_listing_nobody_s_agent_sent(decide, submitter):
    submission = _pending(submitter)

    response = decide("mod_quick_approve", submission)

    assert response.status_code == 400
    assert Event.objects.get().status == Event.Status.PENDING
    assert not ModerationAction.objects.filter(action="approved").exists()


@pytest.mark.django_db
def test_a_second_click_decides_nothing_twice(
    signed_in_mod, moderator, submitter, django_capture_on_commit_callbacks
):
    """A button on a list gets double-clicked. The second POST must not write
    a second audit row or mail the submitter again."""
    submission = _from_agent(submitter, moderator)
    url = reverse("mod_quick_approve", args=[submission.pk])

    with django_capture_on_commit_callbacks(execute=True):
        signed_in_mod.post(url, HTTP_HX_REQUEST="true")
        response = signed_in_mod.post(url, HTTP_HX_REQUEST="true")

    assert response.status_code == 200
    assert ModerationAction.objects.filter(action="approved").count() == 1
    assert len(mail.outbox) == 1
    assert "already approved" in response.content.decode()


@pytest.mark.django_db
def test_quick_approve_is_for_moderators_only(client, moderator, submitter):
    submission = _from_agent(submitter, moderator)
    client.force_login(submitter)

    response = client.post(reverse("mod_quick_approve", args=[submission.pk]))

    assert response.status_code == 403
    assert Event.objects.get().status == Event.Status.PENDING


# --- email content ----------------------------------------------------------


@pytest.mark.django_db
def test_the_approval_email_links_to_the_live_listing(decide, submitter, settings):
    """A background task has no request to derive a hostname from, so a wrong
    SITE_BASE_URL produces links that silently go nowhere."""
    settings.SITE_BASE_URL = "https://events.example.org"
    submission = _pending(submitter)

    decide(
        "mod_approve",
        submission,
        {"prominence": Event.Prominence.LISTED, "listing_type": "one_off"},
    )

    event = Event.objects.get()
    assert f"https://events.example.org/events/{event.slug}/" in mail.outbox[0].body


# Decisions an agent made ----------------------------------------------------


def test_a_decision_made_with_a_token_names_it_in_the_log(
    client, moderator, submitter, django_capture_on_commit_callbacks
):
    """'Alice, via her agent' is a different answer from 'Alice'."""
    from accounts.models import ApiToken
    from moderation import services

    token, _ = ApiToken.issue(moderator, "Desk agent", {"submit", "moderate"})
    submission = _pending(submitter)
    with django_capture_on_commit_callbacks(execute=True):
        services.reject(submission, moderator, reason="Not an event.", token=token)

    action = ModerationAction.objects.get(action="rejected")
    assert action.actor == moderator
    assert action.api_token == token

    client.force_login(moderator)
    assert "via Desk agent" in client.get(reverse("mod_audit")).content.decode()


def test_revoking_the_token_keeps_the_log_row(
    moderator, submitter, django_capture_on_commit_callbacks
):
    from accounts.models import ApiToken
    from moderation import services

    token, _ = ApiToken.issue(moderator, "Desk agent")
    submission = _pending(submitter)
    with django_capture_on_commit_callbacks(execute=True):
        services.request_info(submission, moderator, body="Which hall?", token=token)
    token.delete()

    action = ModerationAction.objects.get(action="requested_info")
    assert action.api_token is None
    assert action.actor == moderator
