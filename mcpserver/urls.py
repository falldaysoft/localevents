from django.urls import path

from . import oauth_views, views

urlpatterns = [
    # Both spellings: a client posting to the one without the slash cannot
    # be redirected, because a redirect drops the body.
    path("mcp", views.endpoint),
    path("mcp/", views.endpoint, name="mcp"),
    # Where an app that got a 401 looks to learn how to sign in. The second
    # is the form the spec builds from the resource's own path.
    path(
        ".well-known/oauth-protected-resource",
        oauth_views.protected_resource,
        name="oauth_protected_resource",
    ),
    path(".well-known/oauth-protected-resource/mcp", oauth_views.protected_resource),
    path(
        ".well-known/oauth-authorization-server",
        oauth_views.authorization_server,
        name="oauth_authorization_server",
    ),
    path("oauth/register/", oauth_views.register, name="oauth_register"),
    path("oauth/authorize/", oauth_views.authorize, name="oauth_authorize"),
    path("oauth/token/", oauth_views.token, name="oauth_token"),
]
