"""
The applicant's side. Discord is never called: member lookups are answered from
`self.servers`, which maps a community to a list of roles, None for "not in the
server", or an exception.
"""

import io
import json
import os
import urllib.error
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from applications import identity, throttles, views
from applications.models import Application, ApplicationSettings, Question
from arcade import discord_api

from .test_models import PERSON, SIGN_IN, application

VERIFIED = {'vicegamers': '111111111111111111', 'vicecreators': '222222222222222222'}
STAFF = '333333333333333333'
DISCORD_LINK = 'https://discord.example/'
ENV = {**SIGN_IN, 'DISCORD_BOT_TOKEN': 'bot-token', 'VG_GUILD_ID': '10', 'VC_GUILD_ID': '20'}
GUILDS = {'10': 'vicegamers', '20': 'vicecreators'}

ANSWERS = {
    'hoping_for': 'Friendly people to play with in the evenings.',
    'platforms': ['steam'],
    'playing_now': 'Fortnite',
    'timezone': 'America/New_York',
    'usually_online': ['varies'],
    'age_ok': 'yes',
    'found_us': 'search',
    'consent': True,
}


def unknown_member():
    return discord_api.DiscordError('Unknown Member', status=404, code=discord_api.UNKNOWN_MEMBER)


class ApiCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.servers = {'vicegamers': None, 'vicecreators': None}
        for patcher in (
            mock.patch.dict(os.environ, ENV),
            mock.patch.object(discord_api, 'guild_member', side_effect=self.guild_member),
        ):
            self.lookups = patcher.start()
            self.addCleanup(patcher.stop)
        for community, role in VERIFIED.items():
            ApplicationSettings.objects.filter(community=community).update(
                intake_open=True, rules_url='https://example.com/rules', discord_url=DISCORD_LINK,
                verified_role_id=role, staff_role_ids=STAFF)

    def guild_member(self, guild_id, discord_id, bot_token=None, timeout=None):
        found = self.servers[GUILDS[guild_id]]
        if found is None:
            raise unknown_member()
        if isinstance(found, Exception):
            raise found
        return {'roles': found}

    def headers(self, person=PERSON):
        token = identity.sign(identity.Applicant(person, 'someone', 'Some One'))
        return {'HTTP_X_APPLICANT_IDENTITY': token}

    def get(self, path, **extra):
        return self.client.get(f'/api/applications/{path}/', **{**self.headers(), **extra})

    def post(self, path, body=None, **extra):
        return self.client.post(
            f'/api/applications/{path}/', body if body is not None else {}, content_type='application/json',
            **{**self.headers(), **extra})

    def apply(self, community='vicegamers', **changes):
        return self.post(f'{community}/apply', {'answers': {**ANSWERS, **changes}})

    def refused(self, response, status, code):
        self.assertEqual((response.status_code, response.json()['error']), (status, code), response.content)
        self.assertTrue(response.json()['detail'])


class FormTests(ApiCase):
    def form(self, community='vicegamers'):
        return self.client.get(f'/api/applications/{community}/form/').json()

    def test_lists_active_questions_in_order_without_signing_in(self):
        Question.objects.filter(community='vicegamers', key='voice_chat').update(active=False)
        form = self.form()
        expected = Question.objects.filter(community='vicegamers', active=True).values_list('key', flat=True)
        self.assertEqual([q['key'] for q in form['questions']], list(expected))
        self.assertTrue(form['accepting'])
        self.assertEqual(form['client_id'], '1')

    def test_never_gives_away_the_discord_link(self):
        self.assertNotIn(DISCORD_LINK, json.dumps(self.form()))

    def test_closed_shows_no_questions(self):
        ApplicationSettings.objects.update(intake_open=False)
        form = self.form()
        self.assertEqual((form['accepting'], form['questions']), (False, []))

    def test_no_active_questions_counts_as_closed(self):
        Question.objects.update(active=False)
        self.assertFalse(self.form()['accepting'])
        self.refused(self.apply(), 403, 'closed')

    def test_works_before_the_sign_in_app_exists(self):
        with mock.patch.dict(os.environ, {'APPLICATIONS_CLIENT_ID': ''}):
            self.assertEqual(self.form()['client_id'], '')

    def test_unknown_community(self):
        self.refused(self.client.get('/api/applications/elsewhere/form/'), 404, 'not_found')


class SignInTests(ApiCase):
    BODY = {'code': 'abc', 'redirect_uri': 'https://vicegamers.com/apply/'}
    USER = {'id': PERSON, 'username': 'someone', 'global_name': 'Some One', 'avatar': None}

    def sign_in(self, body=None, exchange=None, user=None, **extra):
        with mock.patch.object(discord_api, 'exchange_code', side_effect=exchange,
                               return_value={'access_token': 'discord-token'}) as self.exchange, \
             mock.patch.object(discord_api, 'current_user', return_value=user or self.USER):
            return self.client.post('/api/applications/sign-in/', self.BODY if body is None else body,
                                    content_type='application/json', **extra)

    def test_the_token_it_returns_works(self):
        response = self.sign_in()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['account']['discord_id'], PERSON)
        self.assertNotIn('discord-token', response.content.decode())
        status = self.client.get('/api/applications/vicegamers/status/',
                                 HTTP_X_APPLICANT_IDENTITY=response.json()['identity'])
        self.assertEqual(status.json()['account'],
                         {'discord_id': PERSON, 'username': 'someone', 'display_name': 'Some One'})

    def test_uses_its_own_app_not_the_arcades(self):
        self.sign_in()
        self.exchange.assert_called_once_with('abc', self.BODY['redirect_uri'], '1', 'not-a-real-secret')

    def test_only_from_the_application_pages(self):
        for uri in ['https://evil.example/apply/', 'https://vicegamers.com/apply', 'https://arcade.vicers.net/']:
            self.refused(self.sign_in({**self.BODY, 'redirect_uri': uri}), 400, 'bad_redirect')
            self.exchange.assert_not_called()

    def test_incomplete_or_odd_requests(self):
        for body in [{}, [], {**self.BODY, 'code': ''}, {**self.BODY, 'code': '\ud83d'}, {**self.BODY, 'code': 'a\0'}]:
            with self.subTest(body=body):
                self.refused(self.sign_in(body), 400, 'invalid')

    def test_tells_a_stale_code_from_our_own_mistake_and_an_outage(self):
        self.refused(self.sign_in(exchange=discord_api.DiscordError('x', status=400)), 400, 'sign_in_expired')
        with self.assertLogs('applications.views', 'ERROR'):
            self.refused(self.sign_in(exchange=discord_api.DiscordError('x', status=401)), 503, 'discord_unavailable')
        self.refused(self.sign_in(exchange=discord_api.DiscordUnavailable('x')), 503, 'discord_unavailable')

    def test_limited_per_visitor(self):
        with mock.patch.object(throttles.VisitorThrottle, 'rate', '2/min'):
            first = {'HTTP_X_FORWARDED_FOR': '8.8.8.8'}
            self.assertEqual([self.sign_in(**first).status_code for _ in range(3)], [200, 200, 429])
            # Making up the start of the header does not help.
            self.refused(self.sign_in(HTTP_X_FORWARDED_FOR='1.1.1.1, 8.8.8.8'), 429, 'throttled')
            self.assertEqual(self.sign_in(HTTP_X_FORWARDED_FOR='9.9.9.9').status_code, 200)


class IdentityTests(ApiCase):
    def test_every_personal_endpoint_needs_a_good_token(self):
        good = self.headers()['HTTP_X_APPLICANT_IDENTITY']
        with mock.patch('django.core.signing.time.time', return_value=1_000_000):
            old = self.headers()['HTTP_X_APPLICANT_IDENTITY']
        with mock.patch.dict(os.environ, {'APPLICATIONS_SIGNING_KEY': 'another-key'}):
            foreign = self.headers()['HTTP_X_APPLICANT_IDENTITY']
        for token in ['', 'junk', good[:-1] + ('a' if good[-1] != 'a' else 'b'), old, foreign]:
            for method, path in [('get', 'status'), ('post', 'apply'), ('post', 'withdraw')]:
                with self.subTest(token=token[:12], path=path):
                    response = getattr(self, method)(f'vicegamers/{path}', HTTP_X_APPLICANT_IDENTITY=token)
                    self.assertEqual(response.status_code, 401)
        self.assertEqual(Application.objects.count(), 0)
        response = self.client.get('/api/applications/vicegamers/status/')
        self.refused(response, 401, 'not_authenticated')
        self.assertEqual(response.json()['detail'], 'Sign in with Discord first.')

    def test_sites_may_send_the_header(self):
        with self.settings(CORS_ALLOWED_ORIGINS=['https://site.example']):
            response = self.client.options(
                '/api/applications/vicegamers/apply/', HTTP_ORIGIN='https://site.example',
                HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS='content-type,x-applicant-identity')
        self.assertIn('x-applicant-identity', response.headers['access-control-allow-headers'])


class StatusTests(ApiCase):
    def status(self):
        response = self.get('vicegamers/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        return response.json()

    def pick(self, *keys):
        status = self.status()
        return tuple(status[key] for key in keys)

    def test_a_newcomer_can_apply_and_sees_no_discord_link(self):
        self.assertEqual(self.pick('can_apply', 'accepted', 'in_server', 'discord_url', 'application'),
                         (True, None, False, None, None))

    def test_waiting_room_is_not_accepted(self):
        self.servers['vicegamers'] = []
        self.assertEqual(self.pick('can_apply', 'in_server', 'discord_url'), (True, True, None))

    def test_verified_or_staff_in_either_server_need_not_apply(self):
        for community, role, accepted in [
            ('vicegamers', VERIFIED['vicegamers'], 'here'),
            ('vicegamers', STAFF, 'here'),
            ('vicecreators', VERIFIED['vicecreators'], 'elsewhere'),
            ('vicecreators', STAFF, 'elsewhere'),
        ]:
            with self.subTest(community=community, role=role):
                cache.clear()
                self.servers = {'vicegamers': None, 'vicecreators': None, community: ['9', role]}
                self.assertEqual(self.pick('can_apply', 'accepted', 'discord_url'), (False, accepted, DISCORD_LINK))
                self.refused(self.apply(), 409, 'already_accepted')

    def test_one_servers_role_means_nothing_in_the_other(self):
        self.servers['vicecreators'] = [VERIFIED['vicegamers']]
        self.assertTrue(self.status()['can_apply'])

    def test_open_application_is_prompted_to_join(self):
        application(status='needs_info')
        status = self.status()
        self.assertEqual((status['can_apply'], status['in_server'], status['discord_url']), (False, False, DISCORD_LINK))
        self.assertEqual((status['application']['status'], status['application']['open']), ('needs_info', True))

    def test_denied_sees_the_reason_and_can_apply_again(self):
        application(status='denied', decision_reason='Too quiet.', staff_note='private-note',
                    decided_by='444444444444444444', flags=[{'key': 'f', 'severity': 'info', 'text': 'flag-text'}],
                    staff_flags=[{'key': 's', 'severity': 'warn', 'text': 'staff-flag-text'}])
        status = self.status()
        self.assertEqual((status['can_apply'], status['discord_url']), (True, None))
        self.assertEqual(status['application']['reason'], 'Too quiet.')
        for hidden in ['private-note', '444444444444444444', 'flag-text']:
            self.assertNotIn(hidden, json.dumps(status))

    def test_an_open_application_wins_over_newer_history(self):
        application()
        application(status='denied')
        self.assertEqual(self.status()['application']['status'], 'submitted')

    def test_someone_approved_who_lost_the_role_can_apply_again(self):
        application(status='approved')
        self.assertTrue(self.status()['can_apply'])

    def test_an_outage_never_reads_as_not_accepted(self):
        for problem in [discord_api.DiscordUnavailable('x'), discord_api.DiscordError('x', status=403, code=50001),
                        discord_api.DiscordError('Unknown Guild', status=404, code=10004)]:
            with self.subTest(problem=problem), self.assertLogs('applications.standing'):
                self.servers = {'vicegamers': problem, 'vicecreators': problem}
                # A newcomer still gets the form. The bot waives it later if need be.
                self.assertEqual(self.pick('can_apply', 'in_server'), (True, None))
                approved = application(status='approved')
                self.assertEqual(self.pick('can_apply', 'discord_url'), (False, DISCORD_LINK))
                self.refused(self.apply(), 503, 'discord_unavailable')
                Application.objects.filter(pk=approved.pk).update(status='denied')

    def test_without_the_role_id_acceptance_is_unknown(self):
        ApplicationSettings.objects.update(verified_role_id='')
        self.servers['vicegamers'] = ['9']
        application(status='approved')
        self.assertEqual(self.pick('in_server', 'can_apply', 'discord_url'), (True, False, DISCORD_LINK))

    def test_closed_intake_still_shows_where_things_stand(self):
        application()
        ApplicationSettings.objects.update(intake_open=False)
        self.assertEqual(self.pick('accepting', 'can_apply', 'discord_url'), (False, False, DISCORD_LINK))

    def test_lookups_are_remembered_briefly_but_failures_are_not(self):
        self.status()
        self.status()
        self.assertEqual(self.lookups.call_count, 2)
        cache.clear()
        self.servers['vicegamers'] = discord_api.DiscordUnavailable('x')
        with self.assertLogs('applications.standing'):
            self.status()
        self.servers['vicegamers'] = []
        self.assertTrue(self.status()['in_server'])

    def test_nobody_sees_anyone_else(self):
        application()
        response = self.get('vicegamers/status', **self.headers('555555555555555555'))
        self.assertIsNone(response.json()['application'])

    def test_limited_per_person(self):
        with mock.patch.object(throttles.ApplicantThrottle, 'rate', '2/min'):
            codes = [self.get('vicegamers/status').status_code for _ in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            other = self.get('vicegamers/status', **self.headers('555555555555555555'))
            self.assertEqual(other.status_code, 200)


class ApplyTests(ApiCase):
    def test_stores_the_application_and_prompts_to_join(self):
        response = self.apply(age_ok='no', xbox_gamertag='typed into a hidden question')
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body['can_apply'], body['in_server'], body['discord_url']), (False, False, DISCORD_LINK))
        self.assertEqual(body['application']['status'], 'submitted')
        self.assertNotIn('flags', json.dumps(body))

        row = Application.objects.get()
        self.assertEqual((row.community, row.discord_id, row.discord_username), ('vicegamers', PERSON, 'someone'))
        self.assertEqual({a['key']: a['value'] for a in row.answers}, {**ANSWERS, 'age_ok': 'no'})
        self.assertIn('under_25', [f['key'] for f in row.flags])
        self.assertIsNone(row.joined_at)

    def test_says_which_answers_need_fixing_and_keeps_nothing(self):
        response = self.apply(consent=False, timezone='Mars/Base')
        self.refused(response, 400, 'answers_need_fixing')
        self.assertEqual(set(response.json()['fields']), {'consent', 'timezone'})
        self.assertEqual(Application.objects.count(), 0)
        self.lookups.assert_not_called()

    def test_odd_requests(self):
        for body in [[], {}, {'answers': None}, {'answers': ['a']}, {'answers': 'a'}]:
            with self.subTest(body=body):
                self.refused(self.post('vicegamers/apply', body), 400, 'bad_answers')
        response = self.client.post('/api/applications/vicegamers/apply/', '{', content_type='application/json',
                                    **self.headers())
        self.refused(response, 400, 'parse_error')
        self.refused(self.post('vicegamers/apply', {'answers': ANSWERS, 'leave_blank': 'x'}), 400, 'rejected')
        self.assertEqual(Application.objects.count(), 0)

    def test_closed(self):
        ApplicationSettings.objects.filter(community='vicegamers').update(intake_open=False)
        self.refused(self.apply(), 403, 'closed')

    def test_one_open_application_per_community(self):
        self.assertEqual(self.apply().status_code, 201)
        self.refused(self.apply(), 409, 'already_open')
        application('vicecreators')
        self.assertEqual(Application.objects.count(), 2)

    def test_two_sent_at_once(self):
        real = views.standing

        def slow(*args, **kwargs):
            found = real(*args, **kwargs)
            application()  # The other request finishes first.
            return found

        with mock.patch.object(views, 'standing', slow):
            self.refused(self.apply(), 409, 'already_open')
        self.assertEqual(Application.objects.count(), 1)

    def test_applying_again_after_a_denial_is_flagged(self):
        application(status='denied')
        self.assertEqual(self.apply().status_code, 201)
        self.assertIn('denied_before', [f['key'] for f in Application.objects.open().get().flags])

    def test_denial_in_the_other_community_stays_with_staff(self):
        application('vicecreators', status='denied')
        self.assertEqual(self.apply().status_code, 201)
        row = Application.objects.open().get()
        self.assertEqual([f['key'] for f in row.staff_flags], ['denied_in_vicecreators'])
        self.assertNotIn('Vice Creators', json.dumps(row.flags))

    def test_acceptance_is_checked_fresh(self):
        self.get('vicegamers/status')
        self.servers['vicegamers'] = [VERIFIED['vicegamers']]
        self.refused(self.apply(), 409, 'already_accepted')

    def test_daily_limit(self):
        for _ in range(views.DAILY_LIMIT):
            self.assertEqual(self.apply().status_code, 201)
            self.assertEqual(self.post('vicegamers/withdraw').status_code, 200)
        self.refused(self.apply(), 429, 'daily_limit')
        Application.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.assertEqual(self.apply().status_code, 201)


class WithdrawTests(ApiCase):
    def test_closes_it_and_lets_them_apply_again(self):
        row = application()
        body = self.post('vicegamers/withdraw').json()
        self.assertEqual((body['application']['status'], body['can_apply'], body['discord_url']),
                         ('withdrawn', True, None))
        row.refresh_from_db()
        self.assertIsNotNone(row.closed_at)

    def test_leaves_decisions_other_people_and_other_communities_alone(self):
        denied = application(status='denied')
        elsewhere = application('vicecreators')
        theirs = application(discord_id='555555555555555555')
        self.refused(self.post('vicegamers/withdraw'), 409, 'nothing_open')
        for row, status in [(denied, 'denied'), (elsewhere, 'submitted'), (theirs, 'submitted')]:
            row.refresh_from_db()
            self.assertEqual(row.status, status)


class DiscordCallTests(TestCase):
    """The real calls, down to the request that would be sent."""

    def sent(self, call, answer=b'{"roles": [], "access_token": "t"}'):
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('urllib.request.urlopen', return_value=io.BytesIO(answer)) as urlopen:
            call()
        return urlopen.call_args.args[0]

    def test_member_lookup_uses_the_shared_bot(self):
        from applications import standing
        cache.clear()
        self.addCleanup(cache.clear)
        request = self.sent(lambda: standing.membership('vicecreators', PERSON))
        self.assertTrue(request.full_url.endswith(f'/guilds/20/members/{PERSON}'))
        self.assertEqual(request.get_header('Authorization'), 'Bot bot-token')

    def test_member_lookup_reads_discords_own_error(self):
        from applications import standing
        body = json.dumps({'message': 'Unknown Member', 'code': 10007}).encode()
        error = urllib.error.HTTPError('u', 404, 'Not Found', {}, io.BytesIO(body))
        cache.clear()
        self.addCleanup(cache.clear)
        with mock.patch.dict(os.environ, ENV), mock.patch('urllib.request.urlopen', side_effect=error):
            self.assertEqual(standing.membership('vicegamers', PERSON), standing.ABSENT)
