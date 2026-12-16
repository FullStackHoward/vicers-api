"""
Who an applicant is.

Discord says so once, at sign-in. After that the page sends back the signed token it
was given. The token names a Discord account and grants nothing else, and it is short
lived because the page only needs it while someone is applying or checking.
"""

from dataclasses import dataclass

from django.core import signing
from rest_framework import authentication, exceptions

from . import conf

SALT = 'applications.identity'
TTL_SECONDS = 2 * 60 * 60


@dataclass(frozen=True)
class Applicant:
    discord_id: str
    username: str
    display_name: str

    # What DRF's IsAuthenticated asks of a user.
    is_authenticated = True


def sign(applicant):
    payload = {'id': applicant.discord_id, 'username': applicant.username, 'name': applicant.display_name}
    return signing.dumps(payload, key=conf.signing_key(), salt=SALT)


class ApplicantIdentity(authentication.BaseAuthentication):
    header = 'X-Applicant-Identity'

    def authenticate_header(self, request):
        # Without this DRF answers 403 instead of 401, and the page could not tell that
        # signing in again would help.
        return self.header

    def authenticate(self, request):
        token = request.headers.get(self.header)
        if not token:
            return None
        try:
            payload = signing.loads(token, key=conf.signing_key(), salt=SALT, max_age=TTL_SECONDS)
        except signing.BadSignature:  # Expired tokens land here too.
            raise exceptions.AuthenticationFailed('Sign in with Discord again.')
        return Applicant(payload['id'], payload['username'], payload['name']), None
