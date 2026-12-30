# Selling sponsorships

How to switch paid sponsorships on for an instance. Everything here is done in
the browser: no environment variable, no deploy. The reasoning behind the
design is in `CLAUDE.md`.

## What can be sold

| Product | What it is | Limit |
|---|---|---|
| Promote an event | A published listing moved to the top of the listings and into the weekly email's featured section | promotions per day |
| Weekly email sponsor | A headline, a sentence or two and a link near the top of one week's email | one per issue |
| Front page ad | A picture, a headline and a link among the front page's listings, Monday to Sunday | ads per week |

All three are marked "Sponsored", and a moderator approves every one. The card
is only *held* at checkout. Approving charges it; rejecting releases it. A
reason for rejecting is optional.

## Setting up Stripe

You need to be a superuser on the site, and the site must be reachable from
the internet at `SITE_BASE_URL` for Stripe's notifications to arrive.

1. **Make a Stripe account**, or use one you have. Two sites can share an
   account: prices live on each site, not in Stripe.
2. **Keep payment methods to cards.** In Stripe, Settings → Payment methods.
   The review period depends on a card hold, which lasts about a week; other
   methods hold money differently or not at all.
3. **Start in test mode.** Copy the secret key (`sk_test_…`) from Developers →
   API keys. The publishable key isn't needed.
4. In this site's admin, open **Sponsorship settings**, paste the key and
   **save**. Then press **Test the Stripe key**, which names the account.
5. Press **Set up the webhook**. This creates the endpoint in Stripe and stores
   its signing secret. Nothing is on sale until this is done.
6. Set the currency and prices. Tick **sponsorships on sale**, then the weekly
   email spot and front page ads if you want them; each is off until ticked. The
   email spot also needs the weekly email itself switched on.

### Sales tax

Leave **charge sales tax with Stripe Tax** off until Stripe Tax is set up with
your registrations in the Stripe dashboard, or checkout fails. Whether you have
to charge tax is a question for your accountant.

### Let moderators try it first

Tick **let moderators try it first** and leave **sponsorships on sale** off.
Moderators then see "Advertise" and can book, approve and reject everything as
it will work for advertisers. No card is asked for, any moderator may decide,
and what is approved shows on the front page to moderators only, marked as such.
It is never in the weekly email. Trials take no space on the calendar, so there
is nothing to clear away before you open. The payment page is the one part this
skips; test mode, below, covers it.

### Try it before going live

With the test key in place, buy something with card `4242 4242 4242 4242`, any
future expiry and any CVC. Then check:

- the order page says the card is authorised but not charged, and moderators
  got mail;
- approving it on **Moderate → Sponsors** shows the payment as succeeded in
  Stripe's test dashboard, and the buyer got mail;
- a second order, rejected, shows as canceled in Stripe.

### Going live

Decide every test order first: a live key can't see them. Then paste the live
key (`sk_live_…`), save, and press **Set up the webhook** again. Saving a
different key forgets the old webhook on purpose, so nothing is on sale in
between.

A restricted key (`rk_…`) works too. It needs write access to Checkout
Sessions, PaymentIntents and Webhook Endpoints. Add read access to Accounts
(`connected_account_read`) for the **Test the Stripe key** button.

The key is stored encrypted with a key derived from `SECRET_KEY`. If
`SECRET_KEY` changes, paste the Stripe key again and set up the webhook again.

## Giving ads away

Stripe has to be set up before anything is on sale, but a free order never uses
it: no card is asked for, and it goes straight to the review queue.

- **Free for everyone:** set a price to 0 in Sponsorship settings. Each person
  can have one of each at a time.
- **Promo codes:** in the admin, **Promo codes → Add**. Saving gives you a link
  to send, with the code already in it. 100% off is free. *Uses in all* and *uses
  per person* cover the usual cases:

| For | Uses in all | Uses per person |
|---|---|---|
| One shop's free week | 1 | 1 |
| Starter credits: three free ads for one person | 3 | 3 |
| A giveaway for the first 20 people | 20 | 1 |

A request that is turned down or withdrawn gives its use back.
The limit of two booked at once applies to free ones too, so a third credit can
be used once one of the first two has run.

A week with no ad booked shows one line, "Your business here", among the
listings, and an email with no sponsor has a similar line at its foot. Untick
**invite advertisers into empty spots** to turn both off.

## Raising the price

An advertiser can have two of each kind booked or running at once (*bookings per
advertiser* in Sponsorship settings), and can book again when one finishes.
**Moderate → Sponsors** shows every moderator how much of the booking calendar
is taken, and says so when it passes half. A new price applies to new bookings;
anything already sent in keeps the price it was booked at, so the length of the
calendar (*weeks on the booking calendar*) is how long an old price can last.

## Who decides

An ad or email message can be changed until it is decided, by its buyer or by
any moderator, without touching the payment. If it changes while you have it
open, Approve asks you to look again.

Every moderator sees the queue. Approving and rejecting move money, so they
need the permission *Can approve and charge, or reject, sponsorships*.
Superusers have it; grant it to others in the admin.

Decide within six days. Moderators are mailed when an order arrives and again
two days before its hold runs out. After that it lapses and nothing is charged.

Any moderator can **stop** a running placement from its page, with a reason that
is mailed to the buyer. Stopping doesn't refund.

## Refunds

Made in the Stripe dashboard, never by the site. A full refund marks the order
refunded and ends the placement; a partial one changes nothing here. Two mails
ask you to think about one: a promoted event was taken off the site, or an email
sponsor's week passed with no email sent.

## The terms

Buyers tick a box agreeing to the terms at `/sponsor/terms/`. The built-in text
describes how the software behaves and makes modest promises about refunds.
**Read it before selling anything: it is a starting point, not legal advice.**
To use your own, write a page under **Moderate → Pages**, publish it, and choose
it as the *sponsor terms page* in Sponsorship settings.

## What sponsors see before they pay

They fill in one form (a headline, a sentence or two, a link, and for an ad a
picture, with the next free week already chosen), then see today's real front page or weekly email with theirs in it, at
computer and phone width. They can change anything and look again. Promoting an
event needs only a start date, and shows the same simulation.

Beside it is an estimate from your own traffic: front page visits averaged over
up to 28 days, and how many readers the last weekly email went to. Both are
rounded down. The sponsor page shows them too, so **your weekly visits and
subscriber numbers become public** once sponsorships are on sale. Counting starts
when this version is deployed, and front page estimates appear after about eight
days; until then the page says there isn't enough history.

## What sponsors see once it runs

**Your sponsorships** (`/sponsor/orders/`, linked from My events) totals
everything a buyer has run. Each order's page has its own figures, day by day,
live from the first day. When a run ends the buyer is mailed a summary, after
9 a.m. local time.

- **Times shown**: full page loads with the placement on them.
- **Emails sent**: weekly emails that went out carrying it. Opens are not
  tracked.
- **Clicks**: once per reader per hour, on the site and from the email.
- **Starred it**: for a promoted event, readers who starred it during the run.

Known robots, link previews, moderators and the buyer are left out. A link
scanner that gives a browser's name can still add a click. Only totals are
stored, never who the reader was.
