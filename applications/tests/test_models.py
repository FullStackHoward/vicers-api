import os
from importlib import import_module
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.forms import modelform_factory
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from applications.models import Application, ApplicationSettings, FlagRule, Question

PERSON = '100000000000000000'
SIGN_IN = {
    'APPLICATIONS_CLIENT_ID': '1',
    'APPLICATIONS_CLIENT_SECRET': 'not-a-real-secret',
    'APPLICATIONS_SIGNING_KEY': 'not-a-real-key',
    'APPLICATIONS_BOT_SECRET': 'not-a-real-bot-secret',
}
CHANNEL = '123456789012345678'


def application(community='vicegamers', status='submitted', **fields):
    if status not in ('submitted', 'in_review', 'needs_info'):
        fields.setdefault('closed_at', timezone.now())
    fields.setdefault('discord_id', PERSON)
    return Application.objects.create(community=community, status=status, **fields)


class SeedTests(TestCase):
    def test_everything_created_by_the_migration_is_valid(self):
        self.assertEqual(Question.objects.filter(community='vicegamers').count(), 16)
        self.assertEqual(Question.objects.filter(community='vicecreators').count(), 14)
        for row in [*ApplicationSettings.objects.all(), *Question.objects.all(), *FlagRule.objects.all()]:
            with self.subTest(row=str(row)):
                row.full_clean()

    def test_everything_starts_switched_off(self):
        self.assertEqual(ApplicationSettings.objects.count(), 2)
        for row in ApplicationSettings.objects.all():
            self.assertFalse(row.intake_open or row.reminders_on or row.kicks_on)
            self.assertIsNone(row.opened_at)

    def test_seeding_again_keeps_staff_edits(self):
        Question.objects.filter(community='vicegamers', key='consent').update(label='Edited')
        before = [Question.objects.count(), FlagRule.objects.count(), ApplicationSettings.objects.count()]
        import_module('applications.migrations.0002_starting_questions').seed(apps, None)
        self.assertEqual(
            [Question.objects.count(), FlagRule.objects.count(), ApplicationSettings.objects.count()], before)
        self.assertEqual(Question.objects.get(community='vicegamers', key='consent').label, 'Edited')


@mock.patch.dict(os.environ, SIGN_IN)
class SettingsTests(TestCase):
    def setUp(self):
        self.row = ApplicationSettings.for_community('vicegamers')
        ApplicationSettings.objects.filter(community='vicecreators').update(verified_role_id=CHANNEL)

    def errors(self):
        try:
            self.row.full_clean()
        except ValidationError as error:
            return set(error.message_dict)
        return set()

    def test_a_notice_is_tidied_and_kept_short(self):
        self.row.notice = '  One.\r\nTwo.\x00 \n'
        self.assertEqual(self.errors(), set())
        self.assertEqual(self.row.notice, 'One.\nTwo.')
        self.row.notice = ' \r\n '
        self.assertEqual(self.errors(), set())
        self.assertEqual(self.row.notice, '')
        self.row.notice = 'a' * 501
        self.assertIn('notice', self.admin_form().errors)
        self.row.notice = 'a' * 500
        self.assertNotIn('notice', self.admin_form().errors)

    def admin_form(self):
        return modelform_factory(ApplicationSettings, fields=['notice'])({'notice': self.row.notice}, instance=self.row)

    def fill(self):
        self.row.discord_url = 'https://example.com/'
        self.row.apply_channel_id = self.row.verified_role_id = CHANNEL

    def test_switches_need_their_settings_first(self):
        self.row.intake_open = self.row.reminders_on = self.row.kicks_on = True
        self.assertEqual(self.errors(), {'intake_open', 'reminders_on'})
        self.fill()
        self.assertEqual(self.errors(), set())

    def test_intake_needs_sign_in_and_the_bot_on_the_server(self):
        self.fill()
        self.row.intake_open = True
        self.assertEqual(self.errors(), set())
        for name in ('APPLICATIONS_CLIENT_SECRET', 'APPLICATIONS_BOT_SECRET'):
            with mock.patch.dict(os.environ, {name: ' '}):
                self.assertEqual(self.errors(), {'intake_open'}, name)

    def test_intake_needs_both_communities_verified_roles(self):
        self.fill()
        self.row.intake_open = True
        self.row.verified_role_id = ''
        self.assertEqual(self.errors(), {'intake_open'})
        self.row.verified_role_id = CHANNEL
        ApplicationSettings.objects.filter(community='vicecreators').update(verified_role_id='')
        self.assertEqual(self.errors(), {'intake_open'})

    def test_verified_role_stays_while_the_other_community_is_open(self):
        ApplicationSettings.objects.filter(community='vicecreators').update(intake_open=True)
        self.assertEqual(self.errors(), {'verified_role_id'})

    def test_staff_roles_are_a_list_of_ids(self):
        for text in ['mods', f'{CHANNEL} {PERSON}', f'{CHANNEL},', '123']:
            self.row.staff_role_ids = text
            self.assertEqual(self.errors(), {'staff_role_ids'}, text)
        self.row.staff_role_ids = f'{CHANNEL}, {PERSON}'
        self.assertEqual(self.errors(), set())
        self.assertEqual(self.row.accepted_roles, {CHANNEL, PERSON})

    def test_kicks_need_reminders_and_open_applications(self):
        self.fill()
        self.row.kicks_on = True
        self.assertEqual(self.errors(), {'kicks_on'})
        self.row.reminders_on = self.row.intake_open = True
        self.assertEqual(self.errors(), set())
        self.row.intake_open = False
        self.assertEqual(self.errors(), {'reminders_on'})

    def test_intake_needs_questions(self):
        self.fill()
        self.row.intake_open = True
        Question.objects.filter(community='vicegamers').update(active=False)
        self.assertEqual(self.errors(), {'intake_open'})

    def test_removal_comes_after_the_reminder(self):
        self.row.reminder_hours = self.row.kick_hours = 24
        self.assertEqual(self.errors(), {'kick_hours'})

    def test_links_must_be_https(self):
        self.row.discord_url = 'http://example.com'
        self.assertEqual(self.errors(), {'discord_url'})

    def test_reopening_restarts_the_clock_and_saving_does_not(self):
        self.row.intake_open = True
        self.row.save(update_fields=['intake_open'])
        self.row.refresh_from_db()
        first = self.row.opened_at
        self.assertIsNotNone(first)
        self.row.save()
        self.assertEqual(self.row.opened_at, first)
        self.row.intake_open = False
        self.row.save()
        self.assertEqual(self.row.opened_at, first)
        self.row.intake_open = True
        self.row.save()
        self.row.refresh_from_db()
        self.assertGreater(self.row.opened_at, first)

    def test_an_overlapping_save_keeps_the_opening_time(self):
        stale = ApplicationSettings.objects.get(pk=self.row.pk)
        self.row.intake_open = True
        self.row.save()
        stale.intake_open = True
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(stale.opened_at, self.row.opened_at)


class QuestionTests(TestCase):
    def get(self, key, community='vicegamers'):
        return Question.objects.get(community=community, key=key)

    def refuse(self, row, text):
        with self.assertRaises(ValidationError) as caught:
            row.full_clean()
        self.assertIn(text, ' '.join(caught.exception.messages))

    def test_version_moves_only_when_the_content_does(self):
        question = self.get('platforms')
        question.save()
        question.order = 21
        question.save()
        self.assertEqual(question.version, 1)
        question.label = 'Where do you usually play?'
        question.save(update_fields=['label'])
        question.refresh_from_db()
        self.assertEqual(question.version, 2)

    def test_changes_that_would_break_a_condition_are_refused(self):
        question = self.get('platforms')
        question.active = False
        self.refuse(question, 'Question "xbox_gamertag" would break')

        question = self.get('platforms')
        question.options = [o for o in question.options if o['value'] != 'xbox']
        self.refuse(question, 'Question "xbox_gamertag" would break')

        question = self.get('platforms')
        question.order = 500
        self.refuse(question, 'Question "xbox_gamertag" would break')

        question = self.get('age_ok')
        question.active = False
        self.refuse(question, 'Flag rule "under_25" would break')

    def test_question_cannot_depend_on_itself_or_a_later_one(self):
        for other in ['platforms', 'consent']:
            question = self.get('platforms')
            question.show_if = {'question': other, 'op': 'not_empty'}
            self.refuse(question, 'comes earlier')

    def test_conditions_stay_inside_one_community(self):
        rule = FlagRule(community='vicegamers', key='x', text='x', condition={'question': 'makes', 'op': 'is_empty'})
        self.refuse(rule, 'no active question')

    def test_key_cannot_change(self):
        question = self.get('consent')
        question.key = 'agreed'
        self.refuse(question, 'cannot be changed')

    def test_bad_options(self):
        for options in [[], 'x', ['a'], [{'value': 'a'}], [{'value': 'a', 'label': ''}],
                        [{'value': 'a', 'label': 'A'}, {'value': 'a', 'label': 'B'}],
                        [{'value': 'a ', 'label': 'A'}], [{'value': 'a', 'label': 'A\x00'}]]:
            with self.subTest(options=options):
                question = self.get('voice_chat')
                question.options = options
                with self.assertRaises(ValidationError):
                    question.full_clean()


class ApplicationTests(TestCase):
    def test_one_open_application_per_community(self):
        application()
        application('vicecreators')
        with self.assertRaises(IntegrityError), transaction.atomic():
            application(status='needs_info')
        application(status='denied')
        application(status='denied')

    def test_open_means_not_closed(self):
        for status, closed_at in [('submitted', timezone.now()), ('denied', None)]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                Application.objects.create(community='vicegamers', discord_id=PERSON, status=status, closed_at=closed_at)

    def test_never_deleted(self):
        row = application()
        for delete in [row.delete, Application.objects.all().delete, Application.objects.filter(pk=row.pk).delete]:
            with self.assertRaises(RuntimeError):
                delete()
        self.assertEqual(Application.objects.count(), 1)

    def test_never_joined(self):
        waiting = application()
        application('vicecreators', joined_at=timezone.now())
        application(status='withdrawn')
        self.assertEqual(list(Application.objects.never_joined()), [waiting])

    def test_erase_keeps_only_the_outcome(self):
        row = application(
            status='denied', discord_username='someone', answers=[{'key': 'a'}], flags=[{'key': 'b'}],
            staff_flags=[{'key': 'c'}], first_touch={'source': 'chatgpt.com'}, decision_reason='reason', staff_note='note', vote_snapshot={'yes': 1},
            decided_by=CHANNEL,
        )
        closed_at = row.closed_at
        row.erase()
        row.refresh_from_db()
        self.assertEqual((row.discord_id, row.status, row.closed_at), (PERSON, 'denied', closed_at))
        self.assertEqual((row.answers, row.flags, row.staff_flags, row.vote_snapshot), ([], [], [], None))
        self.assertEqual((row.discord_username, row.decision_reason, row.staff_note), ('', '', ''))
        self.assertEqual(row.first_touch, {})
        self.assertIsNotNone(row.erased_at)

    def test_erase_does_not_undo_a_newer_decision(self):
        stale = application(status='denied', answers=[{'key': 'a'}])
        Application.objects.filter(pk=stale.pk).update(status='approved')
        stale.erase()
        stale.refresh_from_db()
        self.assertEqual((stale.status, stale.answers), ('approved', []))

    def test_open_application_cannot_be_erased(self):
        with self.assertRaises(ValueError):
            application(answers=[{'key': 'a'}]).erase()


class AdminTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser('owner', password='test-only')
        self.client.force_login(self.user)

    def url(self, model, page, *args):
        return reverse(f'admin:applications_{model}_{page}', args=args)

    def test_every_page_opens(self):
        row = application(answers=[{'key': 'a', 'label': '<b>Q</b>', 'display': '<script>x</script>'}],
                          flags=[{'severity': 'alert', 'text': '<i>flag</i>'}])
        for model, pk in [('application', row.pk), ('question', Question.objects.first().pk),
                          ('flagrule', FlagRule.objects.first().pk),
                          ('applicationsettings', ApplicationSettings.objects.first().pk)]:
            with self.subTest(model=model):
                self.assertEqual(self.client.get(self.url(model, 'changelist')).status_code, 200)
                self.assertEqual(self.client.get(self.url(model, 'change', pk)).status_code, 200)
        row.questions.create(request_id='a', text='<u>Why?</u>', asked_by=PERSON)
        page = self.client.get(self.url('application', 'change', row.pk)).content.decode()
        self.assertIn('&lt;u&gt;Why?', page)
        self.assertIn('&lt;script&gt;x', page)
        self.assertNotIn('<script>x', page)

    def test_applications_cannot_be_changed_or_deleted(self):
        row = application()
        self.assertEqual(self.client.post(self.url('application', 'change', row.pk), {'status': 'approved'}).status_code, 403)
        self.assertEqual(self.client.post(self.url('application', 'delete', row.pk), {'post': 'yes'}).status_code, 403)
        self.client.post(self.url('application', 'changelist'), {'action': 'delete_selected', '_selected_action': [row.pk], 'post': 'yes'})
        row.refresh_from_db()
        self.assertEqual(row.status, 'submitted')

    def test_erase_action_skips_open_ones_and_logs_no_username(self):
        closed = application(status='denied', discord_username='someone', answers=[{'key': 'a'}])
        waiting = application(discord_username='someone', answers=[{'key': 'a'}])
        self.client.post(self.url('application', 'changelist'),
                         {'action': 'erase_answers', '_selected_action': [closed.pk, waiting.pk]})
        closed.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual((closed.answers, waiting.answers), ([], [{'key': 'a'}]))
        entry = LogEntry.objects.get()
        self.assertNotIn('someone', entry.object_repr + entry.change_message)

    def test_someone_who_never_joined_can_be_closed_then_erased(self):
        absent = application(answers=[{'key': 'a'}])
        present = application('vicecreators', joined_at=timezone.now(), answers=[{'key': 'a'}])
        for action in ['close_never_joined', 'erase_answers']:
            self.client.post(self.url('application', 'changelist'),
                             {'action': action, '_selected_action': [absent.pk, present.pk]})
        absent.refresh_from_db()
        present.refresh_from_db()
        self.assertEqual((absent.status, absent.answers), ('withdrawn', []))
        self.assertIsNotNone(absent.closed_at)
        self.assertEqual((present.status, present.answers), ('submitted', [{'key': 'a'}]))

    def test_someone_closed_for_never_joining_is_told_why(self):
        row = application()
        self.client.post(self.url('application', 'changelist'),
                         {'action': 'close_never_joined', '_selected_action': [row.pk]})
        row.refresh_from_db()
        self.assertIn('had not joined', row.decision_reason)

    def test_view_only_staff_cannot_erase(self):
        from django.contrib.auth.models import Permission
        viewer = get_user_model().objects.create_user('viewer', password='test-only', is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename='view_application'))
        self.client.force_login(viewer)
        row = application(status='denied', answers=[{'key': 'a'}])
        self.client.post(self.url('application', 'changelist'), {'action': 'erase_answers', '_selected_action': [row.pk]})
        row.refresh_from_db()
        self.assertEqual(row.answers, [{'key': 'a'}])

    def test_question_can_be_edited_through_the_form(self):
        question = Question.objects.get(community='vicegamers', key='xbox_gamertag')
        form = self.client.get(self.url('question', 'change', question.pk)).context['adminform'].form
        data = {name: form[name].value() for name in form.fields}
        data = {name: value for name, value in data.items() if value not in (None, False)}
        response = self.client.post(self.url('question', 'change', question.pk), {**data, 'label': 'Your gamertag'})
        self.assertEqual(response.status_code, 302)
        question.refresh_from_db()
        self.assertEqual((question.label, question.version), ('Your gamertag', 2))
        self.assertEqual(question.show_if, {'question': 'platforms', 'op': 'contains', 'value': 'xbox'})

    def test_settings_rows_cannot_be_added_or_deleted(self):
        row = ApplicationSettings.objects.first()
        self.assertEqual(self.client.get(self.url('applicationsettings', 'add')).status_code, 403)
        self.assertEqual(self.client.post(self.url('applicationsettings', 'delete', row.pk), {'post': 'yes'}).status_code, 403)


class AfterTheLiveTestTests(TestCase):
    """Migration 0008: no rules link or rules promise, and the new "How did you find us?"."""

    def test_how_did_you_find_us_has_the_new_choices_in_both_communities(self):
        from applications.models import Question
        for community in ('vicegamers', 'vicecreators'):
            question = Question.objects.get(community=community, key='found_us')
            self.assertEqual([option['label'] for option in question.options], [
                'Current Member', 'Social Media', 'Reddit', 'Discord List Site', 'Online Search',
                'A.I. Suggestion', 'Other',
            ])
            self.assertGreater(question.version, 1, 'an open form asks the applicant to look again')
            # "Which member referred you?" still follows "Current Member".
            referred = Question.objects.get(community=community, key='referred_by')
            self.assertEqual(referred.show_if, {'question': 'found_us', 'op': 'equals', 'value': 'member'})
            self.assertIn('member', [option['value'] for option in question.options])

    def test_the_forms_still_check_out(self):
        from applications.models import FlagRule, Question, check_form
        for community in ('vicegamers', 'vicecreators'):
            questions = list(Question.objects.filter(community=community))
            rules = FlagRule.objects.filter(community=community, active=True)
            for question in questions:
                check_form(questions, rules, checking=question)

    def test_the_consent_box_no_longer_mentions_rules(self):
        from applications.models import Question
        for question in Question.objects.filter(key='consent'):
            self.assertEqual(question.label, 'I understand my answers are visible to current members and kept on file.')
            self.assertGreater(question.version, 1)

    def test_there_is_no_rules_link(self):
        self.assertFalse(hasattr(ApplicationSettings, 'rules_url'))
