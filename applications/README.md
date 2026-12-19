# Applications API

Applying to Vice Gamers and Vice Creators from their websites. Mounted at
`api/applications/`. People sign in with Discord (OAuth2, `identify` scope only), apply,
then join the server and wait there for staff.

Questions, flag rules, switches, links and Discord ids are edited in Django admin under
**Community applications**. Everything starts switched off.

## Environment

Added to the API's server `.env`. Nothing here is read at import time. Admin will not
let anyone switch applications on until the first four are set.

| Variable | What it is |
|---|---|
| `APPLICATIONS_CLIENT_ID` | The client id of the Discord application people sign in through. Public. |
| `APPLICATIONS_CLIENT_SECRET` | Secret. That application's OAuth2 client secret, not its bot token. Used only to exchange a sign-in code. |
| `APPLICATIONS_SIGNING_KEY` | Secret. Signs the token that names an applicant. Any long random text used nowhere else. |
| `APPLICATIONS_BOT_SECRET` | Secret. What Vice Verify Bot sends to prove itself. Any long random text used nowhere else, and the same in the bot's `.env`. |
| `APPLICATIONS_REDIRECT_URIS` | Optional. Comma-separated pages sign-in may return to. Defaults to `/apply/` on both sites, with and without `www`. |
| `TURNSTILE_SITE_KEY` | Optional. Public. Shows Cloudflare Turnstile, the bot check, on both application pages. |
| `TURNSTILE_SECRET_KEY` | Optional. Secret. Confirms each check with Cloudflare. The check is off until both are set. |
| `DISCORD_BOT_TOKEN`, `VG_GUILD_ID`, `VC_GUILD_ID` | Already present. Look up whether someone is in each server and which roles they have. |

Both Turnstile keys come from one widget in the Cloudflare dashboard, in Managed mode, with
the hostnames `vicegamers.com` and `vicecreators.com` (`www` is included). To switch the
check off, blank either key and restart.

Each redirect also has to be listed under OAuth2 > Redirects for the application in the
Discord Developer Portal, exactly as written, trailing slash included.

## Endpoints

| Method | Path | What it does |
|---|---|---|
| GET | `<community>/form/` | Public. Whether applications are open, the client id, the bot check's `turnstile_site_key` (blank when off), the `notice` staff wrote for the top of the page (blank for none, and sent even while closed), and the questions if open. |
| POST | `sign-in/` | `{code, redirect_uri}`. Returns `identity`, good for two hours, and the account. |
| GET | `<community>/status/` | Where this person stands. |
| POST | `<community>/apply/` | `{form_version, answers: {key: value}, turnstile_token?, first_touch?}`. Returns the same as `status/`. |
| POST | `<community>/answer/` | `{question: id, answer}`. Answers what staff asked. Returns the same as `status/`. |
| POST | `<community>/withdraw/` | Closes the open application. Returns the same as `status/`. |

`<community>` is `vicegamers` or `vicecreators`. The last four need the identity in an
`X-Applicant-Identity` header.

Errors are `{"error": code, "detail": sentence}`. The sentence is written for the
applicant. A 401 means sign in again. `answers_need_fixing` adds `fields`, a message per
question key. `form_changed` means staff edited the questions meanwhile: load the form
again, keep what was typed, and send the new `form_version`. While the bot
check is on, `apply/` needs its `turnstile_token`: `bot_check_failed` means it was missing,
used or too old, and `bot_check_unavailable` that Cloudflare could not be asked. A token
works once, so get a new one after any refusal. The page must include a hidden `leave_blank` field and send it as it is.

`first_touch` is `{source, medium, campaign, referrer}`, the labels js/first-touch.js kept
from someone's first visit to the site. Only staff see it, in admin. It is cleaned by
`first_touch.py`, and a bad one is dropped without refusing the application.

In a `status/` response:

- `accepted` is `here`, `elsewhere` (the other community) or null. Someone accepted in
  either does not apply.
- `in_server` is null when Discord could not say. Null is never a no.
- `discord_url` is only there for someone with an open application or already accepted.
  Nobody else is given it, so nobody skips the application.
- `reason` is the one the applicant may read. Flags and staff notes are never returned.
- While the status is `needs_info`, `question` is `{id, text, asked_at}` and `reason` repeats
  its text. Otherwise `question` is null. Send the `id` back with the answer. A 409
  `question_changed` means staff asked something else meanwhile: load the status again.

## For the bot

Under `bot/`, for Vice Verify Bot only, with `APPLICATIONS_BOT_SECRET` in an `X-Bot-Secret`
header. The other bots' shared secret does not work here. Channels, roles, hours and
switches are in the `applications` section of `/api/bot-config/?community=…`, which takes
the shared `BOT_API_SECRET` in the same header, not this one.

| Method | Path | What it does |
|---|---|---|
| GET | `bot/<community>/applications/` | Everything that may still need something done: open applications, and closed ones whose post is still up. |
| GET | `bot/people/?discord_id=…&discord_id=…` | Up to 100 people: whether each has an open application in either community, and when one last closed. |
| POST | `bot/applications/<id>/joined/` | They are in the server. |
| POST | `bot/applications/<id>/posted/` | `{thread_id, message_id, replaces?}`. The post is up. |
| POST | `bot/applications/<id>/post-removed/` | `{thread_id}`. The post is gone. |
| POST | `bot/applications/<id>/ask/` | `{request_id, asked_by, text}`. Staff need to know more. |
| POST | `bot/questions/<id>/relayed/` | The answer was passed on to staff. |
| POST | `bot/applications/<id>/decide/` | `{decision: approved or denied, decided_by, reason?, staff_note?, votes?: {yes, no}}`. Approving also closes their open application in the other community. |
| POST | `bot/applications/<id>/waive/` | `{decided_by?}`. Closes it because they got in another way. Name the staff member only if one did it by hand. |

Rules the bot has to keep:

- **`staff_only_flags` never go on the post.** Members can read it. One can appear after
  the post is up, when the other community denies the same person: send it to the staff log.
- **Only a 200 with `has_open_application: false` means someone has not applied.** A
  timeout, a 403 or any other answer means unknown, and nobody is removed on unknown.
- Repeat a write after a timeout, a 403, a 429 or a 5xx. A 200, 400, 404 or 409 is final:
  take it out of the queue, and tell staff about anything but a 200. One that is refused
  must not hold up the rest. `changed: false` means it was already done.
- Send writes about one person one at a time, in the order things happened. A later one
  that overtakes an earlier one leaves the wrong question or post on record.
- A 409 from `bot/applications/` includes the `application` as it stands. `relayed/`
  answers 409 `not_answered`, without one, if there is no answer yet.
- `text`, `reason` and `staff_note` stop at 1000 characters. Discord allows more in a
  form, so set the limit there.
- A decision a staff member makes once is recorded once. If someone else decided first,
  or the applicant withdrew, the answer is 409 `already_closed`: tell staff.
- `request_id` is the bot's own name for one staff question, such as the Discord
  interaction's id. The same one again is the same question.
- A question with `answered_at` and no `relayed_at` still has to be passed on.
- `post_should_go` means remove the post now: the decision is old enough, or the answers
  were erased. Report it with `post-removed/`.
- A second post has to name the first in `replaces`.
- The API does not know who is in the server or verified. Refusing to approve someone who
  left, or to deny someone already verified, is up to the bot. So is calling `waive/` for each
  open application of someone verified another way. `bot/people/` gives the ids.

## Limits

30 sign-ins a minute per visitor, 30 requests a minute per person, and 5 applications a
day per person in each community. The bot's endpoints have no rate limit. The per-minute counts are kept per server process. Request
bodies are capped at 256 KB.

When a Discord lookup fails, lookups pause for 10 seconds. Until then, anyone not looked up
in the last 15 seconds is unknown.
