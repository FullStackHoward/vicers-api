# Applications API

Applying to Vice Gamers and Vice Creators from their websites. Mounted at
`api/applications/`. People sign in with Discord (OAuth2, `identify` scope only), apply,
then join the server and wait there for staff.

Questions, flag rules, switches, links and Discord ids are edited in Django admin under
**Community applications**. Everything starts switched off.

## Environment

Added to the API's server `.env`. Nothing here is read at import time. Admin will not
let anyone switch applications on until the first three are set.

| Variable | What it is |
|---|---|
| `APPLICATIONS_CLIENT_ID` | The sign-in application's id. Public. |
| `APPLICATIONS_CLIENT_SECRET` | Secret. Used only to exchange a sign-in code. |
| `APPLICATIONS_SIGNING_KEY` | Secret. Signs the token that names an applicant. Any long random text used nowhere else. |
| `APPLICATIONS_REDIRECT_URIS` | Optional. Comma-separated pages sign-in may return to. Defaults to `/apply/` on both sites, with and without `www`. |
| `DISCORD_BOT_TOKEN`, `VG_GUILD_ID`, `VC_GUILD_ID` | Already present. Look up whether someone is in each server and which roles they have. |

Each redirect also has to be listed under OAuth2 > Redirects for the application in the
Discord Developer Portal, exactly as written, trailing slash included.

## Endpoints

| Method | Path | What it does |
|---|---|---|
| GET | `<community>/form/` | Public. Whether applications are open, the client id, and the questions if open. |
| POST | `sign-in/` | `{code, redirect_uri}`. Returns `identity`, good for two hours, and the account. |
| GET | `<community>/status/` | Where this person stands. |
| POST | `<community>/apply/` | `{form_version, answers: {key: value}}`. Returns the same as `status/`. |
| POST | `<community>/withdraw/` | Closes the open application. Returns the same as `status/`. |

`<community>` is `vicegamers` or `vicecreators`. The last three need the identity in an
`X-Applicant-Identity` header.

Errors are `{"error": code, "detail": sentence}`. The sentence is written for the
applicant. A 401 means sign in again. `answers_need_fixing` adds `fields`, a message per
question key. `form_changed` means staff edited the questions meanwhile: load the form
again, keep what was typed, and send the new `form_version`. The page must include a hidden `leave_blank` field and send it as it is.

In a `status/` response:

- `accepted` is `here`, `elsewhere` (the other community) or null. Someone accepted in
  either does not apply.
- `in_server` is null when Discord could not say. Null is never a no.
- `discord_url` is only there for someone with an open application or already accepted.
  Nobody else is given it, so nobody skips the application.
- `reason` is the one the applicant may read. Flags and staff notes are never returned.

## Limits

30 sign-ins a minute per visitor, 30 requests a minute per person, and 5 applications a
day per person in each community. The per-minute counts are kept per server process. Request
bodies are capped at 256 KB.

When a Discord lookup fails, lookups pause for 10 seconds. Until then, anyone not looked up
in the last 15 seconds is unknown.
