"""
Rate limits. Counts live in each server process's memory, so the real limit is these
numbers times the number of processes. They stop a runaway page or script. The cap on
applications per day is counted in the database instead (views.DAILY_LIMIT).
"""

import ipaddress

from rest_framework.throttling import SimpleRateThrottle


def visitor_address(request):
    """
    The address our own web server saw: the last public one it added to
    X-Forwarded-For. Anything before that was sent by the visitor and can be made up.
    """
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')
    for text in reversed(forwarded):
        try:
            address = ipaddress.ip_address(text.strip())
        except ValueError:
            break
        if address.is_global:
            return str(address)
    return request.META.get('REMOTE_ADDR', '')


class VisitorThrottle(SimpleRateThrottle):
    scope = 'applications-visitor'
    rate = '30/min'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': visitor_address(request)}


class ApplicantThrottle(SimpleRateThrottle):
    scope = 'applications-applicant'
    rate = '30/min'

    def get_cache_key(self, request, view):
        if not request.user.is_authenticated:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': request.user.discord_id}
