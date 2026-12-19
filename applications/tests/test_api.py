"""
The applicant's side. Discord is never called: member lookups are answered from
`self.servers`, which maps a community to a list of roles, None for "not in the
server", or an exception.
"""

import bz2
import http.client
import io
import json
import os
import urllib.error
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from applications import bot_check, identity, standing, throttles, views
from applications.answers import form_version
from applications.models import Application, ApplicationSettings, Question
from arcade import discord_api
from arcade.views import RunParser
from vicers.parsers import LimitedJSONParser

from .test_models import PERSON, SIGN_IN, application

VERIFIED = {'vicegamers': '111111111111111111', 'vicecreators': '222222222222222222'}
STAFF = '333333333333333333'
DISCORD_LINK = 'https://discord.example/'
ENV = {**SIGN_IN, 'DISCORD_BOT_TOKEN': 'bot-token', 'VG_GUILD_ID': '10', 'VC_GUILD_ID': '20',
       'TURNSTILE_SITE_KEY': '', 'TURNSTILE_SECRET_KEY': ''}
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
                intake_open=True, discord_url=DISCORD_LINK,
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
        return self.send({**ANSWERS, **changes}, community)

    def send(self, answers, community='vicegamers', **extra):
        version = form_version(ApplicationSettings.for_community(community).active_questions())
        return self.post(f'{community}/apply', {'form_version': version, 'answers': answers, **extra})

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

    def test_each_community_has_its_own_notice_even_while_closed(self):
        self.assertEqual(self.form()['notice'], '')
        ApplicationSettings.objects.filter(community='vicegamers').update(notice='Read <b>this</b>.', intake_open=False)
        self.assertEqual(self.form()['notice'], 'Read <b>this</b>.')
        self.assertEqual(self.form('vicecreators')['notice'], '')

    def test_a_notice_does_not_interrupt_someone_typing(self):
        before = self.form()['form_version']
        ApplicationSettings.objects.update(notice='New')
        self.assertEqual(self.form()['form_version'], before)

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
            cache.clear()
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

    def test_lookups_are_remembered_briefly(self):
        self.status()
        self.status()
        self.assertEqual(self.lookups.call_count, 2)

    def test_one_failed_lookup_pauses_them_for_everyone(self):
        for problem in [discord_api.DiscordUnavailable('x'), discord_api.DiscordError('x', status=429)]:
            with self.subTest(problem=problem):
                cache.clear()
                self.lookups.reset_mock()
                self.servers['vicegamers'] = problem
                with self.assertLogs('applications.standing'):
                    self.status()
                other = self.get('vicecreators/status', **self.headers('555555555555555555'))
                self.assertIsNone(other.json()['in_server'])
                self.assertEqual(self.apply().status_code, 201)
                self.assertEqual(self.lookups.call_count, 1)
                Application.objects.update(status='withdrawn', closed_at=timezone.now() - timedelta(hours=1))

    def test_a_pause_does_not_forget_members(self):
        for community, accepted in [('vicegamers', 'here'), ('vicecreators', 'elsewhere')]:
            with self.subTest(accepted=accepted):
                cache.clear()
                self.servers = {'vicegamers': None, 'vicecreators': None, community: [VERIFIED[community]]}
                self.assertEqual(self.status()['accepted'], accepted)
                cache.set(standing.PAUSED, True)
                self.assertEqual(self.pick('accepted', 'can_apply', 'discord_url'), (accepted, False, DISCORD_LINK))
                self.refused(self.apply(), 409, 'already_accepted')

    def test_a_wrong_server_id_only_affects_that_community(self):
        self.servers = {'vicegamers': discord_api.DiscordError('Unknown Guild', status=404, code=10004),
                        'vicecreators': [VERIFIED['vicecreators']]}
        with self.assertLogs('applications.standing', 'ERROR'):
            self.assertEqual(self.pick('accepted', 'in_server'), ('elsewhere', None))

    def test_approval_shows_at_once(self):
        self.servers['vicegamers'] = []
        waiting = application()
        self.status()
        self.servers['vicegamers'] = [VERIFIED['vicegamers']]
        Application.objects.filter(pk=waiting.pk).update(status='approved', closed_at=timezone.now())
        self.assertEqual(self.pick('accepted', 'can_apply', 'discord_url'), ('here', False, DISCORD_LINK))

    def test_nobody_sees_anyone_else(self):
        application()
        self.servers['vicegamers'] = [VERIFIED['vicegamers']]
        self.assertEqual(self.status()['accepted'], 'here')
        self.servers['vicegamers'] = None
        other = self.get('vicegamers/status', **self.headers('555555555555555555')).json()
        self.assertEqual((other['application'], other['accepted'], other['discord_url']), (None, None, None))

    def test_limited_per_person(self):
        with mock.patch.object(throttles.ApplicantThrottle, 'rate', '2/min'):
            codes = [self.get('vicegamers/status').status_code for _ in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            other = self.get('vicegamers/status', **self.headers('555555555555555555'))
            self.assertEqual(other.status_code, 200)


class BotCheckTests(ApiCase):
    KEYS = {'TURNSTILE_SITE_KEY': 'site-key', 'TURNSTILE_SECRET_KEY': 'turnstile-secret'}

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.dict(os.environ, self.KEYS),
                        mock.patch.object(bot_check.urllib.request, 'urlopen', side_effect=self.cloudflare)):
            self.asked = patcher.start()
            self.addCleanup(patcher.stop)
        self.answer = {'success': True, 'error-codes': []}

    def cloudflare(self, request, timeout=None):
        self.sent = parse_qs(request.data.decode())
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(self.answer if isinstance(self.answer, bytes) else json.dumps(self.answer).encode())

    def no(self, *codes):
        return {'success': False, 'error-codes': list(codes)}

    def test_a_confirmed_check_goes_through_in_both_communities(self):
        for community in ['vicegamers', 'vicecreators']:
            with self.subTest(community=community):
                self.assertEqual(
                    self.client.get(f'/api/applications/{community}/form/').json()['turnstile_site_key'], 'site-key')
                self.refused(self.send({}, community), 400, 'answers_need_fixing')
                self.asked.assert_not_called()
        self.assertEqual(self.send(ANSWERS, turnstile_token='token').status_code, 201)
        self.assertEqual(self.sent, {'secret': ['turnstile-secret'], 'response': ['token']})

    def test_both_communities_refuse_without_it(self):
        for community in ['vicegamers', 'vicecreators']:
            with self.subTest(community=community), \
                 mock.patch.object(views, 'clean_answers', return_value=({}, {})):
                self.refused(self.send({}, community), 400, 'bot_check_failed')
        self.assertEqual(Application.objects.count(), 0)

    def test_a_missing_or_odd_token_is_refused_without_asking(self):
        for token in [None, '', 1, ['a'], {}, 'a' * 2049]:
            with self.subTest(token=str(token)[:10]):
                self.refused(self.send(ANSWERS, turnstile_token=token), 400, 'bot_check_failed')
        self.asked.assert_not_called()
        self.lookups.assert_not_called()

    def test_a_made_up_or_used_token_is_refused(self):
        for code in ['invalid-input-response', 'timeout-or-duplicate']:
            with self.subTest(code=code):
                self.answer = self.no(code)
                self.refused(self.send(ANSWERS, turnstile_token='token'), 400, 'bot_check_failed')
        self.assertEqual(Application.objects.count(), 0)

    def test_an_outage_or_wrong_secret_is_never_a_pass(self):
        wrong_secret = urllib.error.HTTPError(
            'u', 400, 'Bad Request', {}, io.BytesIO(json.dumps(self.no('invalid-input-secret')).encode()))
        for answer in [wrong_secret, urllib.error.URLError('down'), TimeoutError(), http.client.IncompleteRead(b''),
                       b'<html>', b'[]', self.no(), self.no('internal-error'), {}]:
            with self.subTest(answer=str(answer)):
                self.answer = answer
                with self.assertLogs('applications.views', 'ERROR') as logs:
                    self.refused(self.send(ANSWERS, turnstile_token='token'), 503, 'bot_check_unavailable')
                self.assertNotIn('turnstile-secret', str(logs.output))
        self.assertEqual(Application.objects.count(), 0)

    def test_off_until_both_keys_are_set(self):
        for number, name in enumerate(self.KEYS):
            with self.subTest(blank=name), mock.patch.dict(os.environ, {name: ''}):
                self.assertEqual(
                    self.client.get('/api/applications/vicegamers/form/').json()['turnstile_site_key'], '')
                person = self.headers(str(555555555555555550 + number))
                version = form_version(ApplicationSettings.for_community('vicegamers').active_questions())
                response = self.post('vicegamers/apply', {'form_version': version, 'answers': ANSWERS}, **person)
                self.assertEqual(response.status_code, 201, response.content)
        self.asked.assert_not_called()

    def test_the_secret_never_reaches_the_page(self):
        self.assertNotIn('turnstile-secret', self.client.get('/api/applications/vicegamers/form/').content.decode())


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

    def test_keeps_where_they_came_from_for_staff_only(self):
        touch = {'source': 'ChatGPT.com', 'medium': 'x<b>', 'campaign': '', 'referrer': None, 'page': '/secret'}
        response = self.send(ANSWERS, first_touch=touch)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Application.objects.get().first_touch, {'source': 'chatgpt.com', 'medium': 'xb'})
        self.assertNotIn('chatgpt', response.content.decode())

    def test_a_bad_source_never_stops_an_application(self):
        bad = [None, [], 'a', 1, {'source': ['a']}, {'source': {}}, {'campaign': 'me@example.com'}, {'medium': '\x00'}]
        for number, touch in enumerate(bad):
            with self.subTest(touch=touch):
                person = str(555555555555555550 + number)
                version = form_version(ApplicationSettings.for_community('vicegamers').active_questions())
                response = self.post('vicegamers/apply', {
                    'form_version': version, 'answers': ANSWERS, 'first_touch': touch,
                }, **self.headers(person))
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(Application.objects.get(discord_id=person).first_touch, {})

    def test_a_source_label_stays_short(self):
        self.send(ANSWERS, first_touch={'source': 'a' * 500})
        self.assertEqual(Application.objects.get().first_touch, {'source': 'a' * 60})

    def test_says_which_answers_need_fixing_and_keeps_nothing(self):
        response = self.apply(consent=False, timezone='Mars/Base')
        self.refused(response, 400, 'answers_need_fixing')
        self.assertEqual(set(response.json()['fields']), {'consent', 'timezone'})
        self.assertEqual(Application.objects.count(), 0)
        self.lookups.assert_not_called()

    def test_odd_requests(self):
        for answers in [None, ['a'], 'a']:
            with self.subTest(answers=answers):
                self.refused(self.send(answers), 400, 'bad_answers')
        for body in [[], {}, {'answers': ANSWERS}]:
            with self.subTest(body=body):
                self.refused(self.post('vicegamers/apply', body), 409, 'form_changed')
        response = self.client.post('/api/applications/vicegamers/apply/', '{', content_type='application/json',
                                    **self.headers())
        self.refused(response, 400, 'parse_error')
        self.refused(self.send(ANSWERS, leave_blank='x'), 400, 'rejected')
        self.assertEqual(Application.objects.count(), 0)

    def test_questions_edited_while_someone_is_typing(self):
        seen = self.client.get('/api/applications/vicegamers/form/').json()['form_version']
        body = {'form_version': seen, 'answers': ANSWERS}
        age = Question.objects.get(community='vicegamers', key='age_ok')
        age.label = 'Are you under 25?'
        age.save()
        self.refused(self.post('vicegamers/apply', body), 409, 'form_changed')
        self.assertEqual(Application.objects.count(), 0)
        body['form_version'] = self.client.get('/api/applications/vicegamers/form/').json()['form_version']
        self.assertEqual(self.post('vicegamers/apply', body).status_code, 201)

    def test_closed(self):
        ApplicationSettings.objects.filter(community='vicegamers').update(intake_open=False)
        self.refused(self.apply(), 403, 'closed')

    def test_one_open_application_per_community(self):
        self.assertEqual(self.apply().status_code, 201)
        self.lookups.reset_mock()
        self.refused(self.apply(), 409, 'already_open')
        self.lookups.assert_not_called()
        application('vicecreators')
        self.assertEqual(Application.objects.count(), 2)

    def test_sending_again_after_a_lost_reply_says_it_went_through(self):
        self.assertEqual(self.apply().status_code, 201)
        self.refused(self.post('vicegamers/apply', {'form_version': 'old', 'answers': ANSWERS}), 409, 'already_open')
        ApplicationSettings.objects.update(intake_open=False)
        self.refused(self.apply(), 409, 'already_open')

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
        self.lookups.reset_mock()
        self.refused(self.apply(), 429, 'daily_limit')
        self.lookups.assert_not_called()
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


class BodyTests(ApiCase):
    """Any stranger can send these, here and to the arcade."""

    PATHS = ['/api/applications/sign-in/', '/api/arcade/token']

    def send_raw(self, path, body, content_type='application/json'):
        return self.client.generic('POST', path, body, content_type=content_type)

    def test_named_encodings_are_ignored(self):
        for path in self.PATHS:
            for charset in ['bz2', 'zlib', 'rot13', 'punycode', 'utf-16']:
                with self.subTest(path=path, charset=charset):
                    body = bz2.compress(b'{"code": "x"}') if charset == 'bz2' else b'ab'
                    response = self.send_raw(path, body, f'application/json; charset={charset}')
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('JSON parse error', response.json()['detail'])

    def test_size_and_depth_are_limited(self):
        for path in self.PATHS:
            with self.subTest(path=path):
                self.assertEqual(self.send_raw(path, b' ' * (LimitedJSONParser.max_bytes + 1)).status_code, 413)
                self.assertEqual(self.send_raw(path, b'[' * 100_000 + b']' * 100_000).status_code, 400)

    def test_the_longest_possible_application_fits(self):
        Question.objects.filter(community='vicegamers', type__in=Question.WITH_LENGTH).update(max_length=1000)
        # The most bytes a character can take: an emoji written as two escapes.
        response = self.apply(**{q.key: '\U0001f600' * 1000 for q in Question.objects.filter(
            community='vicegamers', type__in=['short_text', 'long_text'])})
        self.assertEqual(response.status_code, 201, response.content)

    def test_a_long_arcade_run_fits(self):
        self.assertGreater(RunParser.max_bytes, 200_000 * 50)


class DiscordCallTests(TestCase):
    """The real calls, down to the request that would be sent."""

    def sent(self, call, answer=b'{"roles": [], "access_token": "t"}'):
        with mock.patch.dict(os.environ, ENV), \
             mock.patch('urllib.request.urlopen', return_value=io.BytesIO(answer)) as urlopen:
            call()
        return urlopen.call_args.args[0]

    def test_sign_in_sends_the_right_apps_credentials(self):
        arcade = {'VICE_ARCADE_CLIENT_ID': 'arcade-id', 'VICE_ARCADE_CLIENT_SECRET': 'arcade-secret'}
        with mock.patch.dict(os.environ, arcade):
            for extra, expected in [(('app-id', 'app-secret'), ('app-id', 'app-secret')),
                                    ((), ('arcade-id', 'arcade-secret'))]:
                request = self.sent(lambda: discord_api.exchange_code('c', 'https://a.example/', *extra))
                body = parse_qs(request.data.decode())
                self.assertEqual((body['client_id'][0], body['client_secret'][0]), expected)

    def test_a_reply_cut_off_partway_is_an_outage(self):
        def error(code, **read):
            found = urllib.error.HTTPError('u', code, 'x', {}, io.BytesIO(b''))
            found.read = mock.Mock(**read)
            return found

        cut_off = http.client.IncompleteRead(b'')
        broken = mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = cut_off
        with mock.patch.dict(os.environ, ENV):
            for reply in [http.client.BadStatusLine('x'), error(404, side_effect=TimeoutError()),
                          error(404, side_effect=cut_off), [broken]]:
                with self.subTest(reply=reply), mock.patch('urllib.request.urlopen', side_effect=reply), \
                     self.assertRaises(discord_api.DiscordUnavailable):
                    discord_api.guild_member('10', PERSON, bot_token='t')
            with mock.patch('urllib.request.urlopen', side_effect=error(502, return_value=b'null')), \
                 self.assertRaises(discord_api.DiscordError):
                discord_api.guild_member('10', PERSON, bot_token='t')

    def test_member_lookup_uses_the_shared_bot(self):
        cache.clear()
        self.addCleanup(cache.clear)
        request = self.sent(lambda: standing.membership('vicecreators', PERSON))
        self.assertTrue(request.full_url.endswith(f'/guilds/20/members/{PERSON}'))
        self.assertEqual(request.get_header('Authorization'), 'Bot bot-token')

    def test_member_lookup_reads_discords_own_error(self):
        body = json.dumps({'message': 'Unknown Member', 'code': 10007}).encode()
        error = urllib.error.HTTPError('u', 404, 'Not Found', {}, io.BytesIO(body))
        cache.clear()
        self.addCleanup(cache.clear)
        with mock.patch.dict(os.environ, ENV), mock.patch('urllib.request.urlopen', side_effect=error):
            self.assertEqual(standing.membership('vicegamers', PERSON), standing.ABSENT)
