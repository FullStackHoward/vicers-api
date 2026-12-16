"""
Flags inform staff and voters. They never block a submission, a vote or a decision.

Two lists, kept apart on purpose. `flags` go in the application post, which every
verified member can read. `staff_flags` go to the staff log only.
"""

from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from community.models import Community

from .conditions import evaluate
from .models import Application, ApplicationSettings, ApplicationStatus, FlagRule, Severity

DISCORD_EPOCH_MS = 1420070400000


def discord_created_at(discord_id):
    """When a Discord account was made. The time is the top bits of its id."""
    milliseconds = (int(discord_id) >> 22) + DISCORD_EPOCH_MS
    return datetime.fromtimestamp(milliseconds / 1000, tz=dt_timezone.utc)


def flag(key, severity, text):
    return {'key': key, 'severity': severity, 'text': text}


def rule_flags(community, values):
    rules = FlagRule.objects.filter(community=community, active=True)
    return [flag(rule.key, rule.severity, rule.text) for rule in rules if evaluate(rule.condition, values)]


def account_age_flag(community, discord_id, now):
    days = ApplicationSettings.for_community(community).account_age_flag_days
    age = now - discord_created_at(discord_id)
    if age >= timedelta(days=days):
        return None
    old = max(age.days, 0)
    return flag('account_age', Severity.WARN,
                f'Discord account is {old} {"day" if old == 1 else "days"} old.')


def denial_flag(key, community, discord_id, where):
    denied = Application.objects.filter(
        community=community, discord_id=discord_id, status=ApplicationStatus.DENIED,
    ).order_by('-closed_at')
    count = denied.count()
    if not count:
        return None
    latest = timezone.localtime(denied[0].closed_at)
    times = 'once' if count == 1 else f'{count} times'
    return flag(key, Severity.WARN,
                f'Denied {where} {times}, most recently on {latest:%b} {latest.day}, {latest.year}.')


def flags_for(community, discord_id, values, now=None):
    """Returns `(flags, staff_flags)` for a new application with these answers."""
    now = now or timezone.now()
    flags = [
        *rule_flags(community, values),
        account_age_flag(community, discord_id, now),
        denial_flag('denied_before', community, discord_id, 'here'),
    ]
    return [f for f in flags if f], staff_flags_for(community, discord_id)


def staff_flags_for(community, discord_id):
    flags = [
        denial_flag(f'denied_in_{other.value}', other.value, discord_id, f'in {other.label}')
        for other in Community if other.value != community
    ]
    return [f for f in flags if f]
