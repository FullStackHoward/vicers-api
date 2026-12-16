"""
The small condition language shared by `Question.show_if` and `FlagRule.condition`.

    {"question": "platforms", "op": "contains", "value": "xbox"}
    {"any": [condition, ...]}      at least one holds
    {"all": [condition, ...]}      every one holds

The website evaluates the same JSON to show and hide questions, so a change here is
a change to the form component too. Answers are the plain values `answers.py` stores:
text as a string, select and yes_no as a string, multi_select as a list of strings,
checkbox as a boolean. A question that was hidden or skipped has no answer.
"""

TEXT_TYPES = ('short_text', 'long_text', 'url', 'timezone')

# Which question types each operator makes sense for. None means any type.
OPERATORS = {
    'equals': ('select', 'yes_no', 'checkbox'),
    'not_equals': ('select', 'yes_no', 'checkbox'),
    'in': ('select',),
    'contains': ('multi_select',),
    'shorter_than': TEXT_TYPES,
    'is_empty': None,
    'not_empty': None,
}
VALUELESS = ('is_empty', 'not_empty')


def is_empty(value):
    """An unticked checkbox counts as empty. A yes/no answer of "no" does not."""
    return value is None or value is False or value == '' or value == []


def evaluate(condition, answers):
    """Whether `condition` holds for `answers`, a dict of question key to value."""
    if 'any' in condition:
        return any(evaluate(part, answers) for part in condition['any'])
    if 'all' in condition:
        return all(evaluate(part, answers) for part in condition['all'])

    answer = answers.get(condition['question'])
    op = condition['op']
    expected = condition.get('value')

    if op == 'is_empty':
        return is_empty(answer)
    if op == 'not_empty':
        return not is_empty(answer)
    if op == 'equals':
        # An unticked checkbox and a missing one mean the same thing.
        return is_empty(answer) if expected is False else answer == expected
    if op == 'not_equals':
        return not is_empty(answer) if expected is False else answer != expected
    if op == 'in':
        return answer in expected
    if op == 'contains':
        return expected in (answer or [])
    if op == 'shorter_than':
        # A skipped answer is not a short one. Use is_empty to test for that.
        return not is_empty(answer) and len(answer) < expected
    raise ValueError(f'Unknown operator: {op!r}')


def questions_used(condition):
    """Every question key a valid condition refers to."""
    for group in ('any', 'all'):
        if group in condition:
            return {key for part in condition[group] for key in questions_used(part)}
    return {condition['question']}


def problems(condition, questions):
    """
    What is wrong with `condition`, as a list of sentences. Empty when it is valid.
    `questions` maps key to Question for everything the condition may refer to.
    """
    if not isinstance(condition, dict):
        return ['A condition has to be a JSON object in curly braces.']

    for group in ('any', 'all'):
        if group in condition:
            parts = condition[group]
            if set(condition) != {group}:
                return [f'"{group}" cannot be combined with other keys in one object.']
            if not isinstance(parts, list) or not parts:
                return [f'"{group}" needs a list with at least one condition.']
            return [problem for part in parts for problem in problems(part, questions)]

    key, op = condition.get('question'), condition.get('op')
    if not isinstance(key, str) or not isinstance(op, str):
        return ['A condition needs "question" and "op".']
    if op not in OPERATORS:
        return [f'Unknown operator "{op}". Use one of: {", ".join(OPERATORS)}.']
    if key not in questions:
        return [f'There is no active question with the key "{key}" that comes earlier in the form.']

    allowed_keys = {'question', 'op'} if op in VALUELESS else {'question', 'op', 'value'}
    if set(condition) != allowed_keys:
        return [f'"{op}" takes exactly these keys: {", ".join(sorted(allowed_keys))}.']

    question = questions[key]
    if OPERATORS[op] is not None and question.type not in OPERATORS[op]:
        return [f'"{op}" does not work on "{key}", which is a {question.get_type_display()} question.']
    if op in VALUELESS:
        return []

    value = condition['value']
    if op == 'shorter_than':
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return ['"shorter_than" needs a whole number above zero.']
        return []
    if question.type == 'checkbox':
        return [] if isinstance(value, bool) else [f'"{key}" is a checkbox, so the value is true or false.']

    if op == 'in' and (not isinstance(value, list) or not value):
        return ['"in" needs a list with at least one value.']
    choices = question.choice_values()
    return [
        f'"{wanted}" is not one of the choices for "{key}".'
        for wanted in (value if op == 'in' else [value])
        if wanted not in choices
    ]
