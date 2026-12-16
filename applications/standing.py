"""
Where a person stands with a community: in its server, accepted, or applying.

Membership is asked of Discord live, because the API keeps no member list and nobody
accepted before this system existed has an application. "Discord did not answer" is kept
apart from "no": None means unknown, and nothing is ever decided from it.
"""

import logging
from dataclasses import dataclass

from django.core.cache import cache

from arcade import discord_api
from community.models import Community

from . import conf
from .models import Application, ApplicationSettings, ApplicationStatus

logger = logging.getLogger(__name__)

# Two lookups happen inside one page load, so each gets less than the usual ten seconds.
LOOKUP_TIMEOUT_SECONDS = 4

# The status page asks repeatedly while someone joins.
CACHE_SECONDS = 15


@dataclass(frozen=True)
class Membership:
    in_server: bool | None
    accepted: bool | None


UNKNOWN = Membership(None, None)
ABSENT = Membership(False, False)


def membership(community, discord_id, fresh=False):
    key = f'applications.membership.{community}.{discord_id}'
    found = None if fresh else cache.get(key)
    if found is None:
        found = _look_up(community, discord_id)
        if found != UNKNOWN:
            cache.set(key, found, CACHE_SECONDS)
    return found


def _look_up(community, discord_id):
    try:
        member = discord_api.guild_member(
            conf.guild_id(community), discord_id, bot_token=conf.bot_token(), timeout=LOOKUP_TIMEOUT_SECONDS)
    except discord_api.DiscordUnavailable as error:
        logger.warning('Applications: Discord did not answer a %s member lookup: %s', community, error)
        return UNKNOWN
    except discord_api.DiscordError as error:
        # Only these two mean "not in the server". A refused token or a wrong server id
        # must not look like everybody having left.
        if error.code in (discord_api.UNKNOWN_MEMBER, discord_api.UNKNOWN_USER):
            return ABSENT
        logger.error('Applications: Discord refused a %s member lookup: %s', community, error)
        return UNKNOWN

    settings = ApplicationSettings.for_community(community)
    if settings.accepted_roles.intersection(member.get('roles', [])):
        return Membership(True, True)
    # Without the verified role's id there is no telling a member from a newcomer.
    return Membership(True, False if settings.verified_role_id else None)


@dataclass(frozen=True)
class Standing:
    settings: ApplicationSettings
    application: Application | None
    here: Membership
    elsewhere: Membership

    @property
    def accepted(self):
        if self.here.accepted:
            return 'here'
        return 'elsewhere' if self.elsewhere.accepted else None

    @property
    def unsure(self):
        """Staff said yes, and Discord cannot say whether that still holds."""
        approved = self.application and self.application.status in (
            ApplicationStatus.APPROVED, ApplicationStatus.WAIVED)
        return bool(approved and self.here.accepted is None and not self.accepted)

    @property
    def has_open_application(self):
        return bool(self.application and self.application.is_open)

    @property
    def can_apply(self):
        return self.settings.accepting and not (self.has_open_application or self.accepted or self.unsure)

    @property
    def discord_url(self):
        """Never shown to someone who still has to apply."""
        if self.has_open_application or self.accepted or self.unsure:
            return self.settings.discord_url or None
        return None


def standing(community, discord_id, fresh=False):
    # An open one always wins. The rest are history, newest first.
    mine = Application.objects.filter(community=community, discord_id=discord_id)
    # One community each way today. With more, accepted anywhere would count.
    [other] = [value for value in Community.values if value != community]
    return Standing(
        settings=ApplicationSettings.for_community(community),
        application=mine.open().first() or mine.first(),
        here=membership(community, discord_id, fresh),
        elsewhere=membership(other, discord_id, fresh),
    )
