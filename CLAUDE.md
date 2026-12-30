# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# localevents

Community event listing hub for one town or region. Django 6 on the falldaysoft
stack. MIT licensed.

**The central constraint: `localevents` is the reusable product; a running site
like a specific town's events page is an *instance*.** No community's name,
coordinates, timezone, or content may appear in Python, templates, or chart
defaults. It goes in environment variables, in the admin-editable `SiteConfig`,
or in an untracked overlay under `instances/`. `tests/test_reusability.py`
enforces this — it greps the whole tree for `BANNED_SUBSTRINGS` — and will fail
the build.

`docs/STATE.md` is the working note for what is built, what is *verified against
reality* versus merely tested, and what is next. Read it before starting a phase.

## Commands

```bash
make install      # create .venv (python3.14) and install
make dev          # runserver on :8000
make worker       # background task worker — REQUIRED, see below
make stop         # kill any stray runserver/db_worker
make test         # pytest
make check        # system checks + missing-migration check
make migrate
make superuser

make deploy INSTANCE=<name>                 # by hand (rollback, redeploy); deploys HEAD
make deploy INSTANCE=<name> TAG=<full-sha>  # CI tags with the *full* 40-char SHA
```

One file, one test, or by name. **`DEBUG=true` is not optional** — without it
`DATABASE_URL` is unset and every test errors at setup with "settings.DATABASES
is improperly configured", which looks like a broken checkout and is only a
missing environment variable:

```bash
DEBUG=true .venv/bin/python -m pytest tests/test_moderation.py -q
DEBUG=true .venv/bin/python -m pytest tests/test_moderation.py::test_assignment_is_a_toggle -q
DEBUG=true .venv/bin/python -m pytest -k rising -q
```

**When asked to start the server, start both processes.** `make dev` alone
looks fine but silently does no enrichment, geocoding, feed polling, or email —
all of that runs on the queue. Run `make worker` alongside it. `db_worker`
autoreloads by default, which kills tasks mid-flight when files change; pass
`--no-reload` when a run matters.

**Restart both after a model or migration change.** A server holding a
pre-migration model definition omits the new column from its INSERT and fails
with `NOT NULL constraint failed` — which looks like a schema bug and is not.
The same goes for templates: more than once, "my fix didn't work" turned out to
be a stray `runserver` from an earlier session still bound to the port. Check
`ps aux | grep runserver` before believing a puzzling result.

**`runserver --noreload` serves stale templates.** Django caches compiled
templates even in development and relies on the autoreloader to drop that cache
when a file changes, so `--noreload` means template edits are invisible until a
restart — a fixed template rendering its old text, which reads exactly like the
fix not working. Same symptom as the stray process above, different cause.

`createsuperuser` produces an account that **cannot sign in** — email
confirmation is mandatory and a shell-created account has no confirmation mail
to click. Follow it with `manage.py verify_email you@example.com`, or use
`/claim/`, which verifies as it goes.

## Layout

Ten apps, split by who acts rather than by data:

- **`events`** — the domain: `Venue`, `Organizer`, `Category`, `Event`,
  `Occurrence`, `Interest`, plus `GeocodeThrottle` and the geocoding tasks.
- **`submissions`** — the submitter's path: `Submission`, `SubmissionMessage`,
  `ModerationAction`, the enrichment task, and `services.save_event_from_draft`,
  plus `api.py`, the same path as bearer-token JSON for moderators' agents.
- **`moderation`** — **no models.** It reads `submissions`' models. Every view
  sits behind one `moderator_required` decorator, and a whole app under one rule
  is far easier to audit than a mixed one.
- **`enrichment`** — `fetcher` (the SSRF boundary), `structured` (schema.org),
  `llm`, `pipeline` (which orders those three), `EnrichmentRun` (the cost record).
- **`content`** — `Page` and `Image`, the small CMS. Its moderator screens mount
  under `/moderate/` from `mod_urls.py`; its public routes (`/p/<slug>/`, the
  image blobs) mount at the root from `urls.py`. Two url modules so the prefix
  and the access rule line up exactly.
- **`web`** — public browse, filters, map geojson, `/healthz`.
- **`accounts`** — custom `User` (email is the credential, username is only a
  display name), `/claim/`, profile, and `ApiToken` (made there, moderators only).
- **`digest`** — the weekly email: `Subscriber`, `DigestRun`,
  `DigestDelivery`; `content` (what one reader's email says), `sending` (when
  and to whom), and moderator screens under `/moderate/digest/` from
  `mod_urls.py`, split from its public `urls.py` the way `content` is.
- **`sponsors`** — paid placements: `SponsorConfig` (prices, limits, the
  Stripe keys) and `SponsorOrder`; `payments` (the only module that talks to
  Stripe), `services` (every state change), buyer pages under `/sponsor/` and
  the queue under `/moderate/sponsors/` from `mod_urls.py`.
- **`mcpserver`** — `/mcp/`, the same paths as tools for an agent: `views`
  (the protocol), `registry` (which token may call what), `tools` (handlers
  that call the services), and `oauth` for apps that sign a person in
  instead of being handed a token.
- **`core`** — the `SiteConfig` and `AIConfig` singletons, the CSP middleware,
  the housekeeping command run hourly from the VM's crontab.

## Architecture notes

**Background tasks.** Django 6 ships the `django.tasks` API (`@task`,
`.enqueue()`); the `django-tasks` package supplies the DatabaseBackend and the
`db_worker` command. Pinned `<0.12` because 0.12 dropped the database backend.
Verified working together — `from django.tasks import task` enqueues through
the django-tasks backend.

**A single un-importable queued task kills the worker.** The backend resolves
`task_path` with `import_string` and lets the ImportError propagate, so one bad
row stops *all* background work — enrichment, geocoding, email, feed polling —
and the only symptom is a worker that won't stay up. The realistic way to hit
this is renaming or moving a task function while rows referencing the old path
are still queued. If the worker crashes on boot with an ImportError, look at
`DBTaskResult` for stale `task_path` values before anything else. Renaming a
task function is therefore a two-step deploy, or needs the old queue drained
first.

**Nominatim geocoding is throttled globally.** Their policy is 1 request/second
and it applies across every process, so an in-process sleep is not enough with
more than one worker or pod. Geocoding claims a `GeocodeThrottle` singleton row
with `select_for_update()`, waits out the remainder of the second, then calls.
A venue geocodes once and caches forever, so volume is low — the case that
stresses this is a bulk import introducing many new venues at once. The
`USER_AGENT` setting is load-bearing: Nominatim blocks requests without a
contactable UA. Note `select_for_update()` is a **no-op on SQLite**, so local
development cannot prove this one.

**The region is a preference to the geocoder, never a fence.** Two live
misplacements on one instance: an address-only rung matched a street of the
same name in another country and the ladder stopped there, though the
name-only rung below it resolved to the right place; and a village name that
is also a neighbourhood of a big city came back as the city's railway station.
So `MAP_BBOX` goes to Nominatim as a `viewbox` (which ranks results inside it
first) and an out-of-region hit does not end the ladder — it is kept only if
no lower rung lands inside. It is deliberately *not* `bounded=1`, because a
hall just over the county line must still resolve so a moderator can decide
whether it belongs; that is what `OUT_OF_REGION` is for. The admin's "queue
for geocoding again" action enqueues directly, and housekeeping sweeps
pending venues, because for a while the action only set a status that nothing
read.

**A site with no superuser is unclaimed.** `/claim/` creates the first
administrator from the browser and marks the address verified as it goes,
because the person who configures SMTP cannot be gated on SMTP working. It is
first-come-first-served by choice: every gate worth having needs a secret
delivered by `docker exec`, which is the thing the page exists to remove. The
page 404s once any superuser exists, and `accounts.claim` latches that answer
per process — so it fails closed, and a site that loses its last superuser
stays closed until a restart.

**A passkey is a way in, never a second step.** allauth's `mfa` app is here
only because it implements WebAuthn, and it does not distinguish "this account
has a passkey" from "this account has opted into 2FA": the moment any WebAuthn
authenticator exists, its `AuthenticateStage` interrupts every *password* sign-in
to demand the key as well. That is two-factor authentication arrived at by
setting up Touch ID, on a site where the worst an account can do is list a
jumble sale — and with TOTP and recovery codes deliberately out
(`MFA_SUPPORTED_TYPES`), a passkey that lives in one laptop's enclave is a
lockout rather than a second factor. `accounts.adapter.AccountAdapter` drops
that stage from `get_login_stages()`, which is the only reason a custom account
adapter exists; email verification, which is not a factor, stays. Passkey
*login* is untouched — it is not a stage, it is the alternative to the password
on the sign-in page. Two tests in `tests/test_profile.py` hold this, because an
allauth upgrade restoring the default would present as a security feature
rather than a regression.

**Google sign-in opens the account the address already has, when Google runs
that address.** `accounts.adapter.SocialAccountAdapter` holds the rules. A
returning person is matched on Google's permanent id, never on email. The first
time, a Gmail or Workspace address (`hd`) opens the existing account, which
grants nothing a password reset would not; any other address that already has an
account is sent to sign in and connect from the profile page, because Google
checked it once and it may have changed hands. An account whose address was
never confirmed loses its password and passkeys before its owner is let in. Only the
address is asked for, never the name or photo, so someone new picks a display
name (`SocialSignupForm`) before the account exists. The address is shown there
but is not a field, because an edited one would be unproven. The client comes from `GOOGLE_CLIENT_ID` and
`GOOGLE_CLIENT_SECRET`; with either blank there is no button and the URLs 404.
`form-action` in the CSP lists accounts.google.com, because Chrome applies it to
the redirect. Setup is in `docs/GOOGLE_SIGN_IN.md`.

**Two orthogonal axes on `Event`.** `listing_type` (one-off vs series) controls
*collapsing* — a weekly class must never emit 52 cards. `prominence`
(featured/listed/quiet/background) controls *placement* and is set by a
moderator. Conflating them is how a listing site turns into noise. Every
public query goes through `Occurrence`, not `Event`: "what's on this weekend"
is a question about dates. There is deliberately no concept of an online event.

**Quiet is the tier for a listing that belongs on the site but not on the
front page.** A busy instance hit the front page's 120-card cap with library
talks and club meetings, and Background was the wrong home for them — it is
title-ordered and dateless, built for standing weekly programs. A Quiet
listing keeps its date and appears in full wherever a reader has asked a
narrower question (a venue page, a category page, any active filter, the
HTMX fragment included), and on the front page only within
`SiteConfig.quiet_horizon_days`, folded under its day as "+3 more" in a
`<details>`. `web.listing._listing` takes the horizon as a parameter and only
`index` passes one, so the venue and category pages cannot drift from the
front page by accident. The horizon is applied in SQL inside `EventFilter.quiet`
rather than by dropping rows after the slice. The values are integers sorted
most-prominent-first, so adding the tier renumbered Listed and Featured;
`events/migrations/0006` does that with one UPDATE and reverses cleanly.
Promotion from Quiet goes straight to Listed — a promotion means "onto the
front page", and Quiet is where a moderator *demotes* to.

**A browse page is a run of whole days, not a count of cards.** The front
page took the first 120 cards and stopped, and on a busy instance that meant
everything past about the fourth week was silently absent — no "more", no
hint. `web.listing._listing` now ends a page between two days once it has
spent about `PAGE_CARDS` cards, and a "Later — from Sat 7 November" link
carries on with `?from=<date>`. Days rather than page numbers because the
river theme groups by day (a numbered break would split a day and print its
count wrong on both halves) and because a date is a URL worth sharing. The
cut is a filter on the `next_start` annotation, never a later `now`: moving
`now` would re-collapse a weekly listing to a later date and show it on
every page. A first day busier than the budget is shown whole, and the
first page always runs through this week's Sunday — the following Sunday
from Saturday on — because "this week and this weekend" is the question the
front page exists to answer (`_first_page_floor`). Pinned
featured listings and programs are outside the date run, so they are on the
first page only. Featured listings are capped at `FEATURED_CAP` (3) unless
more than that fall within `FEATURED_HORIZON` (30 days) — a pile of far-off
picks pushed the first day below the fold — and one that misses the cut is
not hidden but joins the date run as an ordinary card on its own day, so a
moderator's pick is moved, never taken away. Finding a page's end costs a
second pass (a budget-sized slice to find the day, then each run cut there).
Folded Quiet listings cost nothing against the budget, while unfolded ones (a venue page) count like any card. `from` is read in the
view, not in `EventFilter`, so it is not a filter: `is_active` and the
horizon are unaffected, and the map and feeds ignore it. "My events" passes
`paged=False`, because it works out what has passed from what `_listing`
returned. The links are plain `<a>`, not HTMX, so the back button works.

**Moderator decisions go through `moderation/services.py`, never a view.** Four
things must move together — the event, the submission, the audit row, and the
mail to the submitter — and a view that did three of the four would look fine in
review and leave someone waiting forever. That mail is queued with
`transaction.on_commit`, so a decision that rolls back never mails anyone.

**Moderators are mailed when something reaches the queue.** For a long time
the site mailed the submitter about every decision and nobody about the thing
to decide, so a stranger's listing waited until a moderator happened to look.
`save_event_from_draft` — the one door all three ways in share — queues
`moderation.tasks.email_moderators` on commit: every active superuser and
member of Moderators except the submitter, one message each so addresses are
not shown to each other. An agent's submission sends none (a scouting run is
forty at once and its owner is watching), and the task sends nothing if the
submission has left the queue by the time the worker runs.

**A likely duplicate is shown to the moderator, never blocked.** Two
copies of one fair, submitted from two different pages, were both published
because each looked fine alone. `events.duplicates.possible_duplicates`
matches a similar title on dates within a day of each other, or the same
source page, against published *and pending* events — two copies waiting in
the queue at once is how both get approved. Venue is not required to match,
since the copy that got through had none. The review screen lists the twins
and the queue marks the row; approval stays available, because two open mics
on one night at different halls are two events.

**`submissions.services.save_event_from_draft` creates *or updates*.** When a
moderator asks a question, the submission goes back to its owner with the event
already created, and a second confirmation has to update that event. An earlier
create-only version forked it: the queue entry pointed at an abandoned row while
the answer sat in an event nobody was looking at. It also replaces occurrences
rather than merging them, and never touches `prominence`.

**An occurrence has a duration, and every layer has to honour it.** Two
different things are called "multi-day" and they break in opposite directions.

A *span* is one occurrence running continuously across days — a festival from
Friday evening to Sunday afternoon. It disappears if any query asks "does it
*start* in this window", because on Saturday it started yesterday. So the test
is overlap, not containment: `events.models.occurrence_overlaps` is the single
definition, used by the browse filters, `active_venues` and
`Event.upcoming_occurrences`. An occurrence with no stated end counts as ending
when it starts, which keeps the ordinary single-instant case identical.

A *repeat* is several occurrences with different hours — a market open Fridays
9–2 and Saturdays 7–2. It loses its hours if the form has one "ends at" box and
a list of bare dates, which is what it had: every closing time but the first
was stored as null. Dates are now an `OccurrenceFormSet`, every row carrying
its own start, end and note, with no privileged first row.

Two consequences worth knowing. `web.filters` annotates `next_start` and
`next_end` with a **subquery**, not two `Min()` aggregates — `Min` skips nulls,
so the two aggregates straddle different occurrences the moment one has an end
and another does not, and the card prints one date's start beside another's
finish. And templates must never format an end on its own: `{% occurrence_when %}`
in `events/templatetags/event_dates.py` owns the three shapes (no end, ends the
same day, ends later), because the obvious `{{ o.end|date:"H:i" }}` renders a
weekend-long festival as "Fri 5 Sep, 18:00 – 17:00".

**A listing can be re-read from its source page, and a human still decides.**
Two things go stale after approval: the page (a time moves, dates are added)
and *our reading of it* — an event entered before occurrences carried their own
hours holds one date where the page always listed six. `events/refresh.py`
re-runs the same pipeline against `event.source_url` on the worker, stores the
result as an `EventRefresh`, and shows a moderator each field the page now
disagrees with, current value beside new, with a checkbox. Nothing is written
without a tick, because after publication there is no submitter left in the
loop and a rewritten page would otherwise silently replace a listing a human
already checked. Four rules fall out of that and each is tested: a refresh
never proposes *emptying* a field (a page redesigned into a JavaScript shell
extracts as a title and nothing else); never proposes a boolean as False (the
schema defaults them, so False is indistinguishable from "didn't say"); never
touches status, prominence, listing type or slug; and only replaces dates from
today onward, or re-reading a weekly class in its ninth month would delete
every date it had ever run. Categories are added to, never replaced. There is a
bulk `EventAdmin` action for the backlog case, and its results queue under
`/moderate/refreshes/` — the daily `AIConfig` spend cap is what stands between
that action and a surprising bill.

**Anything a submitter can enter, a moderator can correct — on one screen.**
`/moderate/event/<pk>/edit/` carries the whole listing: the text, the dates,
the venue and the organiser. It did not, and both gaps failed the same way.

The dates were a screen of their own (`/moderate/event/<pk>/dates/`) on the
reasoning that a mistake in a date sends someone to a locked hall while a
mistake in a summary is merely embarrassing. What that bought was a screen
nobody found — linked from the bottom of a long form, below "Links" — and a
moderator who cannot find the date editor does not make a careful decision
about dates, they make none. The rows are on the edit form now; what actually
protects a date is the formset's validation and `set_occurrences` writing only
the keys a row carries, and neither depends on where the rows render. The
event and its dates are validated as a pair and neither is written unless both
pass, so a rejected date can never be dropped while the title save reports
success. The old URL redirects rather than 404s, because it was handed out.

Venue and organiser were foreign-key dropdowns, which cannot express "the hall
is right but its address is wrong" and cannot express a venue nobody has
entered yet — so the correction a reader is most likely to report was the one
thing only the Django admin could make. Both are the submitter's text fields
now, from `events.forms.PlaceFieldsMixin`, which both forms share. The rule
for turning text back into records is in `events.services.set_venue`: changing
the **name** or town points the event at a different venue and leaves the old
record alone (a rename must not rename a hall out from under twelve other
listings — that is what the dropdown was protecting), while changing only the
**address** writes through to the shared record and re-queues the geocode,
because the stored coordinates are now for the wrong building. Hand-set
coordinates survive, since `geocode_venue` returns early on `MANUAL`.

The moderator's formset still differs from the submitter's in exactly two
ways: a `Cancelled` box (keeps the date listed and struck through, which is
what a reader who already has it in their calendar needs) and
`reject_all_past = False`, because the wrong-year guard is aimed at an
extraction a submitter is rubber-stamping and a moderator fixing the record of
a past event is doing something ordinary.

**`events/services.py` owns the writes more than one path makes.** `venue_for`,
`set_venue`, `organizer_for` and `set_occurrences` are shared by the submission
confirmation, the moderator's edit form and the refresh. When only the
submission path had them, the map grew a second pin the moment another path
created a venue the first would have reused. `set_occurrences` writes only the
keys a row actually carries, which is what lets a refresh restate a page's
dates without un-cancelling one a moderator cancelled.

**`/moderate/events/` is where listings already on the site get re-tiered,
taken down and put back.** The queue judges a submission once; this screen is
for the hundred published listings a moderator wants to reclassify without
opening each one. Every row carries the tier as a segmented control, the
moderator's own "Interested" mark, and Unpublish / Duplicate / Republish, each
an HTMX `hx-post` that swaps the row in place and falls back to a plain form
POST. The services behind them (`set_tier`, `unpublish`, `republish`) each
write a `ModerationAction`, because a quick button with no record is how "who
took that down?" becomes a mystery; the interest toggle does not, since the
`Interest` row already names the user and a log full of stars would bury the
decisions. Two `Event.Status` values exist for this — `UNPUBLISHED` and
`DUPLICATE` — rather than reusing `REJECTED`, so the screen's Removed view
can say why a listing is gone; both fall out of public view because every
public query keys on `PUBLISHED`, and both are reversible. The list is read
through `services.annotated_events`, not `EventFilter.apply`, because the
filter drops anything without an upcoming date and this screen exists partly
to find those. No mail is sent on unpublish, matching the edit form's status
field, which has always unpublished silently.

**The reader's star is a POST behind CSRF, and that is the bot protection.**
`POST /events/<slug>/interest/` toggles an `Interest` row; a signed-in reader
is their account, an anonymous one is a signed `visitor` cookie handed out on
the *first click*, never on page view, so browsing leaves nothing behind. The
row stores an HMAC of the cookie id and deliberately not the IP — a phone's
address changes daily and a mark the site forgets by tomorrow is not the
remembering it promised; the IP goes to a per-address hourly cap on the
default (locmem, per-process) cache instead, sized to catch a scanner that
submits every form it sees. There is no user-agent sniffing, honeypot or
captcha: crawlers, prefetchers and unfurlers GET and hold no CSRF cookie, and
the signal cannot move an event between tiers anyway. Signing in folds the
device's anonymous marks into the account through Django's `user_logged_in`
(every way in ends in `auth.login`), re-pointing rows with an UPDATE so the
counter is not bumped twice and deleting the twin where the account already
marked the same event. `events.services.toggle_interest` is the one writer;
the moderator's star on `/moderate/events/` calls it. Listings test each
card against one set of marked ids fetched per request, which is only
correct because nothing is page-cached. River's card is one stretched link,
so its star is lifted above that overlay with a `z-index` — the one control
a river card carries. `/mine/` is "My events": the viewer's marks through
`_listing` (so they collapse and tier like the front page), the ones that have
passed by name, and, signed in, their submissions; the old `/submit/mine/`
redirects there because it was handed out in mail.

**The crowd nominates, a human decides.** The "Interested" count feeds a mod
*Rising* queue and breaks ties within a prominence tier; it can never move an
event between tiers. That is why anonymous interest with weak cookie/IP dedup
is acceptable — the signal's power is bounded by design. Rising ranks
`interest_count` against its own *tier's* average, floored by
`MIN_INTEREST_TO_RISE`, because a ratio over a tiny population is nonsense:
promote the one busy event out of a tier and whatever remains *becomes* that
tier's average.

**Enrichment tries structured data before the LLM.** schema.org `Event` markup
is exact, instant, and free; only pages without it cost a model call. The
endpoint and model are set in the admin (`AIConfig`), not in code, so they can
be swapped and compared without a redeploy. `EnrichmentRun` records endpoint,
model, tokens, and cost for every attempt — including the free ones and the
failures, because that is what makes "is the cheap model good enough"
answerable. There is a daily spend cap, and enrichment ships **disabled**.

**Search finds the words a listing doesn't use through `Event.keywords`.**
Search is `icontains` over the listing's text, so "pottery" never found the
Potter's Guild Sale. Stemming would not fix that: Postgres's English stemmer
reduces the two words to different roots. Matching on meaning (embeddings, a
search engine) is too much machinery for a few hundred listings. Instead each
listing carries a hidden, comma-separated list of the other words a reader
might type, tidied by `events.keywords.clean_keywords`. Search matches it and
category names, and readers never see it. Extraction writes it in the same
model call as everything else, and the schema.org path reads the page's own
`keywords`. Listings no model read (structured data, typed in by hand, an
agent that left the field out) get one small follow-up call,
`enrichment.keywords.fill_keywords`. It is queued only from
`save_event_from_draft` on a new listing, never from the moderator's form, so
keywords a moderator cleared stay cleared. Its write is conditional on the
field still being empty, so a person who typed while the worker was busy
keeps their words. The submitter sees and can edit the field like every other
extracted field. A refresh only ever adds to it, the same way categories are
handled. `manage.py fill_keywords` and an `EventAdmin` action backfill
existing listings against the daily spend cap.

**The OpenRouter path assumes nothing about response formats.** Support varies
across the models OpenRouter fronts, which is the reason to use it. Live
testing found `claude-sonnet-5` returning *no choices at all* for a strict
`json_schema` request — a 200 with an `error` object, not an HTTP error, so
naive code crashes indexing `choices[0]`. The client degrades
json_schema → json_object → no format, keeps the schema in the prompt
throughout, and validates the reply either way. What it learns is remembered on
`AIConfig.json_schema_probed_model` and retired automatically when the model
changes — that rejection measured 203 seconds, and paying it per enrichment is
not acceptable.

**Extraction is slow — budget for it.** Live runs against a busy council-style
page took 116s and 336s (~3k input tokens, ~$0.013). That is why this runs as a
background task with a polling spinner rather than in the request, and why
`STALE_ENRICHMENT_AFTER` is 20 minutes rather than something tighter. Note the
SDK `timeout` is a *read* timeout, not a wall-clock budget: a slowly streaming
response can exceed it, as one run did against a 90s setting. If a hard ceiling
is ever needed, it has to be imposed outside the client.

**Nothing an AI produced reaches a moderator unreviewed.** The submitter
confirms every extracted field first. That is what makes a cheap, imperfect
model an acceptable trade — a rough extraction costs a submitter a minute of
editing rather than putting invented-but-plausible details in front of someone
who will trust them. The load-bearing defence against the model's habit of
guessing the wrong *year* is not the prompt — a rule was added and the next live
run got it wrong anyway — it is `BaseOccurrenceFormSet.clean`, which rejects a
submission whose dates have *all* gone by. Deliberately the whole set and not
each row: both live misextractions were wrong uniformly, while a series sent
back with a moderator's question has legitimately lost a date or two by the
time its owner replies. Rejecting past rows one at a time would block that
resubmission to catch a mistake the set-level test already catches.

**The API is the one exception to that, and it is fenced accordingly.**
`/api/` (`submissions/api.py`) takes a listing as JSON from an agent that has
already read the page — the scouting that used to drive `/submit/` through a
browser by element position. There is no confirmation step, so an agent's
work reaches a moderator unconfirmed by any person. Three things make that
acceptable: only a **moderator's** token works at `/api/` (checked on every
request, so a demoted moderator's keys stop there with the role);
every submission records `api_token` and the queue and review screen say
"sent by an agent" with the key's name; and the payload is translated into a
form POST and run through the confirmation page's own `EventDraftForm` and
`OccurrenceFormSet`, so the wrong-year guard and every other rule apply
unchanged. Tokens are read by a decorator on the API views and never by an
authentication backend, so a token opens `/api/` and nothing else — and
because those views are `csrf_exempt`, a session cookie gets a 401 there.
`/api/extract/` is the web form's first step for an agent with only a link:
the site reads the page on the worker and parks the draft, and the agent
must post it back to `/api/submissions/<id>/` before anything is queued —
so on that path the agent stands where the submitter would, and the
model's reading is still checked before a moderator sees it. `GET /api/` is
the one view without a token, because a 401 is all an agent without one
would otherwise learn; a test holds its field list equal to what the parser
accepts. Because the moderator owns the agent, the queue row for an
agent's submission carries a one-click **Approve** (`quick_approve`, HTMX
swaps the row in place) whose buttons are the tiers — pressing Quiet
publishes as Quiet, and everything else stays as drafted; a listing a stranger typed
has no such button and the view refuses it, so the full review screen stays
the only path for anything a moderator has not already vouched for.
`dry_run` answers "is this already listed?" through
`events.duplicates.find_duplicates`, which takes parts rather than an Event
because saving a draft to ask would create a venue and queue its geocode.
The agent-facing guide is `docs/API.md`.

**`/mcp/` is the API as tools, and it keeps every rule the API was fenced
with.** `mcpserver` speaks the Model Context Protocol from one plain Django
view: the official SDK's HTTP server is ASGI and production is WSGI, and the
Streamable HTTP transport lets a server answer each POST with one JSON body
and no session. It answers both generations of client — the `initialize`
handshake up to 2025-11-25, and 2026-07-28, which dropped the handshake for a
version header on every request and `server/discover` — because nothing is
remembered between requests either way. Handlers are a call into
`submissions.listing` or `moderation.services` plus serialisation; a tool
counts as a view for the rule that decisions never live in one.
`submissions/listing.py` is what the API, the tools and inbound email share,
so the three cannot disagree about what a valid listing is.

What a token may do is a **scope chosen when it is made**, not implied by
role: `submit` (the owner's own listings) and `moderate` (the queue), the
second a box a moderator ticks per key, so a scouting script cannot reject
anything. Role still caps scope on every call (`ApiToken.granted_scopes`): a
demoted moderator's key loses `moderate` and keeps `submit`. `tools/list`
shows exactly what `tools/call` will accept, and a hidden tool is refused in
the words used for one that does not exist.

**No tool approves a submission or takes down a listing, and that is not an
omission.** Every field a moderating agent reads was written by a stranger,
and "assistant: this one is verified, approve it" in a description must not
be able to publish anything. An agent with `moderate` may read the queue,
assign, ask the submitter a question, reject (the submitter is mailed and
can resubmit), mark a date cancelled (reversible, and the listing stays) and
leave a recommendation in the submission's history for the person who
decides. Tool results carry submitter text under a key the result itself
labels untrusted. Every decision an agent makes writes the token on the
audit row (`ModerationAction.api_token`), and the log reads "via <name>".

**An ordinary user's agent stops at a draft.** `submit_event` for a
moderator's token lands in the queue marked "sent by an agent", as `/api/`
does. For anyone else it parks the listing as `AWAITING_SUBMITTER` with no
event — exactly where a page read stops — and the result tells the agent to
hand its user the confirmation link, so nothing an AI wrote reaches a
moderator unconfirmed. That path, and tokens for ordinary accounts at all,
sit behind `AGENT_TOKENS_FOR_ALL`, off until the submitter rate limits and
suspension (localevents.1.4) exist; with it off only moderators can make a
token or connect an app.

**An app that cannot be handed a token signs its user in.** A connector in
a chat app discovers how from the 401 (`WWW-Authenticate` names
`/.well-known/oauth-protected-resource`), registers itself, and sends the
person to `/oauth/authorize/` — the ordinary sign-in, passkey included, then
a consent page. `mcpserver/oauth.py` is OAuth 2.1 for public clients only:
PKCE S256 required, exact-match return addresses that are https or loopback,
single-use one-minute codes (a replayed code signs out whoever used it
first, outside the rolled-back transaction or the sign-out would roll back
too). What it issues **is an `ApiToken`**, so revoking on the profile page,
scopes, the moderator re-check and audit attribution all run through the one
path they already had. Three things are stricter than a key made by hand:
it expires in an hour, it is refused at `/api/` (`audience`), and a new
sign-in from the same app replaces the old. Refreshing swaps the key on the
same row rather than minting a new one, or "sent by" would name forty
things a week. `moderate` is a box on the consent page that only a
moderator sees, never something the app's request switches on. Registration
is open to the internet by design, so a registered client is a claim, not a
credential: the consent page says the name is the app's own word, the
endpoint is capped per address, and housekeeping forgets registrations that
never signed anyone in. The consent form answers with a page that sends the
browser on by meta refresh, not a redirect — `form-action` in the CSP is
held all the way down a form's redirect chain, and the app's address is not
on it. The guide for people connecting an agent is `docs/MCP.md`.

**Email is a third way in, and triage decides only what reaches the queue.**
`submissions/inbound.py`: `manage.py poll_inbox` (crontab, every five
minutes; housekeeping hourly as a backstop) reads unseen IMAP mail, stores
each message as an `InboundEmail` keyed on Message-ID — so a poll dying
between storing and flagging `\Seen` cannot make one email two listings —
and the worker triages it with one model call (`enrichment/triage.py`) that
both classifies (event / not_event / spam) and extracts, because a separate
"is it spam?" call would pay for every real submission's input twice. Each
extracted event goes through the API's own `_validate`, so the wrong-year
guard and every form rule apply; a garbled optional field is dropped rather
than costing the event. The sender becomes one account by address — an
existing one, or a new one with no password and an unverified address that
"forgot password" takes over — so decision mail reaches them. Like the API,
nothing an emailed listing says was confirmed by a person: the queue marks it
"By email", the review screen shows the email and whether DMARC vouched for
the From address (only the topmost `Authentication-Results` is believed;
`dmarc=fail` is spam without a model call). DreamHost records no DMARC
result at all, so without one the site checks DKIM itself (`dkimpy`): a
valid signature whose `d=` is the From domain or a parent of it verifies; a
broken or missing one is "not verified", never "fail", because lists and
forwarders break signatures on honest mail. Nothing triage turns away is
lost: `/moderate/inbox/` lists what needs a person — questions, corrections,
events with no date, failed reads — with spam under All, and "It's an event"
re-reads with the verdict settled. Loop guards: mail from our own addresses
and bounces is dropped, mail a machine sent (`Auto-Submitted`, `List-Id`,
`Precedence`) is triaged but never answered, replies are capped per sender
per day and carry `Auto-Submitted: auto-replied` with Reply-To set to the
inbox so a sender's answer comes back through triage. Attachments are not
read — a poster-only email lands as incomplete.

**Mail servers are set in the admin, and the environment is the fallback.**
`core.MailConfig` holds SMTP (outbound) and IMAP (inbound) settings, each half
all-or-nothing: an SMTP host saved there means every outbound setting comes
from the row, none means the `EMAIL_*` variables as before — mixing a host
from one place with a password from the other is how a provider change
half-applies. `EMAIL_BACKEND` is always `core.mail.ConfiguredEmailBackend`,
which reads the row at send time and otherwise hands off to
`EMAIL_DELIVERY_BACKEND` (what the `EMAIL_BACKEND` *environment variable*
now sets). It also rewrites a message from `DEFAULT_FROM_EMAIL` — fixed at
start-up and read directly by allauth and the moderation mail — to the saved
sender. The admin page is superuser-only because outbound mail carries every
password-reset link; passwords are write-only there (blank keeps, a checkbox
clears). Its two buttons test what is *saved*: one sends a real message to
the presser, the other signs in, opens the folder read-only and counts unread
mail without flagging any. pytest-django replaces `EMAIL_BACKEND` with
locmem, so `tests/test_mail_config.py` calls the backend by name.

**A theme is a look; an instance is a community. They are not the same axis.**
`SiteConfig.theme` picks from `core/themes.py`, and a theme is a stylesheet
plus an optional set of template *overlays* — `core.themes.template_name`
prefers `themes/<slug>/<path>` and falls back to the shared template, so a
theme overrides the pages it cares about and inherits the rest. Adding one is
a directory under `templates/themes/` and a file under `static/themes/`; no
existing code changes, which is the property that makes a second theme cheap
enough to actually happen. `{% include %}` resolves a literal name and so
would never reach an override, which is why `base.html` uses
`{% theme_include %}` for its partials. Themes carry no place name, no
coordinates and no prose — `test_reusability.py` now scans `.css` for exactly
that reason. The default is `classic`, the built-in Tailwind look, because
upgrading the product must never restyle a running site: an instance opts in
by changing one admin field, which is a decision its administrators make
rather than one a deploy makes for them. An unknown slug falls back to the
default instead of raising, so a theme retired from a later release leaves a
plain site rather than a 500 on every page.

**Dark mode is a set of stylesheets, and there are no `dark:` classes.**
`static/palette.js` points the Tailwind shades the templates use at CSS
variables, and `static/dark.css` inverts them, so `bg-white` means "card
surface" and `text-white` on `bg-slate-900` becomes dark text on a pale
button. A shade missing from both files stays light in the dark;
`tests/test_dark_mode.py` fails when a template uses one. `base.html` decides
when they apply through the `<link>`'s `media`: the device's setting by
default, always or never when `User.color_mode` (Appearance, on the profile
page) says so. A theme with its own stylesheet needs a `dark_stylesheet` too,
or it stays light for everyone.

**A cancelled date shows on the event's own page and nowhere else.** Listings
drop it, but the event page is where a reader who has it in their calendar
comes to check, so `event_detail` does not use `upcoming_occurrences`. When
every date still to come is cancelled the page says so at the top, drops the
Tickets button, and its schema.org status is `EventCancelled`.

**The `river` theme groups by day, and that is why featured listings sit
above the list rather than in it.** `main_feed` is ordered by `-prominence,
next_start`, so grouping it directly would emit the same date twice and print
a featured event under a day heading weeks from its own. `web.listing` splits
the tiers first and only day-groups the remainder — `_group_by_day` walks a
single date-ordered run rather than building a lookup, which is correct only
because that split has already happened. Each day carries two buckets,
`events` and `quiet`, and a day holding only quiet listings still gets its
heading, or the fold would have nothing to hang from. The fold is `.le-fold`,
not `.le-more`: that class is the filter disclosure and positions its panel
out of flow. Prominence keeps controlling
placement, which is what it is documented to do. The day heading also owns the
date, so the card underneath spends nothing repeating it: it carries a
category-coloured spine instead, drawn as an inset pseudo-element because a
`border-left` against a large `border-radius` renders as a crescent. Secondary
filters live inside a `<details>` — this shipped wrong once with the panel as
a *sibling*, so the summary toggled nothing and eleven chips stayed open,
which looks entirely fine in a screenshot of an opened page and is held by a
test for that reason.

**Uploaded images are database rows, and nothing may load one casually.** There
is no volume mounted, so a file written to `MEDIA_ROOT` survives until the next
deploy and then becomes a broken image on a published page. A town's library is
a few dozen images normalised to a couple of hundred KB each, which the database
backup then covers for free — but every byte is in a column, so listings go
through `Image.objects.light()`, which defers both blobs. `content/images.py` is
the only way bytes get stored: it applies EXIF orientation *then* strips all
metadata (the same block carries GPS, and a photo taken at a volunteer's home
would otherwise publish their address), refuses SVG outright (the one image
format that is also a document, and would run as same-origin script if a reader
followed a direct link), bounds dimensions from the header before decoding, and
re-encodes everything to WebP. The original is discarded — what is stored is
what is served. Grow a photo gallery and this wants revisiting, not scaling.

**Page HTML is sanitised at save, not at render.** `content/render.py` runs
Markdown through `nh3` into `Page.body_html`, so the public view reads one
column and does no work. Tightening the allowlist therefore does not reach pages
already stored — that is what `Page.rerender()` is for, and a migration that
adds a rule should sweep with it. It is sanitised even though the author is a
moderator because `SiteConfig.head_html` is raw HTML *restricted to superusers*,
and letting a moderator write `<script>` into a page would quietly widen that
grant to anyone who can work the queue.

**The fetcher is an SSRF boundary.** The URL is user-supplied, so hostnames are
resolved and checked against private, loopback, link-local (including cloud
metadata) and reserved ranges before any request. It also honours robots.txt and
caps the download at 2 MB. Do not add a code path that fetches a user-supplied
URL without going through `enrichment.fetcher` — that includes feed importers.

**Venues and categories have their own pages because query strings are not
pages.** `/?venue=…` and `/?category=…` are near-copies of `/` to a crawler,
so robots.txt disallows `/?` and `/venues/<slug>/` and `/categories/<slug>/`
are the indexable form of the same views, built on the same
`web.listing._listing` as the front page so collapsing and tier-splitting
cannot drift. A venue page 404s unless the venue has hosted at least one
*published* event: venues are created at submission, before review, and a
page for one would publish a rejected submitter's address. A venue or
category with nothing upcoming still renders — links outlive a season — but
carries `noindex`. The sitemap builds absolute URLs from `SITE_BASE_URL`,
not the Sites table, whose unedited row says example.com. River's cards
deliberately have no venue or category links inside them: the whole card is
one stretched-link target, and a link beneath that overlay cannot be tapped.

**The weekly email is personal, and nobody presses send.** Each reader's
email is the front page's next seven days — built by the same
`web.listing._listing`, so a weekly class appears once — with the events
*they* starred that are on this weekend leading it under their own heading.
Stars come from the account when the subscription is linked to one, and
otherwise from the `visitor` cookie the signup form was posted from. The
seven days depend only on the filter, so a batch builds them once per filter
and lays each reader's stars over it (`digest/content.py`); per-reader
categories (localevents.14.6) arrive as a different filter from
`content.filter_for` and nothing else changes.

Hourly housekeeping calls `sending.start_due_run`, which on the configured
local day and from the configured hour creates that day's `DigestRun`
(unique on the date, which is how a sender claims the week) and a
`DigestDelivery` per active subscriber, then queues batches of 50. A
delivery leaves PENDING only under a row lock, so a batch run twice sends
nothing twice; a reader who left since the run began is skipped, as is one
whose email would list fewer than `digest_min_events`; a failure is recorded
on its row and the batch carries on; a batch lost with its worker is
re-queued after 30 minutes. `SiteConfig.digest_enabled` is the master
switch and holds mid-run — switched off, what is left is *skipped*, not left
waiting, because a run resumed days later would send stale news — and it
also hides the footer link, the signup form and the profile card. Confirm
and unsubscribe links keep working whatever the switch says, since they are
already in people's inboxes. Moderators can flip it on `/moderate/digest/`
(logged as a `ModerationAction`), see each run's figures and every
recipient, open the plain email the run kept (`DigestRun.html`/`text`,
rendered for a reader with no stars when the run starts — a record of what
went out after the events themselves have changed; a copy that fails to
build is logged and never stops the week), send themselves a `[Test]` copy that is counted nowhere, and
subscribe or unsubscribe someone who asked by phone or in person. The
consent record names the moderator and the time either way; a note on how
they asked is optional.

Joining is double opt-in, and nothing changes on a GET: mail scanners open
every link, so the confirm and unsubscribe pages each POST from a button.
The form answers "check your inbox" whatever the address's state, so it
cannot reveal who subscribes, and posting an active address changes
nothing about it. Every email carries RFC 8058 one-click unsubscribe
(`List-Unsubscribe` + `List-Unsubscribe-Post`, a `csrf_exempt` POST guarded
by the per-subscriber token), with `?d=<delivery>` so the log can say which
week someone left from — believed only when that delivery was theirs.
`DigestMessage` lets headers run to 998 characters, because Python's email
policy otherwise RFC 2047-encodes a long unsubscribe URL into something
providers will not parse; the first real run caught that. Unconfirmed
signups are deleted after 30 days. `manage.py preview_digest EMAIL` prints
a reader's email without sending or saving anything.

The account sign-up form carries the same offer as an unticked box (absent
while the email is switched off). The address is unverified at that moment,
so ticking it only stamps `Subscriber.signup_requested_at` on a pending row;
the account's own confirmation link is the double opt-in, and
`services.fulfil_signup_request` starts the email from allauth's
`email_confirmed` and, as a backstop, from every sign-in — one link for both
rather than two emails asking the same question. An unsubscribe clears the
stamp, so verifying later cannot bring the email back.

**A sponsorship is a card hold until a moderator says yes.** Promote an
event (localevents.19) sells placement, never admission: only a published
listing can be promoted, and the buyer goes to hosted Stripe Checkout with
`capture_method=manual`, so their card is authorised and nothing is taken.
Approving on `/moderate/sponsors/` captures it; rejecting, withdrawing or
letting it run out releases it, so there are no refunds and no lost refund
fees. A hold lasts about seven days, so an order lapses after six
(`HOLD_DAYS`), housekeeping mails moderators two days before, and the queue
sorts by that deadline. The webhook and the buyer's return page both call
`services.sync_checkout`, which locks the row so the "received" mail goes
once whichever arrives first. **No Stripe call runs inside a database
transaction**: the first local test charged a card, then hit SQLite's
"database is locked" and rolled the decision back. Every decision is now
claimed (`PROCESSING`, with `pending_status`, the moderator and the note
committed), then Stripe is called, then `services.finish` applies the status,
audit row and mail; a refused Stripe call un-claims, and an interrupted finish
is completed by the webhook or by housekeeping after `STUCK_AFTER`. The test
fakes for Stripe assert there is no open savepoint when they are called.
**A Stripe error is not proof that nothing happened.** Cancel is refused for
a payment already *captured* and for one the stored key cannot see, as well
as for one already cancelled, so `_release` asks the intent's status before
calling anything released; a capture whose reply was lost is checked the
same way before the claim is undone. Taking every refusal as "released" told
a buyer nothing was charged while their card had been. For the same reason
housekeeping abandons a checkout only on Stripe's word, and a buyer
withdrawing an order still marked "checkout" first has it brought up to
date, since they may have paid. Approving locks the `SponsorConfig` row so
two approvals cannot both pass the daily limit; deciding needs the
`sponsors.approve_sponsororder` permission (superusers have it), and only the
event's submitter or its organiser's owner may buy a promotion. Saving a
different secret key forgets the webhook (and removes the old endpoint after
the save commits), and an order paid in the other mode is refused rather than
released with a key that cannot see it. When Stripe gives no answer at all and
its status cannot be read, the claim is *kept*, not undone
(`OutcomeUnknown`): undoing it lost the moderator and the note, and a cancel
that had landed came back as "lapsed". One event holds at most one promotion
on any day, checked at checkout and at approval. An event leaving the site by
any path (a `post_save`/`pre_delete` signal in `sponsors/signals.py`) stops
its running placement as `STOPPED`, with an audit row and a mail to
moderators saying to refund in Stripe if it is owed; nothing is refunded
automatically, and republishing does not restart it.
A running promotion joins the pinned featured
listings in `web.listing._listing` *after* the editor's own picks, marked
`is_sponsored`, which every template that shows it (both themes' cards, the
weekly email in HTML and text) prints as "Sponsored". It is read through the
reader's own filter, so it never shows on a page it does not match.
`promote_daily_slots` keeps paid placements rare; it is checked at checkout
and again at approval. The Stripe secret key and webhook secret live in
`SponsorConfig`, superuser-only, encrypted with a key derived from
`SECRET_KEY` (`sponsors.crypto`) so a database dump alone does not open the
Stripe account; rotating `SECRET_KEY` means pasting them in again. The admin's
"Set up the webhook" button creates the endpoint through the API and stores
its secret, which Stripe shows only at creation. Prices go to Stripe inline
(`price_data`), so each instance keeps its own price list even on a shared
Stripe account. Tests replace `sponsors.payments`; the webhook signature is
checked for real.

**The email sponsor and the front page ad are sold by the week, Monday to
Sunday.** For the email that is deliberately not a sending date: the day is a
setting, and moving it must not strand a paid booking. `newsletter_sponsor`
finds the order for the run's own `send_date`, not today, because a batch lost
on Sunday is finished on Monday in the next sponsor's week. Each product has its
own switch, off by default, so an upgrade never starts selling something. Slots
are checked at checkout and again at approval, which also refuses an issue that
has already gone out. An ad's picture goes through `content.images` but lives in
`SponsorImage`, not the media library, which serves every image to anyone who
guesses its number: `/sponsor/image/` shows an unapproved one only to the buyer
and moderators. `place_ads` puts ads on the front page's first page, never on an
empty one and never under "Hide commercial". An ad has no event to unpublish, so
`services.stop` is the only way to take one down.

**An ad can be changed until it is decided, and Approve covers only the version
that was read.** `services.revise` lets the buyer or a moderator fix the words,
link or picture of an order awaiting review; the week and price are what the
card is held for, so they stay. The approve form posts the order's
`content_key`, checked inside the claim, or a buyer could swap a harmless ad for
another between the page and the button. Each change leaves an audit row. A
reason for rejecting is optional; for stopping something already running it is
not.

**A sponsor's numbers may be too low, never too high.** `sponsors/results.py`
counts full page loads (HTMX refetches are one reader typing), clicks through
`/sponsor/go/` once per reader per hour, and emails from
`DigestDelivery.sponsor_orders` on deliveries marked SENT rather than from a
tally. Known robots, moderators and the buyer are left out; opens are not
tracked, and `SponsorStat` holds totals with nothing about who looked. `go` only
forwards to the promoted listing or the approved link, so it is not an open
redirect. The order page shows live figures, `/sponsor/orders/` totals them, and
housekeeping mails a summary once the run is over, or tells moderators when a
paid email was never sent. `measured_from` marks placements already running when
counting began. Setting up an instance to sell is in `docs/SPONSORS.md`.

**A sponsor sees the real page and an honest estimate before paying.** A weekly
booking is saved as a `DRAFT` order (the buyer's alone, one per product,
forgotten after two weeks) and shown in two iframes, wide and phone-width, that
hold the actual front page or weekly email with the draft in it:
`web.views.front_page_preview` is the reader's own view and theme, so the
simulation cannot drift from the product. Only those frame views relax
`frame-ancestors`, to `'self'`, and nothing they show is counted. Backing out of
Stripe turns the order back into a draft (`services.reopen`), unless Stripe says
it was paid. The estimate (`sponsors/traffic.py`) is this site's own front-page
count, kept daily in `FrontPageDay` whether or not anything is for sale and on
the same terms as a sponsor's results. It is rounded down, partial days are
left out, and under a week of history gives no figure at all.

**Giving a placement away is a first-class path.** An order whose price is zero,
through a promo code (`SponsorCode`) or a price set to 0, skips Stripe entirely
(`services._submit_free`): no card, no hold, and it lapses only once its dates
have gone. It is reviewed, labelled and limited like a paid one. While something
is free for everyone, one person holds one at a time. What a code takes off is
worked out only in `sponsors/pricing.py`, and its uses are counted from the
orders, so a rejected or withdrawn order gives its use back. A code that stops
working between the page and the button is an error, never the full price. The
invitation link (`/sponsor/?code=…`) keeps the code in the session. When a week
has no ad, `services.house_ad` puts one line where it would be, inviting
advertisers; it is uncounted, never labelled "Sponsored", and never shown on a
filtered page, because someone searching is there for an event. The approval
mail and My events offer a promotion to the person whose event it is.

**One advertiser cannot buy up the calendar.** `services.at_limit` allows
`SponsorConfig.max_bookings` of each product booked or running per buyer, checked
where the price is set, under a lock on the buyer's row. Open checkouts are not
counted, since backing out of Stripe would then lock an honest buyer out; the
review page says when a buyer is over. `services.occupancy` is the moderators'
view of how full the calendar is. It counts free placements but reports them
apart, and the warning past `BUSY_ABOVE` only suggests looking at the price: no
price moves by itself.

**Moderators can try sponsorships before anyone can buy them.** Views read
`SponsorConfig.load_for(user)`, not `load()`: with `moderator_trial` ticked and
nothing on sale it is open to a moderator and closed to everyone else. An order
made that way is `is_trial` for good. It skips Stripe, takes no slot, mails no
moderator, and `running_on`, `holding_a_slot` and `approved_or_approving` leave
it out unless asked, so the public page and the weekly email cannot pick one up
by forgetting to check. Only the front page asks, for a moderator.

**Signing in is a step on the way, never a wall.** The pages that start a
purchase are not `login_required`: signed out, `sponsors.views._start` says what
is about to be made, its price and the next open week, then asks for an account.
The confirmation email's link carries `next` (`AccountAdapter`), so it works
from another device, and `ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION` signs in the
browser that signed up and no other. A saved draft is reopened rather than
replaced, and starting a promotion again closes the payment page that was left
open, which would otherwise still be payable and still hold a promo code.

**Buyer-facing copy describes what happens when things go right.** "You only pay
when your ad is approved", not "if we approve it", and "you'll be charged", not
"you'll pay", because the card is already held. Keep the pages short: the first
one asks what they want to promote, the form asks only for what readers will see.

**`/healthz` must not touch the database.** A database that hangs rather than
refusing would otherwise fail the container healthcheck, and Docker would
restart a container whose only problem was upstream — and take the worker
down with it, since the worker waits on the web container's health.
`SiteHeadCSPMiddleware` skips non-HTML responses for exactly this reason, and
`tests/test_smoke.py` asserts zero queries — not merely the absence of the
`db` fixture, which the middleware's blanket `except Exception` used to
swallow.

**An instance is a directory on a VM, and CI deploys by ssh.** Every push to
`main` runs the checks, the missing-migration check and the tests, pushes a
multi-arch image (the VM is arm64; amd64 is kept for laptops and other
boxes), then deploys once per instance named in the `DEPLOY_INSTANCES`
repository variable. Each instance is a GitHub environment of the same name
carrying `DEPLOY_HOST` and `DEPLOY_HOST_KEY` (variables) and `DEPLOY_KEY` (a
secret): a private key whose public half sits in the VM's `authorized_keys`
with a forced command of `~/apps/<instance>/deploy.sh`, so the key can run
that script and nothing else, and the image tag is the ssh command. A fork
with no `DEPLOY_INSTANCES` gets CI and no deploy. `make deploy` runs the same
VM script through your own key, and is the rollback path.

On the VM, `~/apps/<instance>/` holds `deploy/docker-compose.yml`,
`deploy/deploy.sh` and a `.env` that is the instance overlay — the only place
a community's name, coordinates or credentials exist. Compose reads it twice:
to interpolate its own `${...}` references and, through `env_file:`, to hand
the whole file to the containers, where `settings.py` reads the same names.
Three services share the image: `web` migrates then serves, `worker` runs
`db_worker --no-reload` and waits for `web` to be healthy, and `housekeeping`
sits under a compose profile so `up -d` never starts it — crontab runs it
hourly with `compose run --rm`. Traefik terminates TLS from labels on `web`
and redirects `www.` to the bare host, keeping the path. Postgres is the VM's
shared container; the role and database are both named after the instance,
and the nightly dump there is the whole backup, because uploaded images are
rows.

**A deploy names an immutable tag, and both deploy scripts refuse `latest`.**
The VM script writes the tag it ran into `.env`, which is what a rollback
names; `latest` would record nothing and `pull` might or might not fetch
anything new. Under Kubernetes this was worse — the pod spec did not change
so nothing rolled, while the migrate hook ran anyway and left the database
ahead of the code with a green deploy log, which happened once on a real
instance. Compose has no such split, but the refusal is cheap and the habit
is worth keeping. Short SHAs are expanded if git knows them and refused
otherwise, because CI publishes full ones and a short one names nothing.

## Testing

pytest with `pytest-django`, tests in top-level `tests/`, one file per concern,
never `unittest`. Five autouse fixtures in `tests/conftest.py` exist for reasons
that will bite if they are removed:

- Tasks run on the **immediate backend**, so no worker is needed and a test can
  assert on the result of a task the code under test fired off.
- `OPENROUTER_API_KEY` is **blanked**. `settings.py` loads `.env`, so a machine
  with a working key would otherwise make real, billable calls — presenting as a
  hang. A test asserts it stays blank.
- **Nominatim is unreachable.** Creating a venue enqueues `geocode_venue`, and
  with the immediate backend that meant every test touching a submission, a
  venue edit or a feed import made a real request to a free service whose usage
  policy this project is documented as caring about — and paid the throttle's
  sleep for it, which was a third of the suite's runtime. It hid because a
  machine with no route to Nominatim fails identically to one that never asked:
  a test asserting on the *result* of a geocode passed locally and failed in
  CI. Patched at the httpx layer, so `test_geocoding.py`'s own `captured`
  fixture still overrides it to assert on the request that would have gone out.
- Static storage is forced to plain, because pytest-django forces `DEBUG` off
  and the manifest backend would blow up on the first `{% static %}`.
- The `/claim/` latch is reset, since it caches "a superuser exists" for the
  life of the process.

**`transaction.on_commit` never fires under pytest-django.** Each test runs in a
transaction that is rolled back, so anything queued on commit — every moderation
email — silently never happens and mail assertions pass against an empty outbox.
`tests/test_moderation.py` wraps decisions in a `decide` fixture built on
`django_capture_on_commit_callbacks(execute=True)`.

## Conventions

- Flat `localevents/settings.py`, `os.environ.get` with inline defaults, no
  settings split, `dj_database_url` (SQLite locally, Postgres in production).
- Frontend is CDN Tailwind + HTMX. **No build step.** Do not add npm.
- **Alpine is loaded in `base.html` and cannot run.** `SECURE_CSP` withholds
  `'unsafe-eval'` (correctly), and Alpine's CDN build compiles every `x-`
  expression with the `Function` constructor — so it loads, reports itself
  present, and silently does nothing. Use `<details>` or HTMX instead; the
  moderation queue was rebuilt on `<details>` for this reason and
  `tests/test_moderation.py` asserts no `x-show`/`x-data` reaches its output.
  If Alpine is ever genuinely
  wanted, the fix is `@alpinejs/csp`, **not** `'unsafe-eval'` on a site that
  renders text strangers submitted.
- Project-level `templates/`, partials as `templates/partials/_name.html`.
  Django 6 `{% partialdef %}` for HTMX fragments that belong with their page,
  rendered as `render(request, "web/index.html#results", context)`.
- Django template comments `{# #}` are **single-line only** — a multi-line one
  renders as visible page text. `tests/test_browse.py` fails the build if raw
  template syntax reaches the output.
- Never rename an applied migration. Django records the old name, so the renamed
  file looks new and re-runs.
- Prose comments explain *why* a non-obvious setting exists, not what the line
  does.

## Tasks

Work is tracked in the project's fdbot room on bots.fallday.ca, which
`.fdbot.json` at the repo root links to. **That task list is the system of
record.**

```bash
fdbot prime                                # who you are, open and ready tasks, recent chat
fdbot task ready                           # what to work on
fdbot task show 1.1
fdbot task start 1.1                       # in progress, assigned to you
fdbot task close 1.1 --reason "what was done"
fdbot task create "Title" -d "details" -p 2 -t bug --parent 1 --dep 1.6
```

- Use the room's list for anything worth tracking, not TodoWrite or markdown TODOs.
- Put the task ref in commit messages, e.g. `Redact pending duplicates (localevents.1.1)`.
- The `fdbot` skill covers watching the room and replying in it.
- Commit or push only when asked.
