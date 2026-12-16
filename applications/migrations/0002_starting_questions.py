"""
The settings row, first questions and flag rules for each community. From here on they
are edited in Django admin. Everything starts switched off.
"""

from django.db import migrations


def choices(**labels):
    return [{'value': value, 'label': label} for value, label in labels.items()]


def has(question, value):
    return {'question': question, 'op': 'contains', 'value': value}


def equals(question, value):
    return {'question': question, 'op': 'equals', 'value': value}


CONSENT = 'I understand my answers are visible to current members and kept on file, and I have read the rules.'
AGE_FLAG = ('under_25', equals('age_ok', 'no'), 'Applicant says they are under 25.', 'alert')
SHORT_ANSWER_FLAG = ('short_answer', {'question': 'hoping_for', 'op': 'shorter_than', 'value': 20},
                     'Very short answer about what they are hoping to find.', 'info')

GAMERS_QUESTIONS = [
    dict(key='hoping_for', type='long_text', required=True, max_length=600,
         label='What are you hoping to find in a community like Vice Gamers?'),
    dict(key='platforms', type='multi_select', required=True, label='Where do you play?',
         options=choices(xbox='Xbox', playstation='PlayStation', steam='PC (Steam)', pc_other='PC (other)',
                         switch='Nintendo Switch', mobile='Mobile', other='Other')),
    dict(key='xbox_gamertag', type='short_text', required=True, label='Xbox gamertag', max_length=30,
         show_if=has('platforms', 'xbox'), tag_check='xbox_gamertag'),
    dict(key='psn_id', type='short_text', required=True, label='PSN ID', max_length=30,
         show_if=has('platforms', 'playstation'), tag_check='psn_id'),
    dict(key='steam_profile', type='short_text', label='Steam profile name or URL', max_length=200,
         show_if=has('platforms', 'steam'), tag_check='steam'),
    dict(key='switch_code', type='short_text', label='Switch friend code or username', max_length=50,
         show_if=has('platforms', 'switch')),
    dict(key='other_platform', type='short_text', required=True, label='Which other platform?',
         show_if=has('platforms', 'other')),
    dict(key='playing_now', type='short_text', required=True, max_length=200,
         label='What are you playing most right now?'),
    dict(key='timezone', type='timezone', required=True, label='What is your timezone?'),
    dict(key='usually_online', type='multi_select', required=True, label='When are you usually online?',
         options=choices(weekday_evenings='Weekday evenings', weekend_days='Weekend days',
                         late_nights='Late nights', varies='It varies')),
    dict(key='voice_chat', type='select', label='Do you use voice chat?',
         options=choices(yes='Yes', sometimes='Sometimes', no='No')),
    dict(key='age_ok', type='yes_no', required=True, label='Are you 25 or older?'),
    dict(key='found_us', type='select', required=True, label='How did you find us?',
         options=choices(member='A member', notch64='Notch64 content', gta='A Rockstar or GTA community',
                         search='Search', other='Other')),
    dict(key='referred_by', type='short_text', required=True, label='Which member referred you?',
         show_if=equals('found_us', 'member')),
    dict(key='about_you', type='long_text', max_length=300,
         label='Tell us one thing about you outside of gaming.'),
    dict(key='consent', type='checkbox', required=True, label=CONSENT),
]

CREATORS_QUESTIONS = [
    dict(key='hoping_for', type='long_text', required=True, max_length=600,
         label='What are you hoping to find in Vice Creators?'),
    dict(key='makes', type='multi_select', required=True, label='What do you make?',
         options=choices(music='Music production', design='Graphic or web design',
                         animation='Animation or motion', video='Video', other='Other')),
    dict(key='music_tools', type='short_text', label='Which DAW or tools do you use?',
         show_if=has('makes', 'music')),
    dict(key='design_tools', type='short_text', label='Which design or motion tools do you use?',
         show_if={'any': [has('makes', 'design'), has('makes', 'animation')]}),
    dict(key='makes_other', type='short_text', required=True, label='What else do you make?',
         show_if=has('makes', 'other')),
    dict(key='work_link', type='url', label='Link to something you have made', max_length=300),
    dict(key='starting_out', type='checkbox', label='I am just starting out.',
         show_if={'question': 'work_link', 'op': 'is_empty'}),
    dict(key='looking_for', type='multi_select', required=True, label='What are you looking for?',
         options=choices(feedback='Feedback', collaborators='Collaborators', learning='Learning',
                         sharing='Sharing work', hanging_out='Hanging out')),
    dict(key='timezone', type='timezone', required=True, label='What is your timezone?'),
    dict(key='age_ok', type='yes_no', required=True, label='Are you 25 or older?'),
    dict(key='found_us', type='select', required=True, label='How did you find us?',
         options=choices(member='A member', notch64='Notch64 content', pixelwave='Pixelwave music',
                         gta='A Rockstar or GTA community', search='Search', other='Other')),
    dict(key='referred_by', type='short_text', required=True, label='Which member referred you?',
         show_if=equals('found_us', 'member')),
    dict(key='about_you', type='long_text', max_length=300,
         label='Tell us one thing about you outside of making things.'),
    dict(key='consent', type='checkbox', required=True, label=CONSENT),
]

COMMUNITIES = [
    ('vicegamers', 'https://vicegamers.com/apply/', GAMERS_QUESTIONS, [AGE_FLAG, SHORT_ANSWER_FLAG]),
    ('vicecreators', 'https://vicecreators.com/apply/', CREATORS_QUESTIONS, [
        AGE_FLAG,
        SHORT_ANSWER_FLAG,
        ('no_work_link', {'all': [{'question': 'work_link', 'op': 'is_empty'},
                                  {'question': 'starting_out', 'op': 'is_empty'}]},
         'No work link.', 'info'),
        ('beginner', equals('starting_out', True), 'Beginner.', 'info'),
    ]),
]


def seed(apps, schema_editor):
    Settings = apps.get_model('applications', 'ApplicationSettings')
    Question = apps.get_model('applications', 'Question')
    FlagRule = apps.get_model('applications', 'FlagRule')

    for community, apply_url, questions, rules in COMMUNITIES:
        Settings.objects.get_or_create(community=community, defaults={'apply_url': apply_url})
        for position, question in enumerate(questions, start=1):
            Question.objects.get_or_create(
                community=community, key=question['key'], defaults={'order': position * 10, **question})
        for key, condition, text, severity in rules:
            FlagRule.objects.get_or_create(
                community=community, key=key, defaults={'condition': condition, 'text': text, 'severity': severity})


class Migration(migrations.Migration):

    dependencies = [('applications', '0001_initial')]

    # Going back keeps the rows, which staff may have edited. Undoing 0001 drops the tables.
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
