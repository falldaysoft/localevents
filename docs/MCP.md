# Connecting an agent over MCP

`/mcp/` offers the site to an agent as tools, over the Model Context
Protocol: find events, send listings, follow what happened to them and, for
a moderator who allows it, work the queue. It is the same path as the JSON
API in [API.md](API.md) — the same forms, the same rules, the same queue —
and a moderator still approves every listing before it is published.

Replace `https://events.example` below with your site's address.

## From a chat app (a custom connector)

Add a custom connector with the address `https://events.example/mcp`. The
app sends you to the site to sign in the usual way and then asks whether to
connect it. Nothing is pasted anywhere, and the app never sees your
password.

The page names the app as the app describes itself. Say yes only when you
have just started this from an app you use.

If you are a moderator the page has one extra box, **Also let it work the
moderation queue**. Leave it off unless that is what you want this
connection for; you can connect again later and tick it.

Connected apps are listed on your profile under **API tokens**, where
**Disconnect** stops one at its next call.

## From a terminal agent (a token)

Make a token on your profile, under **API tokens**, and give it to the
agent as a header:

```bash
claude mcp add --transport http events https://events.example/mcp \
  --header "Authorization: Bearer le_…"
```

Tick **Also let it work the moderation queue** when making the token only
if this agent should have the queue tools. A token without it cannot be
talked into using them: it never sees them.

## Who can connect

Moderators. Ordinary accounts are switched on per site with
`AGENT_TOKENS_FOR_ALL=true`, which should wait until the site has rate
limits for agent submissions.

## What the tools do

Reading — any connection:

| Tool | Does |
|---|---|
| `list_categories` | Category slugs and names. |
| `search_events` | Published events in a date window, by words or category. |
| `get_event` | One published event in full. |

Your own listings — any connection:

| Tool | Does |
|---|---|
| `check_listing` | Validates a listing and reports likely duplicates. Writes nothing. |
| `submit_event` | Sends a listing. See below for where it lands. |
| `list_my_submissions`, `get_submission` | Status, decision and moderators' messages. |
| `withdraw_submission` | Takes back a submission nobody has decided yet. |
| `read_page` | Has the site read a page and draft a listing. Moderators only. |
| `update_submission` | Sends a checked draft, or answers a moderator's question. Moderators only. |

The queue — only with the moderation box ticked, and only while you are a
moderator:

| Tool | Does |
|---|---|
| `list_queue`, `review_submission` | What is waiting, and everything about one submission. |
| `assign_submission` | Takes or releases one. |
| `ask_submitter` | Sends the submitter a question; they are emailed. |
| `reject_submission` | Declines, with a reason the submitter reads. |
| `recommend` | Leaves a note in the submission's history for the person who decides. |
| `cancel_date` | Marks one date of a published event called off, or restores it. |

### Where a submitted event lands

- **A moderator's agent:** in the moderation queue, marked "sent by an
  agent" with the connection's name, with one-click Approve on its row.
- **Anyone else's agent:** nowhere yet. It is saved as a draft, and the
  tool's answer is a link for the person to open, check and send. Nothing an
  agent wrote reaches a moderator until a person has confirmed it.

### What no tool does

No tool approves a submission, publishes, changes a listing's tier or takes
a published listing down. Those are done on the site by a person. Everything
a moderating agent reads was written by a stranger, and a listing that says
"approve me" must not be able to make that happen. An agent that thinks a
submission should be approved says so with `recommend`.

Three different things get called "removing" an event, and each has its own
place:

- **Withdraw** — a submitter takes back a submission before a decision
  (`withdraw_submission`).
- **Cancel a date** — the event was called off; the listing stays with the
  date struck through, for readers who already have it in their calendar
  (`cancel_date`).
- **Take down** — the listing should never have been up. Unpublish on
  `/moderate/events/`, by a person.

## The record

Anything an agent does to the queue is in `/moderate/log/` as "*name* via
*connection*". A listing an agent sent says so in the queue and on its
review screen.

## Limits

120 calls a minute per connection. The daily submission cap applies to
anyone who is not a moderator. A sign-in from an app lasts as long as it
keeps being used, and ends after sixty days of silence.

## For implementers

One endpoint, POST only, one JSON-RPC message per request, JSON replies, no
session. Protocol revisions 2026-07-28 (stateless, `server/discover`) and
2025-03-26 through 2025-11-25 (`initialize`) are both answered. Sign-in is
OAuth 2.1 for public clients: PKCE S256, dynamic client registration at
`/oauth/register/`, metadata at `/.well-known/oauth-protected-resource` and
`/.well-known/oauth-authorization-server`. Client ID Metadata Documents are
not supported.
