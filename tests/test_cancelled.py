"""A cancelled date on the event's own page.

Listings drop cancelled dates. The event page must not: it is where a reader
who already has the date in their calendar comes to check, and it once told
them "No upcoming dates listed" for a show that had been called off.
"""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfig
from events.models import Event, Interest, Occurrence

BANNER = "This event has been cancelled."


@pytest.fixture(params=["classic", "river"])
def show(request, db):
    config = SiteConfig.load()
    config.theme = request.param
    config.save()
    return Event.objects.create(
        title="A New Musical",
        status=Event.Status.PUBLISHED,
        ticket_url="https://tickets.example.com/",
    )


def add_date(event, days, **kwargs):
    return Occurrence.objects.create(
        event=event, start=timezone.now() + timedelta(days=days), **kwargs
    )


def page(client, event):
    return client.get(reverse("event_detail", args=[event.slug])).content.decode()


def test_a_wholly_cancelled_event_says_so(client, show):
    add_date(show, 5, is_cancelled=True)
    html = page(client, show)

    assert BANNER in html
    assert "No upcoming dates listed" not in html
    assert ">Cancelled</span>" in html
    assert "schema.org/EventCancelled" in html
    assert show.ticket_url not in html


def test_one_cancelled_date_does_not_cancel_the_rest(client, show):
    gone = add_date(show, 5, is_cancelled=True)
    on = add_date(show, 6)
    html = page(client, show)

    assert BANNER not in html
    assert html.count(">Cancelled</span>") == 1
    assert "schema.org/EventScheduled" in html
    # Search engines are given the date that is going ahead.
    assert f'"startDate": "{on.start.isoformat()}"' in html
    assert gone.start.isoformat() not in html.split("</head>")[0]
    assert show.ticket_url in html


def test_an_event_that_has_passed_is_not_cancelled(client, show):
    add_date(show, -5)
    html = page(client, show)
    assert BANNER not in html
    assert "No upcoming dates listed" in html


def test_my_events_does_not_file_a_cancelled_event_under_the_past(
    client, show, submitter
):
    add_date(show, 5, is_cancelled=True)
    been = Event.objects.create(title="Last Month's Fair", status=Event.Status.PUBLISHED)
    add_date(been, -30)
    # A date that was called off and has since gone by is simply over.
    over = Event.objects.create(title="Old Quiz", status=Event.Status.PUBLISHED)
    add_date(over, -3, is_cancelled=True)
    for event in (show, been, over):
        Interest.objects.create(event=event, user=submitter)

    client.force_login(submitter)
    response = client.get(reverse("my_events"))

    assert response.context["cancelled"] == [show]
    assert set(response.context["past"]) == {been, over}
    html = response.content.decode()
    assert html.index(">Cancelled<") < html.index(show.title) < html.index("Already happened")
