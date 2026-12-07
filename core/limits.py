"""Sizes shared by models and the forms in front of them."""

# Django's URLField defaults to 200 characters, and a link copied out of an ad
# or a newsletter carries twice that in tracking parameters alone. The plain
# forms had no limit at all, so such a link passed validation and then failed
# the INSERT on Postgres — a 500 that SQLite, which ignores varchar lengths,
# never showed locally. Every URL column and every URL form field takes this,
# so a link that really is too long is a message beside the box.
URL_MAX_LENGTH = 2000
