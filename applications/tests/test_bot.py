"""The bot's side: who gets in, what it is told, and that repeating a write is harmless."""

import os
import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from applications.models import Application, ApplicationSettings, StaffQuestion

from .test_api import ApiCase
from .test_models import PERSON, application

SECRET = 'the-verify-bots-own-secret'
SHARED = 'what-the-other-bots-use'
STAFF, OTHER_STAFF = '600000000000000001', '600000000000000002'
SOMEONE = '555555555555555555'
THREAD, MESSAGE, THREAD_2 = '700000000000000001', '700000000000000002', '700000000000000003'
POST = {'thread_id': THREAD, 'message_id': MESSAGE}
QUESTION = {'request_id': 'click-1', 'asked_by': STAFF, 'text': 'Which tag is yours?'}


class BotMixin:
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {'APPLICATIONS_BOT_SECRET': SECRET, 'BOT_API_SECRET': SHARED})
        patcher.start()
        self.addCleanup(patcher.stop)

    def bot(self, path, body=None, secret=SECRET, client=None):
        client, url = client or self.client, f'/api/applications/bot/{path}'
        headers = {'HTTP_X_BOT_SECRET': secret} if secret is not None else {}
        if body is None:
            return client.get(url, **headers)
        return client.post(url, body, content_type='application/json', **headers)

    def change(self, row, name, body=None, changed=True):
        """Sends it, checks whether it changed anything, and returns the application."""
        response = self.bot(f'applications/{row.pk}/{name}/', body or {})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(response.json()['changed'], changed)
        row.refresh_from_db()
        return response.json()['application']

    def conflict(self, row, name, body, code):
        before = Application.objects.filter(pk=row.pk).values().get()
        response = self.bot(f'applications/{row.pk}/{name}/', body)
        self.assertEqual((response.status_code, response.json()['error']), (409, code), response.content)
        self.assertEqual(response.json()['application']['id'], row.pk)
        self.assertEqual(Application.objects.filter(pk=row.pk).values().get(), before)

    def listed(self, community='vicegamers'):
        return self.bot(f'{community}/applications/').json()['applications']


class BotAccessTests(BotMixin, TestCase):
    def test_every_endpoint_needs_this_bots_secret(self):
        row = application()
        paths = [('vicegamers/applications/', None), (f'people/?discord_id={PERSON}', None),
                 ('questions/1/relayed/', {})]
        paths += [(f'applications/{row.pk}/{name}/', {})
                  for name in ('joined', 'posted', 'post-removed', 'ask', 'decide', 'waive')]
        for path, body in paths:
            for secret in [None, '', 'nope', SECRET + 'x', SHARED, 'é']:
                with self.subTest(path=path, secret=secret):
                    self.assertEqual(self.bot(path, body, secret).status_code, 403)
            with mock.patch.dict(os.environ, {'APPLICATIONS_BOT_SECRET': ' '}):
                for secret in ['', ' ']:
                    self.assertEqual(self.bot(path, body, secret).status_code, 403)
        row.refresh_from_db()
        self.assertEqual((row.status, row.joined_at), ('submitted', None))

    def test_unknown_things(self):
        self.assertEqual(self.bot('elsewhere/applications/').status_code, 404)
        self.assertEqual(self.bot('applications/999/joined/', {}).status_code, 404)
        self.assertEqual(self.bot('questions/999/relayed/', {}).status_code, 404)

    def test_wrong_values_change_nothing(self):
        row = application()
        for name, body in [
            ('posted', {}), ('posted', {**POST, 'thread_id': 'abc'}), ('posted', {**POST, 'thread_id': int(THREAD) // 1000}),
            ('ask', {**QUESTION, 'text': ' \u0000 '}), ('ask', {**QUESTION, 'text': 'x' * 1001}),
            ('ask', {**QUESTION, 'request_id': ''}),
            ('decide', {'decision': 'approved'}), ('decide', {'decision': 'waived', 'decided_by': STAFF}),
            ('decide', {'decision': 'denied', 'decided_by': STAFF, 'votes': {'yes': -1, 'no': 0}}),
            ('decide', []),
        ]:
            with self.subTest(name=name, body=body):
                response = self.bot(f'applications/{row.pk}/{name}/', body)
                self.assertEqual((response.status_code, response.json()['error']), (400, 'invalid'), response.content)
        row.refresh_from_db()
        self.assertEqual((row.status, row.thread_id, StaffQuestion.objects.count()), ('submitted', '', 0))


class ListTests(BotMixin, TestCase):
    def test_lists_open_ones_and_closed_ones_still_posted(self):
        waiting = application()
        posted = application(status='denied', thread_id=THREAD)
        application(status='withdrawn')
        application(status='denied', thread_id=THREAD, post_removed_at=timezone.now())
        application('vicecreators')
        self.assertEqual([one['id'] for one in self.listed()], [waiting.pk, posted.pk])

    def test_keeps_staff_only_things_apart(self):
        application(flags=[{'key': 'a'}], staff_flags=[{'key': 'denied_in_vicecreators'}], staff_note='between us')
        [one] = self.listed()
        self.assertEqual((one['flags'], one['staff_only_flags']), ([{'key': 'a'}], [{'key': 'denied_in_vicecreators'}]))
        self.assertNotIn('between us', str(one))

    def test_gives_the_bot_everything_it_shows(self):
        now = timezone.now()
        answers = [{'key': 'a', 'label': 'Q', 'display': 'A'}]
        row = application(status='denied', discord_username='someone', answers=answers, joined_at=now, decided_by=STAFF,
                          decision_reason='No.', thread_id=THREAD, first_message_id=MESSAGE, thread_posted_at=now)
        row.questions.create(request_id='a', text='?', asked_by=STAFF)
        [one] = self.listed()
        for name in ('submitted_at', 'joined_at', 'closed_at', 'posted_at'):
            self.assertTrue(one.pop(name), name)
        [question] = one.pop('questions')
        self.assertTrue(question.pop('asked_at'))
        self.assertEqual(question, {'id': row.questions.get().pk, 'text': '?', 'asked_by': STAFF, 'answer': '',
                                    'answered_at': None, 'relayed_at': None})
        self.assertEqual(one, {
            'id': row.pk, 'community': 'vicegamers', 'discord_id': PERSON, 'username': 'someone', 'status': 'denied',
            'open': False, 'answers': answers, 'flags': [], 'staff_only_flags': [], 'decided_by': STAFF, 'reason': 'No.',
            'thread_id': THREAD, 'message_id': MESSAGE, 'post_removed_at': None, 'erased': False, 'post_should_go': False,
        })

    def test_says_when_a_post_should_go(self):
        now = timezone.now()
        application(status='denied', thread_id=THREAD, closed_at=now - timedelta(days=6, hours=23))
        application(status='denied', thread_id=THREAD, closed_at=now - timedelta(days=7, minutes=1))
        application(status='denied', thread_id=THREAD, answers=[{'key': 'a'}]).erase()
        application(thread_id=THREAD, created_at=now - timedelta(days=90))
        self.assertEqual([one['post_should_go'] for one in self.listed()], [False, True, True, False])
        ApplicationSettings.objects.update(post_removal_days=1)
        self.assertEqual([one['post_should_go'] for one in self.listed()], [True, True, True, False])

    def test_reading_many_costs_no_more_queries(self):
        for number in range(12):
            row = application(discord_id=str(int(PERSON) + number))
            row.questions.create(request_id='a', text='?', asked_by=STAFF)
        with self.assertNumQueries(3):
            self.assertEqual(len(self.listed()), 12)


class PeopleTests(BotMixin, TestCase):
    def people(self, *ids):
        return self.bot('people/?' + '&'.join(f'discord_id={one}' for one in ids))

    def test_an_open_application_anywhere_counts(self):
        row = application('vicecreators', status='needs_info')
        [person, stranger] = self.people(PERSON, SOMEONE).json()['people']
        self.assertTrue(person['has_open_application'])
        self.assertEqual(person['communities']['vicecreators']['open']['id'], row.pk)
        self.assertIsNone(person['communities']['vicegamers']['open'])
        self.assertEqual((stranger['discord_id'], stranger['has_open_application'], stranger['last_closed_at']),
                         (SOMEONE, False, None))

    def test_closed_ones_do_not_count_but_restart_the_clock(self):
        now = timezone.now()
        application(status='denied', closed_at=now - timedelta(days=9))
        latest = application(status='withdrawn', closed_at=now - timedelta(days=1))
        application('vicecreators', status='withdrawn', closed_at=now - timedelta(hours=1))
        [person] = self.people(PERSON).json()['people']
        self.assertFalse(person['has_open_application'])
        self.assertEqual(person['communities']['vicegamers']['last_closed']['id'], latest.pk)
        self.assertEqual(person['last_closed_at'], person['communities']['vicecreators']['last_closed']['closed_at'])

    def test_someone_who_applied_again_has_applied(self):
        application(status='denied')
        row = application()
        [person] = self.people(PERSON).json()['people']
        self.assertTrue(person['has_open_application'])
        self.assertEqual(person['communities']['vicegamers']['open']['id'], row.pk)
        self.assertEqual(person['communities']['vicegamers']['last_closed']['status'], 'denied')

    def test_asking_badly_is_an_error_not_a_no(self):
        for ids in [[], ['abc'], [''], [PERSON] * 101]:
            with self.subTest(count=len(ids)):
                self.assertEqual(self.people(*ids).status_code, 400)
        self.assertEqual(len(self.people(PERSON, PERSON).json()['people']), 1)


class JoinAndPostTests(BotMixin, TestCase):
    def test_joining_is_recorded_once(self):
        row = application()
        self.change(row, 'joined')
        first = row.joined_at
        self.assertIsNotNone(first)
        self.change(row, 'joined', changed=False)
        self.assertEqual(row.joined_at, first)
        self.change(application('vicecreators', status='denied'), 'joined', changed=False)

    def test_posting_puts_it_in_review(self):
        row = application()
        body = self.change(row, 'posted', POST)
        self.assertEqual((body['status'], body['thread_id'], body['message_id']), ('in_review', THREAD, MESSAGE))
        self.assertTrue(row.thread_posted_at and row.joined_at)
        self.change(row, 'posted', POST, changed=False)

    def test_posting_keeps_a_waiting_question(self):
        row = application()
        self.change(row, 'ask', QUESTION)
        self.assertEqual(self.change(row, 'posted', POST)['status'], 'needs_info')

    def test_a_second_post_has_to_name_the_one_it_replaces(self):
        row = application()
        self.change(row, 'posted', POST)
        second = {'thread_id': THREAD_2, 'message_id': MESSAGE}
        self.conflict(row, 'posted', second, 'other_post')
        self.change(row, 'posted', {**second, 'replaces': THREAD})
        self.change(row, 'posted', {**second, 'replaces': THREAD}, changed=False)
        self.conflict(row, 'posted', POST, 'other_post')  # The first one, sent again late.

    def test_a_post_for_something_already_closed_is_still_known(self):
        row = application(status='withdrawn')
        self.assertEqual(self.change(row, 'posted', POST)['status'], 'withdrawn')
        self.assertEqual([one['id'] for one in self.listed()], [row.pk])
        self.change(row, 'post-removed', {'thread_id': THREAD})
        self.assertEqual(self.listed(), [])
        self.change(row, 'post-removed', {'thread_id': THREAD}, changed=False)

    def test_posting_again_after_the_post_went(self):
        row = application()
        self.change(row, 'posted', POST)
        self.change(row, 'post-removed', {'thread_id': THREAD})
        self.assertEqual([one['id'] for one in self.listed()], [row.pk])
        self.change(row, 'posted', {'thread_id': THREAD_2, 'message_id': MESSAGE, 'replaces': THREAD})
        self.assertIsNone(row.post_removed_at)
        self.conflict(row, 'post-removed', {'thread_id': THREAD}, 'other_post')


class DecisionTests(BotMixin, TestCase):
    DENIED = {'decision': 'denied', 'decided_by': STAFF, 'reason': 'Not a fit.', 'staff_note': 'Rude in chat',
              'votes': {'yes': 1, 'no': 5}}
    APPROVED = {'decision': 'approved', 'decided_by': STAFF}

    def test_records_everything(self):
        row = application()
        self.change(row, 'decide', self.DENIED)
        self.assertEqual((row.status, row.decided_by, row.decision_reason, row.staff_note, row.vote_snapshot),
                         ('denied', STAFF, 'Not a fit.', 'Rude in chat', {'yes': 1, 'no': 5}))
        self.assertIsNotNone(row.closed_at)

    def test_the_same_decision_twice_counts_once(self):
        row = application()
        self.change(row, 'decide', self.DENIED)
        closed_at = row.closed_at
        self.change(row, 'decide', {**self.DENIED, 'reason': 'Changed'}, changed=False)
        self.assertEqual((row.closed_at, row.decision_reason), (closed_at, 'Not a fit.'))

    def test_the_first_decision_stands(self):
        row = application()
        self.change(row, 'decide', self.DENIED)
        self.conflict(row, 'decide', self.APPROVED, 'already_closed')
        self.conflict(row, 'decide', {**self.DENIED, 'decided_by': OTHER_STAFF}, 'already_closed')
        self.conflict(application(status='withdrawn'), 'decide', self.APPROVED, 'already_closed')
        self.conflict(application(status='waived'), 'decide', self.DENIED, 'already_closed')
        self.conflict(application(status='waived', decided_by=STAFF), 'decide', self.APPROVED, 'already_closed')

    def test_an_approval_overtaken_by_a_waive_is_still_the_approval(self):
        row, elsewhere = application(), application('vicecreators')
        self.change(row, 'waive')
        closed_at = row.closed_at
        newer = application()
        self.change(row, 'decide', {**self.APPROVED, 'votes': {'yes': 4, 'no': 0}})
        self.assertEqual((row.status, row.decided_by, row.vote_snapshot, row.closed_at),
                         ('approved', STAFF, {'yes': 4, 'no': 0}, closed_at))
        self.change(row, 'waive', changed=False)
        elsewhere.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual((row.status, elsewhere.status, newer.status), ('approved', 'waived', 'submitted'))

    def test_approval_covers_both_communities_and_nobody_else(self):
        row, elsewhere = application(), application('vicecreators', status='needs_info')
        theirs = application('vicecreators', discord_id=SOMEONE)
        self.change(row, 'decide', self.APPROVED)
        elsewhere.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual((elsewhere.status, elsewhere.decided_by, theirs.status), ('waived', STAFF, 'submitted'))
        self.assertIsNotNone(elsewhere.closed_at)

    def test_denial_tells_the_other_communitys_staff_and_leaves_it_to_them(self):
        row, elsewhere = application(), application('vicecreators')
        self.change(row, 'decide', self.DENIED)
        elsewhere.refresh_from_db()
        self.assertEqual((elsewhere.status, elsewhere.flags), ('submitted', []))
        self.assertEqual([flag['key'] for flag in elsewhere.staff_flags], ['denied_in_vicegamers'])

    def test_staff_who_verified_someone_are_named_even_if_the_bot_waived_first(self):
        row = application()
        self.change(row, 'waive')
        closed_at = row.closed_at
        self.change(row, 'waive', {'decided_by': STAFF})
        self.change(row, 'waive', {'decided_by': STAFF}, changed=False)
        self.change(row, 'waive', {'decided_by': OTHER_STAFF}, changed=False)
        self.assertEqual((row.decided_by, row.closed_at), (STAFF, closed_at))
        self.conflict(row, 'decide', {**self.APPROVED, 'decided_by': OTHER_STAFF}, 'already_closed')
        row.erase()
        self.change(row, 'waive', {'decided_by': OTHER_STAFF}, changed=False)

    def test_waiving_closes_that_application_only(self):
        row, elsewhere = application(status='needs_info'), application('vicecreators')
        self.change(row, 'waive', {'decided_by': STAFF})
        self.assertEqual((row.status, row.decided_by), ('waived', STAFF))
        again = application()
        self.change(row, 'waive', changed=False)  # A late repeat leaves a newer one alone.
        for other in (again, elsewhere):
            other.refresh_from_db()
            self.assertEqual(other.status, 'submitted')
        denied = application(status='denied')
        self.change(denied, 'waive', changed=False)
        self.assertEqual(denied.status, 'denied')


class QuestionTests(BotMixin, ApiCase):
    def setUp(self):
        super().setUp()
        self.row = application()

    def ask(self, **changes):
        self.change(self.row, 'ask', {**QUESTION, **changes})
        return StaffQuestion.objects.last()

    def answer(self, question, text='The second one'):
        return self.post('vicegamers/answer', {'question': question.pk, 'answer': text})

    def test_there_and_back(self):
        question = self.ask()
        seen = self.get('vicegamers/status').json()['application']
        self.assertEqual((seen['status'], seen['reason'], seen['question']['id'], seen['question']['text']),
                         ('needs_info', QUESTION['text'], question.pk, QUESTION['text']))
        self.assertNotIn(STAFF, str(seen))

        after = self.answer(question, '  The second\r\none\u0000 ').json()['application']
        self.assertEqual((after['status'], after['question'], after['reason']), ('in_review', None, ''))
        [told] = self.listed()[0]['questions']
        self.assertEqual((told['answer'], told['relayed_at']), ('The second\none', None))

        for changed in (True, False):
            response = self.bot(f'questions/{question.pk}/relayed/', {}).json()
            self.assertIs(response['changed'], changed)
            self.assertTrue(response['question']['relayed_at'])

    def test_asking_again_by_accident_counts_once_even_after_the_answer(self):
        question = self.ask()
        self.change(self.row, 'ask', QUESTION, changed=False)
        self.answer(question)
        self.change(self.row, 'ask', QUESTION, changed=False)
        self.assertEqual((self.row.status, self.row.questions.count()), ('in_review', 1))
        self.change(self.row, 'decide', DecisionTests.DENIED)
        self.change(self.row, 'ask', QUESTION, changed=False)
        self.conflict(self.row, 'ask', {**QUESTION, 'request_id': 'click-2'}, 'already_closed')

    def test_an_answer_goes_to_the_question_they_were_reading(self):
        first = self.ask()
        second = self.ask(request_id='click-2', text='And your timezone?')
        self.refused(self.answer(first), 409, 'question_changed')
        self.assertEqual(self.answer(second).status_code, 200)
        self.refused(self.answer(second), 409, 'question_changed')
        self.assertEqual([one.answer for one in self.row.questions.all()], ['', 'The second one'])
        self.assertEqual(self.bot(f'questions/{first.pk}/relayed/', {}).status_code, 409)

    def test_an_answer_needs_words_and_a_limit(self):
        question = self.ask()
        for text in ['', ' \u0000 ', 'x' * 1001]:
            self.refused(self.answer(question, text), 400, 'answer_needs_fixing')
        for body in [{}, [], {'question': question.pk}, {'question': 'x', 'answer': 'x'}]:
            self.assertEqual(self.post('vicegamers/answer', body).status_code, 400)
        self.assertEqual(self.answer(question, 'x' * 1000).status_code, 200)

    def test_only_the_applicant_can_answer_and_only_while_it_is_open(self):
        question = self.ask()
        body = {'question': question.pk, 'answer': 'Mine'}
        self.refused(self.post('vicegamers/answer', body, **self.headers(SOMEONE)), 409, 'question_changed')
        self.refused(self.post('vicecreators/answer', body), 409, 'question_changed')
        self.post('vicegamers/withdraw')
        self.refused(self.answer(question), 409, 'question_changed')
        self.assertIsNone(self.get('vicegamers/status').json()['application']['question'])

    def test_erasing_takes_the_questions_too(self):
        self.answer(self.ask())
        self.change(self.row, 'decide', DecisionTests.DENIED)
        self.row.erase()
        self.assertEqual(StaffQuestion.objects.count(), 0)


@skipUnless(connection.features.has_select_for_update, 'Needs a database that locks rows.')
class AtTheSameMomentTests(BotMixin, TransactionTestCase):
    """
    GitHub's checks run this on PostgreSQL. It empties the settings rows afterwards, so a
    second test here has to create them again first.
    """

    def race(self, *requests):
        ready, answers = threading.Barrier(len(requests)), [None] * len(requests)

        def send(index, path, body):
            try:
                ready.wait(5)
                answers[index] = self.bot(path, body, client=Client()).status_code
            finally:
                connection.close()

        threads = [threading.Thread(target=send, args=(i, *request)) for i, request in enumerate(requests)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        return answers

    def test_decisions_on_both_applications_never_block_each_other(self):
        approve = {'decision': 'approved', 'decided_by': STAFF}
        for number in range(15):
            person = str(int(PERSON) + number)
            one, two = application(discord_id=person), application('vicecreators', discord_id=person)
            codes = self.race((f'applications/{one.pk}/decide/', approve), (f'applications/{two.pk}/decide/', approve),
                              (f'applications/{one.pk}/waive/', {}))
            self.assertEqual(codes[2], 200)
            self.assertLessEqual(set(codes[:2]), {200, 409})
            self.assertGreaterEqual(codes[:2].count(200), 1)
            self.assertFalse(Application.objects.open().filter(discord_id=person).exists())
