"""
Turns what a browser sent into the answers an application keeps.

The server decides what was visible: it walks the questions in order, checks each
`show_if` against the answers accepted so far, and drops anything typed into a
question that was not on screen. The browser's own checks are a convenience only.
"""

import hashlib
import unicodedata
from functools import lru_cache
from zoneinfo import available_timezones

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from rest_framework import serializers

from .conditions import evaluate, is_empty

REQUIRED = 'This question needs an answer.'
INVALID = 'This answer is not valid.'

check_url = URLValidator(schemes=['http', 'https'])


@lru_cache(maxsize=1)
def timezone_names():
    return frozenset(available_timezones())


def clean_text(value):
    """
    Trim, use one kind of line break, and drop control characters and lone
    surrogates. PostgreSQL refuses both inside JSON, so they cannot be kept.
    """
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    kept = (c for c in value if c in '\n\t' or unicodedata.category(c) not in ('Cc', 'Cs'))
    return ''.join(kept).strip()


class CleanTextField(serializers.CharField):
    """Cleaned before it is checked, so text with nothing left counts as blank."""

    def run_validation(self, data=serializers.empty):
        return super().run_validation(clean_text(data) if isinstance(data, str) else data)


def clean_value(question, raw):
    """The value to store for one visible question. Raises ValidationError."""
    if question.type == 'checkbox':
        if raw is None:
            raw = False
        if not isinstance(raw, bool):
            raise ValidationError(INVALID)
        value = raw

    elif question.type == 'multi_select':
        if raw is None:
            raw = []
        choices = question.choice_values()
        if not isinstance(raw, list) or any(not isinstance(v, str) or v not in choices for v in raw):
            raise ValidationError(INVALID)
        # Stored in the question's own order, each choice once.
        value = [choice for choice in choices if choice in raw]

    else:
        if raw is None:
            raw = ''
        if not isinstance(raw, str):
            raise ValidationError(INVALID)
        value = clean_text(raw)
        if question.type in ('short_text', 'url', 'timezone'):
            value = ' '.join(value.split())
        if value:
            check_text(question, value)

    if question.required and is_empty(value):
        raise ValidationError(REQUIRED)
    return value


def check_text(question, value):
    if question.type in ('select', 'yes_no'):
        if value not in question.choice_values():
            raise ValidationError(INVALID)
        return
    if question.type == 'timezone':
        if value not in timezone_names():
            raise ValidationError(INVALID)
        return
    if len(value) > question.max_length:
        raise ValidationError(f'Keep this to {question.max_length} characters or fewer.')
    if question.type == 'url':
        try:
            check_url(value)
        except ValidationError:
            raise ValidationError('Enter a full web address, starting with https://.')


def clean_answers(questions, submitted):
    """
    Returns `(values, errors)`.

    `values` maps question key to stored value, for visible questions that were
    answered. `errors` maps question key to a message. Keep nothing if it is not empty.
    """
    if not isinstance(submitted, dict):
        raise ValidationError('Answers have to be an object of question key to answer.')

    values, errors = {}, {}
    for question in questions:
        if question.show_if and not evaluate(question.show_if, values):
            continue
        try:
            value = clean_value(question, submitted.get(question.key))
        except ValidationError as error:
            errors[question.key] = error.messages[0]
            continue
        if not is_empty(value):
            values[question.key] = value
    return values, errors


def form_version(questions):
    """
    Names the exact questions and wording on show. The page sends it back with the
    answers, so nobody's yes is stored against a question they never saw.
    """
    shown = ','.join(f'{question.key}:{question.version}' for question in questions)
    return hashlib.sha256(shown.encode()).hexdigest()[:16]


def snapshot(questions, values):
    """
    The list an Application stores. Each entry keeps the wording the applicant saw,
    so editing a question later never rewrites an old application.
    """
    entries = []
    for question in questions:
        if question.key not in values:
            continue
        value = values[question.key]
        entries.append({
            'key': question.key,
            'label': question.label,
            'type': question.type,
            'version': question.version,
            'value': value,
            'display': question.display_value(value),
        })
    return entries
