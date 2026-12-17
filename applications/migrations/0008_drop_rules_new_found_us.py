"""
After the live test on Dec 17, 2026 (Howard):

- No rules page: Discord makes everyone read and accept the server's rules before they
  can take part, so the rules link is gone, and so is "I have read the rules" in the
  consent box.
- New choices for "How did you find us?" in both communities. "member" and "search"
  keep their values, so "Which member referred you?" still follows "Current Member".

Each changed question's version goes up, as saving it in admin would do, so a form
already open asks the applicant to look again instead of storing an answer to wording
they never saw. Applications already sent keep the wording they were sent with.
"""

from django.db import migrations
from django.db.models import F

FOUND_US = [
    {'value': 'member', 'label': 'Current Member'},
    {'value': 'social', 'label': 'Social Media'},
    {'value': 'reddit', 'label': 'Reddit'},
    {'value': 'discord_list', 'label': 'Discord List Site'},
    {'value': 'search', 'label': 'Online Search'},
    {'value': 'ai', 'label': 'A.I. Suggestion'},
    {'value': 'other', 'label': 'Other'},
]
RULES_CLAUSES = (', and I have read the rules', ' and I have read the rules')


def without_rules(label):
    for clause in RULES_CLAUSES:
        label = label.replace(clause, '')
    return label


def forwards(apps, schema_editor):
    Question = apps.get_model('applications', 'Question')
    for question in Question.objects.filter(key='found_us'):
        if question.options != FOUND_US:
            Question.objects.filter(pk=question.pk).update(options=FOUND_US, version=F('version') + 1)
    for question in Question.objects.filter(type='checkbox'):
        label = without_rules(question.label)
        if label != question.label:
            Question.objects.filter(pk=question.pk).update(label=label, version=F('version') + 1)


class Migration(migrations.Migration):

    dependencies = [
        ('applications', '0007_settings_hours_help'),
    ]

    operations = [
        migrations.RemoveField(model_name='applicationsettings', name='rules_url'),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
