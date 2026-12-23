import hashlib
import secrets

from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class User(AbstractUser):
    """A registered submitter.

    Login is by email (see ACCOUNT_LOGIN_METHODS), so `email` carries the
    uniqueness constraint that `username` would normally have. `username` is
    still required, but only as the public display name shown against a
    listing — it is never used to authenticate.
    """

    class ColorMode(models.TextChoices):
        AUTO = "auto", "Automatic"
        LIGHT = "light", "Light"
        DARK = "dark", "Dark"

    email = models.EmailField("email address", unique=True)
    # On the account rather than in a cookie, so it follows the person to
    # their other devices. base.html is what reads it.
    color_mode = models.CharField(
        max_length=5, choices=ColorMode.choices, default=ColorMode.AUTO
    )

    def __str__(self):
        return self.username or self.email

    @property
    def display_name(self):
        return self.username or self.email.split("@")[0]

    @property
    def is_moderator(self):
        return self.is_superuser or self.groups.filter(name="Moderators").exists()


def default_scopes():
    return ["submit"]


class ApiTokenQuerySet(models.QuerySet):
    def active(self):
        return self.filter(revoked_at__isnull=True)


class ApiToken(models.Model):
    """A key an agent presents instead of a browser session.

    Only a hash is stored. The key is shown once, on the profile page that
    made it, and a leaked database backup then hands out nothing usable. The
    key is 32 random bytes, so a fast hash is enough — a slow one guards
    against guessing, and nobody is guessing this.

    A token acts as its owner and nothing more: it is read by the API views'
    own decorator, never by an authentication backend, so a moderator's token
    opens `/api/` and not `/moderate/`.

    What it may do is a scope chosen when it is made, not implied by its
    owner's role. `submit` covers the owner's own listings. `moderate` covers
    the queue, and is opt-in per token: a moderator's scouting script cannot
    reject anything unless they ticked the box for that key. Role still caps
    scope — see `granted_scopes`.
    """

    PREFIX = "le_"

    SUBMIT = "submit"
    MODERATE = "moderate"
    SCOPES = {
        SUBMIT: "Send and manage your own listings",
        MODERATE: "Work the moderation queue",
    }
    # Each key is a standing way in, and a list too long to read is a list
    # nobody prunes.
    MAX_LIVE_PER_USER = 5

    user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="api_tokens"
    )
    name = models.CharField(
        max_length=80, help_text="Which agent or script holds this key."
    )
    key_hash = models.CharField(max_length=64, unique=True)
    # Enough of the key to tell two tokens apart on the profile page.
    hint = models.CharField(max_length=12)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    scopes = models.JSONField(default=default_scopes)
    # Both blank for a key made on the profile page, which lasts until it is
    # revoked and opens every agent door. An app that signed in through
    # OAuth gets a key that runs out within the hour and is good for the one
    # service it was issued for — see mcpserver.oauth.
    expires_at = models.DateTimeField(null=True, blank=True)
    audience = models.CharField(max_length=20, blank=True)

    objects = ApiTokenQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.hint}…)"

    @staticmethod
    def hash_key(key):
        return hashlib.sha256(key.encode()).hexdigest()

    @classmethod
    def issue(cls, user, name, scopes=(SUBMIT,)):
        """Make a token and return it with the only copy of its key."""
        unknown = set(scopes) - set(cls.SCOPES)
        if unknown:
            raise ValueError(f"Unknown scope: {', '.join(sorted(unknown))}")
        key = cls.PREFIX + secrets.token_urlsafe(32)
        token = cls.objects.create(
            user=user,
            name=name.strip()[:80] or "Unnamed",
            key_hash=cls.hash_key(key),
            hint=key[: len(cls.PREFIX) + 6],
            scopes=sorted(scopes),
        )
        return token, key

    @property
    def granted_scopes(self):
        """What this token may do right now, which role can narrow.

        Worked out on every use rather than stored: a moderator removed from
        the group keeps the row, and its `moderate` must stop with the role.
        The token itself does not die — `submit` is something any account may
        hold, so a demoted moderator's key goes on managing their own
        listings wherever an ordinary user's would.
        """
        scopes = set(self.scopes) & set(self.SCOPES)
        if not self.user.is_moderator:
            scopes.discard(self.MODERATE)
        return scopes

    def can(self, scope):
        return scope in self.granted_scopes

    @property
    def scope_labels(self):
        return [self.SCOPES[s] for s in sorted(self.granted_scopes)]

    @classmethod
    def authenticate(cls, key):
        """The live token for this key, or None."""
        if not key or not key.startswith(cls.PREFIX):
            return None
        token = (
            cls.objects.active()
            .select_related("user")
            .filter(key_hash=cls.hash_key(key), user__is_active=True)
            .first()
        )
        if token and token.expires_at and token.expires_at <= timezone.now():
            return None
        return token

    def new_key(self, lifetime=None):
        """Replace the key, keeping the row — and so everything that names it.

        A submission or an audit row points at the token that made it. An
        app that signs in through OAuth changes its key every hour, and if
        each were a new row, "sent by" would name forty different things.
        """
        key = self.PREFIX + secrets.token_urlsafe(32)
        self.key_hash = self.hash_key(key)
        self.hint = key[: len(self.PREFIX) + 6]
        self.expires_at = timezone.now() + lifetime if lifetime else None
        return key

    @property
    def is_connection(self):
        return bool(self.audience)
