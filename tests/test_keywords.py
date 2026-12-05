"""Search keywords: the other words for a listing, so search can find it.

The case that started this: a reader searching "pottery" got nothing, though
the Potter's Guild Sale was on the site. A substring match only finds words a
listing actually uses, so each listing carries a short hidden list of the
words someone might type instead. These tests check that search reads those
words, that every way a listing comes in can fill them, and that nothing
quietly overwrites what a person wrote.
"""

import json
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from accounts.models import ApiToken
from core.models import AIConfig
from enrichment import keywords as keywords_module
from enrichment import llm, structured
from enrichment.keywords import KeywordSuggestion, fill_keywords
from enrichment.models import EnrichmentRun
from enrichment.schemas import EventDraft
from events.keywords import MAX_LENGTH, clean_keywords
from events.models import Category, Event, Occurrence
from events.refresh import changes_for
from submissions.models import Submission
from submissions.services import save_event_from_draft
from tests.conftest import edit_post
from tests.test_submissions import _valid_form_data

# --- tidying ---------------------------------------------------------------


def test_keywords_are_lowercased_deduplicated_and_comma_separated():
    assert clean_keywords("Pottery,  Ceramics;pottery\nClay.") == (
        "pottery, ceramics, clay"
    )


def test_a_list_is_taken_as_well_as_a_string():
    assert clean_keywords(["Kids", " family ", ""]) == "kids, family"


def test_the_length_cap_drops_whole_phrases_never_half_of_one():
    words = [f"word{n:03d}" for n in range(200)]
    cleaned = clean_keywords(words)
    assert len(cleaned) <= MAX_LENGTH
    assert all(part in words for part in cleaned.split(", "))


# --- search ----------------------------------------------------------------


@pytest.fixture
def guild_sale(db):
    event = Event.objects.create(
        title="Potter's Guild Sale",
        status=Event.Status.PUBLISHED,
        keywords="pottery, ceramics, crafts",
    )
    Occurrence.objects.create(event=event, start=timezone.now() + timedelta(days=3))
    return event


def _titles(response):
    context = response.context
    return [e.title for e in context["events"]] + [
        e.title for e in context["programs"]
    ]


def test_a_keyword_finds_a_listing_whose_text_never_says_it(client, guild_sale):
    assert "Potter's Guild Sale" in _titles(
        client.get(reverse("index"), {"q": "pottery"})
    )


def test_without_keywords_the_same_search_finds_nothing(client, guild_sale):
    """The control: it is the keyword doing the work, not the title."""
    guild_sale.keywords = ""
    guild_sale.save()
    assert "Potter's Guild Sale" not in _titles(
        client.get(reverse("index"), {"q": "pottery"})
    )


def test_a_category_name_is_searched_too(client, guild_sale):
    crafts = Category.objects.create(name="Handicrafts", slug="handicrafts")
    guild_sale.categories.add(crafts)
    guild_sale.keywords = ""
    guild_sale.save()
    assert "Potter's Guild Sale" in _titles(
        client.get(reverse("index"), {"q": "handicraft"})
    )


def test_a_category_match_lists_the_event_once(client, guild_sale):
    """Two matching categories are two joined rows; the reader sees one card."""
    for n in range(2):
        guild_sale.categories.add(
            Category.objects.create(name=f"Clay works {n}", slug=f"clay-{n}")
        )
    assert _titles(client.get(reverse("index"), {"q": "clay"})).count(
        "Potter's Guild Sale"
    ) == 1


# --- extraction ------------------------------------------------------------


def _json_ld(keywords):
    return f"""<html><head><script type="application/ld+json">
    {{"@context": "https://schema.org", "@type": "Event",
      "name": "Potter's Guild Sale", "startDate": "2099-05-14T10:00:00",
      "keywords": {json.dumps(keywords)}}}
    </script></head></html>"""


@pytest.mark.parametrize(
    "published", ["Pottery, Ceramics", ["Pottery", "Ceramics"]],
)
def test_a_pages_own_schema_org_keywords_are_read(published):
    draft = structured.extract(_json_ld(published))
    assert draft.keywords == "pottery, ceramics"


def test_the_model_is_asked_for_keywords_in_the_same_call():
    """No second request for the listings the model reads anyway."""
    assert "keywords" in EventDraft.model_json_schema()["properties"]
    assert "keywords" in llm.SYSTEM_PROMPT


# --- the submitter's form --------------------------------------------------


@pytest.mark.django_db
def test_extracted_keywords_are_shown_to_the_submitter_and_saved(client, submitter):
    submission = Submission.objects.create(
        submitted_by=submitter,
        status=Submission.Status.AWAITING_SUBMITTER,
        draft={"title": "Potter's Guild Sale", "keywords": "pottery, clay"},
    )
    client.force_login(submitter)
    url = reverse("submission_detail", args=[submission.pk])

    assert client.get(url).context["form"].initial["keywords"] == "pottery, clay"

    client.post(url, _valid_form_data(keywords="Pottery, CLAY, kiln"))
    assert Event.objects.get().keywords == "pottery, clay, kiln"


# --- the API ---------------------------------------------------------------


@pytest.fixture
def api_post(client, moderator):
    _, key = ApiToken.issue(moderator, "Scout")

    def post(body):
        return client.post(
            reverse("api_submissions"), data=json.dumps(body),
            content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {key}",
        )

    return post


def _api_listing(**overrides):
    start = timezone.localtime() + timedelta(days=10)
    listing = {
        "title": "Potter's Guild Sale",
        "occurrences": [{"start": start.strftime("%Y-%m-%dT10:00")}],
    }
    listing.update(overrides)
    return listing


@pytest.mark.parametrize(
    "sent", ["pottery, ceramics", ["Pottery", "ceramics"]],
)
def test_an_agent_can_send_keywords_as_a_string_or_a_list(api_post, sent):
    assert api_post(_api_listing(keywords=sent)).status_code == 201
    assert Event.objects.get().keywords == "pottery, ceramics"


def test_keywords_of_the_wrong_type_are_refused(api_post):
    response = api_post(_api_listing(keywords=["pottery", 3]))
    assert response.status_code == 400
    assert "keywords" in response.json()["errors"]


def test_the_api_describes_keywords(client, db):
    assert "keywords" in client.get(reverse("api_index")).json()["listing"]


# --- the moderator's form --------------------------------------------------


@pytest.mark.django_db
def test_a_moderator_can_correct_keywords(client, moderator, guild_sale):
    client.force_login(moderator)
    client.post(
        reverse("mod_event_edit", args=[guild_sale.pk]),
        edit_post(guild_sale, keywords="Pottery; raku"),
    )
    guild_sale.refresh_from_db()
    assert guild_sale.keywords == "pottery, raku"


# --- refresh ---------------------------------------------------------------


def _refresh_with(event, keywords):
    from events.models import EventRefresh

    return EventRefresh.objects.create(
        event=event, source_url="https://example.org/sale",
        status=EventRefresh.Status.READY, method="llm",
        draft=EventDraft(title=event.title, keywords=keywords).model_dump(mode="json"),
    )


def test_a_refresh_only_ever_adds_keywords(guild_sale):
    change = next(
        c for c in changes_for(_refresh_with(guild_sale, "clay, pottery"))
        if c.key == "keywords"
    )
    assert change.proposed == ["pottery, ceramics, crafts, clay"]


def test_a_refresh_with_nothing_new_proposes_nothing(guild_sale):
    changes = changes_for(_refresh_with(guild_sale, "Ceramics"))
    assert not [c for c in changes if c.key == "keywords"]


# --- the follow-up read, for listings no model read ------------------------


@pytest.fixture
def ai_on(db):
    config = AIConfig.load()
    config.enabled = True
    config.api_key = "test-key"
    config.save()
    return config


@pytest.fixture
def model_suggests(monkeypatch):
    calls = []

    def fake(config, system, user_content, model_cls, schema_name):
        assert model_cls is KeywordSuggestion
        calls.append(user_content)
        return (
            KeywordSuggestion(keywords="Pottery, Ceramics"),
            {"input_tokens": 80, "output_tokens": 10},
        )

    monkeypatch.setattr(llm, "complete_json", fake)
    return calls


def _hand_entered(submitter, **data):
    submission = Submission.objects.create(
        submitted_by=submitter, status=Submission.Status.AWAITING_SUBMITTER
    )
    return submission, {
        "title": "Potter's Guild Sale",
        "occurrences": [{"start": timezone.now() + timedelta(days=5)}],
        **data,
    }


def test_a_listing_no_model_read_gets_keywords_on_the_worker(
    ai_on, model_suggests, submitter, django_capture_on_commit_callbacks
):
    submission, data = _hand_entered(submitter)
    with django_capture_on_commit_callbacks(execute=True):
        event = save_event_from_draft(submission, data)

    event.refresh_from_db()
    assert event.keywords == "pottery, ceramics"
    assert "Potter's Guild Sale" in model_suggests[0]
    run = EnrichmentRun.objects.get(method=EnrichmentRun.Method.KEYWORDS)
    assert run.event == event and run.status == EnrichmentRun.Status.OK


def test_keywords_the_submitter_typed_are_left_alone(
    ai_on, model_suggests, submitter, django_capture_on_commit_callbacks
):
    submission, data = _hand_entered(submitter, keywords="raku")
    with django_capture_on_commit_callbacks(execute=True):
        event = save_event_from_draft(submission, data)

    event.refresh_from_db()
    assert event.keywords == "raku"
    assert model_suggests == []


def test_a_listing_the_model_already_read_is_not_read_twice(
    ai_on, model_suggests, submitter, django_capture_on_commit_callbacks
):
    """A model that read the page and had nothing to add has had its say."""
    submission, data = _hand_entered(submitter)
    EnrichmentRun.objects.create(
        submission=submission, method=EnrichmentRun.Method.LLM,
        status=EnrichmentRun.Status.OK,
    )
    with django_capture_on_commit_callbacks(execute=True):
        save_event_from_draft(submission, data)

    assert model_suggests == []


def test_with_ai_off_nothing_is_queued_or_recorded(
    model_suggests, submitter, django_capture_on_commit_callbacks
):
    submission, data = _hand_entered(submitter)
    with django_capture_on_commit_callbacks(execute=True):
        save_event_from_draft(submission, data)

    assert model_suggests == []
    assert not EnrichmentRun.objects.exists()


def test_keywords_written_while_the_model_was_busy_win(
    ai_on, monkeypatch, guild_sale
):
    """The write is conditional on the field still being empty."""
    guild_sale.keywords = ""
    guild_sale.save()

    def slow_model(event):
        Event.objects.filter(pk=event.pk).update(keywords="typed by a person")
        return "from the model"

    monkeypatch.setattr(keywords_module, "suggest_keywords", slow_model)
    fill_keywords.call(guild_sale.pk)

    guild_sale.refresh_from_db()
    assert guild_sale.keywords == "typed by a person"


def test_the_spend_cap_is_respected(ai_on, model_suggests, guild_sale, monkeypatch):
    guild_sale.keywords = ""
    guild_sale.save()
    monkeypatch.setattr(AIConfig, "is_within_budget", lambda self: False)

    fill_keywords.call(guild_sale.pk)

    guild_sale.refresh_from_db()
    assert guild_sale.keywords == ""
    assert model_suggests == []
    assert EnrichmentRun.objects.get().status == EnrichmentRun.Status.SKIPPED


# --- the backfill ----------------------------------------------------------


def test_the_backfill_fills_published_listings_without_keywords(
    ai_on, model_suggests, guild_sale, capsys
):
    bare = Event.objects.create(title="Raku Firing", status=Event.Status.PUBLISHED)
    Event.objects.create(title="Pending", status=Event.Status.PENDING)

    call_command("fill_keywords", "--dry-run")
    assert "1 published listing(s)" in capsys.readouterr().out

    call_command("fill_keywords")

    bare.refresh_from_db()
    guild_sale.refresh_from_db()
    assert bare.keywords == "pottery, ceramics"
    assert guild_sale.keywords == "pottery, ceramics, crafts"  # untouched
    assert len(model_suggests) == 1
