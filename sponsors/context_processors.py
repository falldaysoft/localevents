from .models import SponsorConfig


def sponsors(request):
    """Whether the footer offers sponsorship to this reader.

    Defensive like the other footer processors: an error page renders these
    too, and must not need the database.
    """
    try:
        return {"SPONSORS_ON": SponsorConfig.load_for(request.user).on_sale}
    except Exception:
        return {"SPONSORS_ON": False}
