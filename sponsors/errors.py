class SponsorError(Exception):
    """Something the person pressing the button should be told, in words."""


class CodeError(SponsorError):
    """A promo code that worked when the page was drawn and doesn't now."""
