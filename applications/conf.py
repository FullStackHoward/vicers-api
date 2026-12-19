"""
Every environment value the application pages need, in one place.

As in arcade/conf.py, nothing is read at import time. A missing value raises when
it is first needed, so checks, migrations and tests run without it.
"""

from decouple import Csv, config

from community.models import Community

# Where Discord may send a person back to after sign-in. Each one also has to be listed
# under OAuth2 > Redirects for the app in the Developer Portal, exactly as written.
DEFAULT_REDIRECT_URIS = (
    'https://vicegamers.com/apply/,https://www.vicegamers.com/apply/,'
    'https://vicecreators.com/apply/,https://www.vicecreators.com/apply/'
)

GUILD_ID_NAMES = {
    Community.VICE_GAMERS.value: 'VG_GUILD_ID',
    Community.VICE_CREATORS.value: 'VC_GUILD_ID',
}

SIGN_IN_NAMES = ('APPLICATIONS_CLIENT_ID', 'APPLICATIONS_CLIENT_SECRET', 'APPLICATIONS_SIGNING_KEY')


def _optional(name):
    return str(config(name, default='')).strip()


def _required(name):
    value = _optional(name)
    if not value:
        raise RuntimeError(f'{name} is missing or empty in the API environment. See applications/README.md.')
    return value


def sign_in_ready():
    return all(_optional(name) for name in SIGN_IN_NAMES)


def public_client_id():
    """For the public form endpoint, which must not fail over a missing value."""
    return _optional('APPLICATIONS_CLIENT_ID')


def client_id():
    return _required('APPLICATIONS_CLIENT_ID')


def client_secret():
    return _required('APPLICATIONS_CLIENT_SECRET')


def signing_key():
    return _required('APPLICATIONS_SIGNING_KEY')


def bot_token():
    """The bot that already reads both servers' events. It only looks members up here."""
    return _required('DISCORD_BOT_TOKEN')


def bot_secret():
    """What the Vice Verify Bot sends to prove itself. Blank means nobody gets in."""
    return _optional('APPLICATIONS_BOT_SECRET')


def turnstile_site_key():
    """Public: the page shows the bot check with it. Off unless the secret is set too."""
    return _optional('TURNSTILE_SITE_KEY')


def turnstile_secret_key():
    return _optional('TURNSTILE_SECRET_KEY')


def guild_id(community):
    return _required(GUILD_ID_NAMES[community])


def redirect_uris():
    return config('APPLICATIONS_REDIRECT_URIS', default=DEFAULT_REDIRECT_URIS, cast=Csv())
