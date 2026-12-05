"""Write search keywords for listings that have none.

The backfill for listings entered before keywords existed, run once after the
deploy that adds them:

    python manage.py fill_keywords             # published listings, queued
    python manage.py fill_keywords --dry-run   # count them, change nothing

Each listing costs one small model call, queued for the worker and counted
against AIConfig's daily spend cap. A backlog bigger than one day's cap simply
stops at the cap, and running this again the next day carries on where it
stopped, because a listing that got its keywords is no longer selected.
"""

from django.core.management.base import BaseCommand, CommandError

from core.models import AIConfig
from enrichment.keywords import fill_keywords
from events.models import Event


class Command(BaseCommand):
    help = "Queue search keywords for published listings that have none."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report how many listings would be queued, and queue none.",
        )
        parser.add_argument(
            "--limit", type=int, default=0,
            help="Queue at most this many, newest first.",
        )

    def handle(self, *args, **options):
        events = Event.objects.filter(
            status=Event.Status.PUBLISHED, keywords=""
        ).order_by("-created_at")
        if options["limit"]:
            events = events[: options["limit"]]
        ids = list(events.values_list("pk", flat=True))

        if options["dry_run"]:
            self.stdout.write(f"{len(ids)} published listing(s) have no keywords.")
            return
        if not AIConfig.load().enabled:
            raise CommandError(
                "AI enrichment is switched off. Turn it on under AI "
                "configuration in the admin first."
            )

        for pk in ids:
            fill_keywords.enqueue(pk)
        self.stdout.write(
            f"Queued {len(ids)} listing(s). The worker writes their keywords; "
            "anything past today's spend cap is skipped, so run this again "
            "tomorrow to carry on."
        )
