"""The path from "here's a link" to a listing a moderator can act on.

The shape that matters: nothing an AI produced reaches a moderator without the
submitter having seen it first. That confirmation step is what makes a cheap,
imperfect model acceptable — a rough extraction costs the submitter a minute of
editing rather than putting plausible-looking invented details in front of
someone who will trust them.
"""

import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from core.limits import URL_MAX_LENGTH


# How long a submission may sit in "reading the page" before we assume the
# worker that claimed it is gone. Finite, because the alternative is a
# submitter watching a spinner forever — but well clear of legitimately slow
# work: measured runs against real pages came in at 116s and 336s, so a
# threshold anywhere near five minutes would start cutting off live work.
STALE_ENRICHMENT_AFTER = timedelta(minutes=20)


class SubmissionQuerySet(models.QuerySet):
    def awaiting_review(self):
        return self.filter(status=Submission.Status.PENDING_REVIEW)

    def stranded(self, now=None):
        """Submissions whose enrichment will never finish.

        A worker that dies mid-task — a deploy, an OOM, a crash — leaves its
        row claimed and never releases it. Nothing else notices, so without
        this the submission sits in "reading the page" indefinitely.
        """
        now = now or timezone.now()
        return self.filter(
            status__in=[Submission.Status.NEW, Submission.Status.ENRICHING],
            updated_at__lt=now - STALE_ENRICHMENT_AFTER,
        )

    def open_for(self, user):
        return self.filter(submitted_by=user).exclude(
            status__in=[
                Submission.Status.APPROVED,
                Submission.Status.REJECTED,
                Submission.Status.WITHDRAWN,
            ]
        )


class Submission(models.Model):
    class Status(models.TextChoices):
        NEW = "new", "Just submitted"
        ENRICHING = "enriching", "Reading the page"
        AWAITING_SUBMITTER = "awaiting_submitter", "Waiting on the submitter"
        PENDING_REVIEW = "pending_review", "Awaiting review"
        INFO_REQUESTED = "info_requested", "More information requested"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        WITHDRAWN = "withdrawn", "Withdrawn"

    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="submissions",
    )
    source_url = models.URLField(blank=True, max_length=URL_MAX_LENGTH)
    # The event's own words, copied by the submitter from a page we cannot
    # fetch — a Facebook event is the usual case, since it serves a login wall
    # to anything that is not a signed-in browser. Read in place of the page,
    # and kept so a moderator can check the listing against what it came from.
    pasted_text = models.TextField(blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.NEW
    )
    # Set when an agent submitted this through the API rather than a person
    # through the form. Nobody confirmed an API submission on the site, so the
    # moderator is told which key sent it — see submissions.api.
    api_token = models.ForeignKey(
        "accounts.ApiToken", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="submissions",
    )

    # Set when the listing arrived as an email and triage queued it. Like an
    # API submission, nobody confirmed it on the site, so the moderator is
    # shown the message it came from (kept in `pasted_text`) and whether the
    # sender's domain vouched for the From address.
    inbound_email = models.ForeignKey(
        "InboundEmail", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="submissions",
    )

    # The draft the submitter is reviewing, before it becomes a real Event.
    draft = models.JSONField(default=dict, blank=True)
    enrichment_message = models.CharField(max_length=300, blank=True)
    enrichment_failed = models.BooleanField(default=False)

    # Shown to the submitter when the link is a ticketing or social page and
    # the organiser probably has their own. Advisory only — see
    # submissions.sources for why this nudges rather than blocks.
    source_advice = models.CharField(max_length=400, blank=True)

    event = models.ForeignKey(
        "events.Event", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="submissions",
    )

    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="assigned_submissions",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="decided_submissions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SubmissionQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self):
        return f"{self.display_title} ({self.get_status_display()})"

    @property
    def display_title(self):
        """Best available name for this submission.

        The event wins whenever there is one. The draft is the extractor's
        first reading of the page and nothing edits it afterwards, so once a
        submitter has corrected a title at confirmation the two disagree
        forever — and preferring the draft meant the moderation screen, the
        queue and the approval mail all announced a name the listing does not
        have and never had.

        The draft is empty for anything entered by hand, and the source URL is
        all that is left before the event exists, so both stay as fallbacks:
        that is what stops a manual submission showing as "Untitled" in the
        submitter's own list.
        """
        if self.event_id and self.event:
            return self.event.title
        draft_title = (self.draft or {}).get("title")
        if draft_title:
            return draft_title
        return self.source_url or "Untitled submission"

    @property
    def is_editable_by_submitter(self):
        return self.status in {
            self.Status.AWAITING_SUBMITTER,
            self.Status.INFO_REQUESTED,
        }

    @property
    def is_open(self):
        return self.status not in {
            self.Status.APPROVED,
            self.Status.REJECTED,
            self.Status.WITHDRAWN,
        }

    @property
    def is_stranded(self, now=None):
        """Has enrichment been claimed by a worker that is never coming back?"""
        if self.status not in {self.Status.NEW, self.Status.ENRICHING}:
            return False
        return (timezone.now() - self.updated_at) > STALE_ENRICHMENT_AFTER

    def recover_from_stranding(self):
        """Release a stuck submission to its owner with an honest explanation.

        Deliberately does not re-queue. A second attempt would most likely hit
        whatever killed the first, and the submitter is right here and able to
        fill the form in — which beats another silent wait.
        """
        self.status = self.Status.AWAITING_SUBMITTER
        self.enrichment_failed = True
        self.enrichment_message = (
            "We couldn't finish reading that page. Please fill in the details "
            "below yourself — everything you enter is kept."
        )
        self.draft = self.fallback_draft()
        self.save(
            update_fields=[
                "status", "enrichment_failed", "enrichment_message", "draft",
                "updated_at",
            ]
        )

    def fallback_draft(self):
        """What the form starts from when nothing could be extracted.

        Pasted text goes into the description rather than being dropped: the
        submitter copied it to avoid typing, and handing back an empty form
        after a failed read would make them do both.
        """
        return {"description": self.pasted_text} if self.pasted_text else {}

    def mark_decided(self, user, status, note=""):
        self.status = status
        self.decided_by = user
        self.decided_at = timezone.now()
        self.decision_note = note
        self.save(
            update_fields=[
                "status", "decided_by", "decided_at", "decision_note", "updated_at",
            ]
        )


class SubmissionMessage(models.Model):
    """A note between a moderator and a submitter.

    Kept on the submission rather than sent as bare email so the exchange stays
    attached to the thing being discussed — a moderator picking up someone
    else's queue can see what was already asked.
    """

    submission = models.ForeignKey(
        Submission, on_delete=models.CASCADE, related_name="messages"
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name="submission_messages",
    )
    body = models.TextField()
    is_from_moderator = models.BooleanField(default=False)
    emailed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        who = "moderator" if self.is_from_moderator else "submitter"
        return f"{who}: {self.body[:60]}"


class ModerationAction(models.Model):
    """An append-only record of who did what.

    Volunteer moderators come and go; when a decision is questioned months
    later, "who approved this and when" needs an answer that does not depend on
    anyone's memory.
    """

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name="moderation_actions",
    )
    submission = models.ForeignKey(
        Submission, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="actions",
    )
    event = models.ForeignKey(
        "events.Event", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="moderation_actions",
    )
    action = models.CharField(max_length=50)
    detail = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Set when the actor's agent did this rather than the actor. "Alice, via
    # her agent" is a different answer from "Alice" to the question this
    # table exists for. Revoking the key leaves the row — and its name on
    # `via`, because a revoked token is kept, only a deleted one is lost.
    api_token = models.ForeignKey(
        "accounts.ApiToken", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="moderation_actions",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action} by {self.actor or 'system'}"

    @classmethod
    def record(
        cls, actor, action, submission=None, event=None, detail="", token=None
    ):
        return cls.objects.create(
            actor=actor,
            action=action,
            submission=submission,
            event=event,
            detail=detail[:300],
            api_token=token,
        )


class SubmissionQuota(models.Model):
    """Per-user daily caps.

    Two separate limits because they protect different things: submissions
    protect the moderators' attention, enrichments protect the API bill. A user
    who repeatedly re-reads pages without submitting anything costs money
    without ever reaching the queue.

    Neither cap applies to a moderator. The submission cap protects the
    moderators' attention, and a moderator filling the queue is spending their
    own; the first real use of the site hit the cap while seeding it from the
    municipal calendars. The enrichment cap protects the bill, but a moderator
    already holds unmetered paid actions (the bulk refresh), and what actually
    bounds the bill is `AIConfig`'s daily spend cap, which applies to everyone.
    Ordinary users with a legitimately large load get a raised per-user limit
    in the admin instead — that is what the editable fields are for.
    """

    DEFAULT_SUBMISSIONS_PER_DAY = 10
    DEFAULT_ENRICHMENTS_PER_DAY = 25

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="quota"
    )
    submissions_per_day = models.PositiveSmallIntegerField(
        default=DEFAULT_SUBMISSIONS_PER_DAY
    )
    enrichments_per_day = models.PositiveSmallIntegerField(
        default=DEFAULT_ENRICHMENTS_PER_DAY
    )

    def __str__(self):
        return f"Quota for {self.user}"

    @classmethod
    def for_user(cls, user):
        quota, _ = cls.objects.get_or_create(user=user)
        return quota

    @staticmethod
    def _since_midnight():
        return timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)

    def submissions_today(self):
        return Submission.objects.filter(
            submitted_by=self.user, created_at__gte=self._since_midnight()
        ).count()

    def enrichments_today(self):
        from enrichment.models import EnrichmentRun

        return EnrichmentRun.objects.filter(
            submission__submitted_by=self.user,
            created_at__gte=self._since_midnight(),
        ).count()

    @property
    def is_exempt(self):
        return self.user.is_moderator

    def may_submit(self):
        return self.is_exempt or self.submissions_today() < self.submissions_per_day

    def may_enrich(self):
        return self.is_exempt or self.enrichments_today() < self.enrichments_per_day


class InboundEmailQuerySet(models.QuerySet):
    def needs_a_look(self):
        """Mail a person should read: triage could not, or would not, queue it.

        Spam is deliberately not here — it is the bulk of any public inbox —
        but it is one click away under "All" because a model calling a real
        event spam is exactly the mistake a moderator needs to be able to undo.
        """
        return self.filter(
            status__in=InboundEmail.NEEDS_A_LOOK, handled_at__isnull=True
        )


class InboundEmail(models.Model):
    """One message from the submissions mailbox, and what triage made of it.

    Every message is kept, spam included, so a verdict can be questioned:
    the model decides what reaches the queue, and a moderator can always see
    what it turned away and send it back through with "it's an event".
    """

    class Status(models.TextChoices):
        RECEIVED = "received", "Waiting for triage"
        QUEUED = "queued", "Sent to the queue"
        INCOMPLETE = "incomplete", "An event, but not enough to list"
        NOT_EVENT = "not_event", "Not an event"
        SPAM = "spam", "Spam"
        FAILED = "failed", "Could not be triaged"
        IGNORED = "ignored", "Ignored (bounce or auto-reply)"
        LIMITED = "limited", "Sender over the daily limit"

    NEEDS_A_LOOK = (
        Status.INCOMPLETE, Status.NOT_EVENT, Status.FAILED,
    )

    class SenderCheck(models.TextChoices):
        # From the receiving server's topmost Authentication-Results header —
        # the only one the sender cannot have written themselves.
        PASS = "pass", "Verified by the sender's domain"
        FAIL = "fail", "Failed the sender's domain check"
        NONE = "none", "Not verified"

    # Message-ID, or a hash of the message when it has none. Unique so a
    # poll that dies between storing a message and flagging it read cannot
    # turn one email into two submissions on the next run.
    message_key = models.CharField(max_length=255, unique=True)
    from_address = models.EmailField(max_length=254)
    from_name = models.CharField(max_length=200, blank=True)
    subject = models.CharField(max_length=300, blank=True)
    body = models.TextField(blank=True)
    attachment_names = models.JSONField(default=list, blank=True)
    sender_check = models.CharField(
        max_length=4, choices=SenderCheck.choices, default=SenderCheck.NONE
    )
    # Mail a machine sent: auto-replies, mailing lists, newsletters. Still
    # triaged — a venue's newsletter is a fine source of events — but never
    # answered, which is what keeps two auto-responders from talking forever.
    is_automated = models.BooleanField(default=False)

    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.RECEIVED
    )
    triage_reason = models.CharField(max_length=500, blank=True)
    replied_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
    )
    handled_at = models.DateTimeField(null=True, blank=True)

    received_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = InboundEmailQuerySet.as_manager()

    class Meta:
        ordering = ["-received_at"]
        indexes = [models.Index(fields=["from_address", "received_at"])]

    def __str__(self):
        return f"{self.from_address}: {self.subject or '(no subject)'}"

    @property
    def needs_a_look(self):
        return self.status in self.NEEDS_A_LOOK and self.handled_at is None
