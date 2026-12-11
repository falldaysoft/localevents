"""Who is calling `/mcp/`."""

from django.http import JsonResponse
from django.urls import reverse

from accounts.models import ApiToken

from . import oauth


def token_from(request):
    """The live token in the Authorization header, or None."""
    scheme, _, key = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return ApiToken.authenticate(key.strip())


def challenge(request):
    response = JsonResponse(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32600,
                "message": "Sign in, or send an API token as 'Authorization: "
                "Bearer <token>'. Tokens are made on your profile page.",
            },
        },
        status=401,
    )
    # An app that can sign a person in reads where to start from this.
    metadata = oauth.base_url() + reverse("oauth_protected_resource")
    response["WWW-Authenticate"] = (
        f'Bearer resource_metadata="{metadata}", scope="{ApiToken.SUBMIT}"'
    )
    return response
