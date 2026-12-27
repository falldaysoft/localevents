# Sign in with Google

The button is hidden until a site has a Google OAuth client. Setting one up
takes a Google Cloud project and two lines in the instance's `.env`.

One project can serve several sites: they share its consent screen, and each
site gets its own client. The consent screen has one name and logo, so name it
after whoever runs the sites. A site that should show its own name needs its
own project.

## In the Google Cloud console

Open **Google Auth Platform** in the project.

1. **Branding**: add the site's domain (`events.example.org` goes in as
   `example.org`) under Authorized domains. The app name, home page and privacy
   policy here are shared by every site in the project.
2. **Audience**: External, and published ("In production"). In "Testing", only
   people on the test list can sign in.
3. **Data access**: `openid` and `email`, nothing else. Google's sensitive-scope
   review doesn't apply to these.
4. **Clients**: create a client, type *Web application*, with this redirect URI,
   matching exactly, trailing slash included:

       https://events.example.org/accounts/google/login/callback/

   For local work, make a separate client with
   `http://localhost:8000/accounts/google/login/callback/`.

Until Google verifies the branding, people see a domain rather than the app's
name. For verification, every authorized domain has to be confirmed in Search
Console by an owner or editor of the project.

## On the site

Put the client's two values in the instance's `.env` and recreate the
containers with `docker compose up -d`:

    GOOGLE_CLIENT_ID=...apps.googleusercontent.com
    GOOGLE_CLIENT_SECRET=...

The button then appears on the sign-in and sign-up pages, and a Google row on
the account page.

## Who lands where

- Someone new gets an account with their address already confirmed and a
  placeholder display name ("Member"), which they can change.
- A Gmail or Google Workspace address opens the account it already has here.
- Any other address that already has an account is asked to sign in as usual
  and connect Google from the account page.
