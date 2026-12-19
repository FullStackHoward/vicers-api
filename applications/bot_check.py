"""
Cloudflare Turnstile: the bot check above the button on the application pages.

The page shows the check and gets a token from it. The token proves nothing until
Cloudflare confirms it here, so a script that posts straight to the API is refused too.

Off until both keys are set, so this can go live before the keys exist.
"""

import http.client
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from . import conf

logger = logging.getLogger(__name__)

VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'
TIMEOUT_SECONDS = 5
MAX_TOKEN_LENGTH = 2048

# What Cloudflare says when the visitor's token is the problem. Anything else is our own
# mistake or an outage. Each token works once, for five minutes.
BAD_TOKEN = {'missing-input-response', 'invalid-input-response', 'timeout-or-duplicate'}


class Unavailable(Exception):
    """No usable answer. Never treat this as a pass."""


def site_key():
    """What the page needs to show the check. Blank when it is off."""
    return conf.turnstile_site_key() if is_on() else ''


def is_on():
    return bool(conf.turnstile_site_key() and conf.turnstile_secret_key())


def passed(token):
    """Whether Cloudflare confirms this token. Using it up is part of asking."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        return False
    answer = _ask({'secret': conf.turnstile_secret_key(), 'response': token})
    if answer.get('success') is True:
        return True
    errors = answer.get('error-codes') or []
    if errors and set(errors) <= BAD_TOKEN:
        return False
    raise Unavailable(f'Cloudflare answered {errors or "without a reason"}')


def _ask(fields):
    request = urllib.request.Request(
        VERIFY_URL, data=urllib.parse.urlencode(fields).encode(), headers={'User-Agent': 'vicers-api'})
    try:
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            # A wrong secret key comes back as a 400 that says so.
            raw = error.read()
        answer = json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise Unavailable(str(error))
    if not isinstance(answer, dict):
        raise Unavailable('Cloudflare returned something unexpected')
    return answer
