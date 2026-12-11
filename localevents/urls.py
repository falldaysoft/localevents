from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("allauth.urls")),
    path("", include("accounts.urls")),
    path("moderate/", include("moderation.urls")),
    # Also under moderate/, and safe beside it: moderation's only greedy route
    # is <int:pk>, which cannot match "pages" or "media".
    path("moderate/", include("content.mod_urls")),
    path("moderate/", include("digest.mod_urls")),
    path("moderate/", include("sponsors.mod_urls")),
    # Bearer-token JSON for agents. Mounted apart from the form routes so the
    # prefix and the access rule line up, as moderation's do.
    path("api/", include("submissions.api_urls")),
    # The same token, spoken as the Model Context Protocol.
    path("", include("mcpserver.urls")),
    path("", include("submissions.urls")),
    path("", include("digest.urls")),
    path("", include("sponsors.urls")),
    path("", include("content.urls")),
    path("", include("web.urls")),
]
