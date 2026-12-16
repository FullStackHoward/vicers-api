"""Conditions, answers and flags, run against the questions the migration creates."""

from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from applications.answers import clean_answers, snapshot
from applications.conditions import evaluate, problems
from applications.flags import discord_created_at, flags_for
from applications.models import Application, ApplicationSettings, FlagRule, Question

OLD_ACCOUNT = '100000000000000000'  # made in 2015

GAMER = {
    'hoping_for': 'Relaxed games with grown-ups after work.',
    'platforms': ['xbox'],
    'xbox_gamertag': 'Example Tag',
    'playing_now': 'Fortnite',
    'timezone': 'America/New_York',
    'usually_online': ['weekday_evenings'],
    'age_ok': 'yes',
    'found_us': 'search',
    'consent': True,
}
CREATOR = {
    'hoping_for': 'Honest feedback on my animation work.',
    'makes': ['animation'],
    'looking_for': ['feedback'],
    'timezone': 'Europe/London',
    'age_ok': 'yes',
    'found_us': 'pixelwave',
    'consent': True,
}


def questions(community='vicegamers'):
    return list(Question.objects.filter(community=community, active=True))


def clean(answers, community='vicegamers'):
    return clean_answers(questions(community), answers)


def without(answers, *keys):
    return {key: value for key, value in answers.items() if key not in keys}


class EvaluateTests(SimpleTestCase):
    def check(self, op, value, answer, expected):
        with self.subTest(op=op, value=value, answer=answer):
            answers = {} if answer is None else {'q': answer}
            self.assertIs(evaluate({'question': 'q', 'op': op, 'value': value}, answers), expected)

    def test_operators(self):
        self.check('equals', 'a', 'a', True)
        self.check('equals', 'a', 'b', False)
        self.check('equals', 'a', None, False)
        self.check('not_equals', 'a', 'b', True)
        self.check('not_equals', 'a', None, True)
        self.check('in', ['a', 'b'], 'b', True)
        self.check('in', ['a', 'b'], None, False)
        self.check('contains', 'a', ['a', 'b'], True)
        self.check('contains', 'c', ['a', 'b'], False)
        self.check('contains', 'a', None, False)
        self.check('shorter_than', 5, 'four', True)
        self.check('shorter_than', 4, 'four', False)
        self.check('shorter_than', 5, None, False)

    def test_unticked_and_missing_checkboxes_are_the_same(self):
        for answer in (None, False):
            self.check('equals', False, answer, True)
            self.check('equals', True, answer, False)
            self.check('not_equals', False, answer, False)
            self.check('not_equals', True, answer, True)
            self.check('is_empty', None, answer, True)
        self.check('equals', False, True, False)

    def test_no_is_an_answer(self):
        self.check('is_empty', None, 'no', False)
        self.check('not_empty', None, 'no', True)

    def test_groups_nest(self):
        yes, no = {'question': 'q', 'op': 'not_empty'}, {'question': 'q', 'op': 'is_empty'}
        self.assertTrue(evaluate({'any': [no, {'all': [yes, yes]}]}, {'q': 'x'}))
        self.assertFalse(evaluate({'all': [yes, {'any': [no, no]}]}, {'q': 'x'}))


class ProblemTests(TestCase):
    def test_bad_conditions_are_explained(self):
        known = {q.key: q for q in questions()}
        for bad in [
            None, [], 'x', {}, {'any': []}, {'any': 'x'}, {'any': [{}]},
            {'all': [{'question': 'platforms', 'op': 'not_empty'}], 'op': 'x'},
            {'question': 'platforms'}, {'question': ['platforms'], 'op': 'is_empty'},
            {'question': 'nope', 'op': 'is_empty'}, {'question': 'platforms', 'op': 'matches', 'value': 'x'},
            {'question': 'platforms', 'op': 'contains'}, {'question': 'platforms', 'op': 'contains', 'value': 'atari'},
            {'question': 'platforms', 'op': 'contains', 'value': ['xbox']},
            {'question': 'platforms', 'op': 'equals', 'value': 'xbox'},
            {'question': 'platforms', 'op': 'is_empty', 'value': 'xbox'},
            {'question': 'found_us', 'op': 'in', 'value': 'member'}, {'question': 'found_us', 'op': 'in', 'value': []},
            {'question': 'age_ok', 'op': 'equals', 'value': False}, {'question': 'consent', 'op': 'equals', 'value': 'yes'},
            {'question': 'hoping_for', 'op': 'shorter_than', 'value': True},
            {'question': 'hoping_for', 'op': 'shorter_than', 'value': '20'},
        ]:
            with self.subTest(bad=bad):
                self.assertTrue(problems(bad, known))


class CleanAnswersTests(TestCase):
    def test_a_complete_application_passes(self):
        for community, answers in [('vicegamers', GAMER), ('vicecreators', CREATOR)]:
            with self.subTest(community=community):
                values, errors = clean(answers, community)
                self.assertEqual(errors, {})
                self.assertEqual(values, answers)

    def test_hidden_answers_are_dropped(self):
        values, errors = clean({**GAMER, 'psn_id': 'sneaky', 'referred_by': 'sneaky', 'made_up': 'x'})
        self.assertEqual(errors, {})
        self.assertEqual(values, GAMER)

    def test_required_question_that_is_showing_must_be_answered(self):
        self.assertEqual(list(clean(without(GAMER, 'xbox_gamertag'))[1]), ['xbox_gamertag'])
        self.assertEqual(list(clean({**GAMER, 'hoping_for': ' \n '})[1]), ['hoping_for'])
        self.assertEqual(list(clean({**GAMER, 'platforms': []})[1]), ['platforms', ])
        self.assertEqual(list(clean({**GAMER, 'consent': False})[1]), ['consent'])

    def test_wrong_kinds_of_answer_are_refused(self):
        for key, bad in [
            ('platforms', 'xbox'), ('platforms', ['atari']), ('platforms', [['xbox']]), ('platforms', {'xbox': 1}),
            ('hoping_for', ['x']), ('hoping_for', 5), ('hoping_for', 'x' * 601), ('consent', 'true'), ('consent', 1),
            ('age_ok', 'maybe'), ('age_ok', True), ('found_us', 'Member'), ('timezone', 'Mars/Olympus'),
            ('timezone', '../../etc/passwd'),
        ]:
            with self.subTest(key=key, bad=bad):
                self.assertIn(key, clean({**GAMER, key: bad})[1])
        for bad in [None, [], 'x']:
            with self.assertRaises(ValidationError):
                clean(bad)

    def test_links(self):
        for bad in ['javascript:alert(1)', 'ftp://example.com/x', 'example.com', 'https://']:
            with self.subTest(bad=bad):
                self.assertIn('work_link', clean({**CREATOR, 'work_link': bad}, 'vicecreators')[1])
        values, errors = clean({**CREATOR, 'work_link': ' https://example.com/a '}, 'vicecreators')
        self.assertEqual((values['work_link'], errors), ('https://example.com/a', {}))

    def test_text_is_tidied_and_safe_for_postgres(self):
        values, _ = clean({**GAMER, 'hoping_for': '  one\r\ntwo\x00\ud800 \U0001F600  ', 'playing_now': 'a\nb'})
        self.assertEqual(values['hoping_for'], 'one\ntwo \U0001F600')
        self.assertEqual(values['playing_now'], 'a b')

    def test_repeated_choices_are_kept_once_in_form_order(self):
        values, _ = clean({**GAMER, 'platforms': ['mobile', 'xbox', 'mobile']})
        self.assertEqual(values['platforms'], ['xbox', 'mobile'])

    def test_snapshot_keeps_the_wording_the_applicant_saw(self):
        entries = snapshot(questions(), GAMER)
        self.assertEqual([e['key'] for e in entries], list(GAMER))
        platforms = entries[1]
        self.assertEqual((platforms['label'], platforms['display']), ('Where do you play?', 'Xbox'))
        self.assertEqual(entries[-1]['display'], 'Yes')


class FlagTests(TestCase):
    def keys(self, values, community='vicegamers', discord_id=OLD_ACCOUNT, **kwargs):
        flags, staff_flags = flags_for(community, discord_id, values, **kwargs)
        return [f['key'] for f in flags], [f['key'] for f in staff_flags]

    def deny(self, community, days_ago=1):
        when = timezone.now() - timedelta(days=days_ago)
        Application.objects.create(community=community, discord_id=OLD_ACCOUNT, status='denied', closed_at=when)

    def test_ordinary_applicants_have_no_flags(self):
        self.assertEqual(self.keys(GAMER), ([], []))

    def test_under_25_still_goes_through_with_a_red_flag(self):
        for community, answers in [('vicegamers', GAMER), ('vicecreators', {**CREATOR, 'starting_out': True})]:
            values, errors = clean({**answers, 'age_ok': 'no'}, community)
            self.assertEqual(errors, {})
            flags, _ = flags_for(community, OLD_ACCOUNT, values)
            self.assertEqual((flags[0]['key'], flags[0]['severity']), ('under_25', 'alert'))

    def test_creator_work_link_and_beginner(self):
        self.assertEqual(self.keys(CREATOR, 'vicecreators')[0], ['no_work_link'])
        self.assertEqual(self.keys({**CREATOR, 'starting_out': True}, 'vicecreators')[0], ['beginner'])
        self.assertEqual(self.keys({**CREATOR, 'work_link': 'https://example.com'}, 'vicecreators')[0], [])

    def test_short_answer(self):
        self.assertEqual(self.keys({**GAMER, 'hoping_for': 'friends'})[0], ['short_answer'])

    def test_inactive_rule_is_ignored(self):
        FlagRule.objects.update(active=False)
        self.assertEqual(self.keys({**GAMER, 'age_ok': 'no'})[0], [])

    def test_account_age(self):
        # The example from Discord's own documentation.
        self.assertEqual(discord_created_at('175928847299117063'),
                         datetime(2016, 4, 30, 11, 18, 25, 796000, tzinfo=dt_timezone.utc))
        made = discord_created_at(OLD_ACCOUNT)
        self.assertEqual(self.keys(GAMER, now=made + timedelta(days=29, hours=23))[0], ['account_age'])
        self.assertEqual(self.keys(GAMER, now=made + timedelta(days=30))[0], [])
        ApplicationSettings.objects.update(account_age_flag_days=0)
        self.assertEqual(self.keys(GAMER, now=made)[0], [])

    def test_earlier_denial_here_is_public_and_elsewhere_is_staff_only(self):
        self.deny('vicegamers', days_ago=40)
        self.deny('vicegamers')
        flags, staff_flags = flags_for('vicegamers', OLD_ACCOUNT, GAMER)
        self.assertIn('Denied here 2 times', flags[0]['text'])
        self.assertEqual(staff_flags, [])

        flags, staff_flags = flags_for('vicecreators', OLD_ACCOUNT, {**CREATOR, 'starting_out': True})
        self.assertNotIn('denied', str(flags).lower())
        self.assertIn('Denied in Vice Gamers 2 times', staff_flags[0]['text'])
