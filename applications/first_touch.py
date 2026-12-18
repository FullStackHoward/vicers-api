"""
Where an applicant first came from, as the few short labels the website kept.

Both sites run js/first-touch.js, which notes the referring host and the utm labels of
someone's first visit. They are only for counting where people come from, so anything
unexpected is dropped and never stops an application. Anyone can send anything here:
the labels are a hint, not evidence.
"""

import re

KEYS = ('source', 'medium', 'campaign', 'referrer')
MAX_LENGTH = 60

NOT_A_LABEL = re.compile(r'[^a-z0-9._ -]')


def clean_first_touch(raw):
    """Only the known labels, in the characters the website uses, without the empty ones."""
    if not isinstance(raw, dict):
        return {}
    labels = {key: _label(raw.get(key)) for key in KEYS}
    return {key: label for key, label in labels.items() if label}


def _label(value):
    # An email address is not a label, so it is dropped whole.
    if not isinstance(value, str) or '@' in value:
        return ''
    return NOT_A_LABEL.sub('', value.strip().lower())[:MAX_LENGTH].strip()
