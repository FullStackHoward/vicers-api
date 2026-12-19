"""
Applications to join Vice Gamers and Vice Creators: one engine, two sets of questions.

A person applies on a community's website, then joins its Discord server and waits
until staff decide. Rules that hold for this module:

1. An application row is never deleted. A deletion request clears what the person
   wrote and keeps the Discord id, the decision and the date (`erase`).
2. One open application per person per community, enforced by the database.
3. Intake, reminders and kicks have separate switches, all off until staff turn them on.

Secrets and guild ids stay in the environment, as in botconfig.
"""

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.utils import timezone

from botconfig.models import https_only, snowflake
from community.models import Community

from . import conditions, conf
from .answers import clean_text

# Discord shows each answer as an embed field: 1024 characters, with a 256 character name.
MAX_ANSWER_LENGTH = 1000

question_key = RegexValidator(
    regex=r'^[a-z][a-z0-9_]*$',
    message='Use lowercase letters, numbers and underscores, starting with a letter.',
)

role_ids = RegexValidator(
    regex=r'^\d{17,20}( *, *\d{17,20})*$',
    message='Use Discord role ids, separated by commas.',
)


class ApplicationSettings(models.Model):
    """One row per community, created by a migration."""

    community = models.CharField(max_length=20, choices=Community.choices, unique=True)

    intake_open = models.BooleanField(
        'accepting applications',
        default=False,
        help_text='Off means the website says applications are closed.',
    )
    reminders_on = models.BooleanField(
        default=False,
        help_text='Remind people in the waiting room who have no open application.',
    )
    kicks_on = models.BooleanField(
        default=False,
        help_text='Remove people who still have not applied after the hours below. They can rejoin. '
                  'Review the bot\'s report before turning this on.',
    )
    opened_at = models.DateTimeField(
        'last opened',
        null=True,
        blank=True,
        editable=False,
        help_text='Set each time applications are switched on. Nobody\'s reminder or removal clock starts '
                  'before this, so people already waiting get their full time.',
    )

    notice = models.TextField(
        max_length=500,
        blank=True,
        help_text='Shown in red at the top of the application page, above the form, to everyone who opens it. '
                  'Plain text; line breaks are kept. Leave it empty to show nothing.',
    )

    apply_url = models.URLField('application page', max_length=300, blank=True, validators=[https_only])
    discord_url = models.URLField(
        'Discord link',
        max_length=300,
        blank=True,
        validators=[https_only],
        help_text='Where people go after they apply. Open it yourself first: if it fails, nobody can finish joining.',
    )

    waiting_room_channel_id = models.CharField(max_length=20, blank=True, validators=[snowflake])
    apply_channel_id = models.CharField(
        max_length=20, blank=True, validators=[snowflake],
        help_text='Where the bot posts join messages and reminders. Can be the waiting room.',
    )
    forum_channel_id = models.CharField(
        'applications forum id', max_length=20, blank=True, validators=[snowflake],
        help_text='Only verified members and staff should see this forum.',
    )

    verified_role_id = models.CharField(
        max_length=20, blank=True, validators=[snowflake],
        help_text='The role accepted members have. It tells the website who does not need to apply.',
    )
    staff_role_ids = models.CharField(
        max_length=200, blank=True, validators=[role_ids],
        help_text='Staff do not need to apply either. Separate several ids with commas.',
    )

    account_age_flag_days = models.PositiveSmallIntegerField(
        default=30, help_text='Flag Discord accounts newer than this many days. 0 turns the flag off.',
    )
    reminder_hours = models.PositiveSmallIntegerField(
        default=8, validators=[MinValueValidator(1), MaxValueValidator(720)],
        help_text='Hours before someone in the waiting room who has not applied is reminded. The count starts '
                  'when they join, and starts again when they post in the waiting room or apply channel, when '
                  'they lose the verified role, when an application of theirs closes, when applications open, '
                  'when reminders are switched on, and when the bot has not been able to reach this site for '
                  'over 30 minutes.',
    )
    kick_hours = models.PositiveSmallIntegerField(
        default=24, validators=[MinValueValidator(2), MaxValueValidator(720)],
        help_text='Hours before they are removed, counted the same way. Never sooner than 16 hours after the '
                  'reminder that warned them, so removal can come later than this.',
    )
    staff_reminder_hours = models.PositiveSmallIntegerField(
        default=24, validators=[MinValueValidator(1), MaxValueValidator(720)],
        help_text='Hours an application can wait before staff are reminded.',
    )
    post_removal_days = models.PositiveSmallIntegerField(
        default=7, validators=[MinValueValidator(1), MaxValueValidator(365)],
        help_text='Days after a decision before the Discord post is removed. The record here stays.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'application settings'
        verbose_name_plural = 'application settings'

    def __str__(self):
        return f'Application settings ({self.get_community_display()})'

    @classmethod
    def for_community(cls, community):
        return cls.objects.get(community=community)

    def active_questions(self):
        return Question.objects.filter(community=self.community, active=True)

    @property
    def accepting(self):
        return self.intake_open and self.active_questions().exists()

    @property
    def reminding(self):
        """Nobody is told to apply while they cannot, whatever the switch says."""
        return self.reminders_on and self.accepting

    @property
    def kicking(self):
        return self.kicks_on and self.reminding

    @property
    def staff_roles(self):
        return [role.strip() for role in self.staff_role_ids.split(',') if role.strip()]

    @property
    def accepted_roles(self):
        return {role for role in [self.verified_role_id, *self.staff_roles] if role}

    def clean(self):
        self.notice = clean_text(self.notice)
        errors = {}
        if self.intake_open:
            needed = ['apply_url', 'discord_url', 'verified_role_id']
            self._require(errors, 'intake_open', needed)
            if not self.active_questions().exists():
                errors.setdefault('intake_open', []).append('There are no active questions yet.')
            if not conf.sign_in_ready():
                errors.setdefault('intake_open', []).append(
                    'Discord sign-in is not set up on the server yet. See applications/README.md.')
            if not conf.bot_secret():
                errors.setdefault('intake_open', []).append(
                    'The bot cannot read applications yet. See APPLICATIONS_BOT_SECRET in applications/README.md.')
            # People accepted in one community do not apply to the other, so both roles are needed.
            for other in self._others().filter(verified_role_id=''):
                errors.setdefault('intake_open', []).append(
                    f'Fill in the verified role for {other.get_community_display()} first. Its members do not apply here.')
        if not self.verified_role_id:
            for other in self._others().filter(intake_open=True):
                errors.setdefault('verified_role_id', []).append(
                    f'{other.get_community_display()} is accepting applications and needs this to recognise members.')
        if self.reminders_on:
            self._require(errors, 'reminders_on', ['apply_url', 'apply_channel_id'])
            if not self.intake_open:
                errors.setdefault('reminders_on', []).append('Nobody can be told to apply while applications are closed.')
        if self.kicks_on:
            if not self.reminders_on:
                errors.setdefault('kicks_on', []).append('Turn reminders on first. Nobody is removed without one.')
        if self.kick_hours is not None and self.reminder_hours is not None and self.kick_hours <= self.reminder_hours:
            errors['kick_hours'] = ['Removal has to come after the reminder.']
        if errors:
            raise ValidationError(errors)

    def _others(self):
        return ApplicationSettings.objects.exclude(pk=self.pk)

    def _require(self, errors, switch, names):
        missing = [str(self._meta.get_field(name).verbose_name) for name in names if not getattr(self, name)]
        if missing:
            errors.setdefault(switch, []).append(f'Fill these in first: {", ".join(missing)}.')

    def save(self, *args, **kwargs):
        # Locked and read again, because another save may have opened intake since this
        # row was loaded. Writing back the older opened_at would cut people's time short.
        with transaction.atomic():
            stored = ApplicationSettings.objects.select_for_update().filter(pk=self.pk).first()
            if self.intake_open and not (stored and stored.intake_open):
                self.opened_at = timezone.now()
            elif stored:
                self.opened_at = stored.opened_at
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = {*kwargs['update_fields'], 'opened_at'}
            super().save(*args, **kwargs)


class QuestionType(models.TextChoices):
    SHORT_TEXT = 'short_text', 'Short text'
    LONG_TEXT = 'long_text', 'Long text'
    SELECT = 'select', 'Choose one'
    MULTI_SELECT = 'multi_select', 'Choose any'
    YES_NO = 'yes_no', 'Yes or no'
    URL = 'url', 'Link'
    CHECKBOX = 'checkbox', 'Checkbox'
    TIMEZONE = 'timezone', 'Timezone'


class TagCheck(models.TextChoices):
    NONE = '', 'None'
    XBOX = 'xbox_gamertag', 'Xbox gamertag'
    PSN = 'psn_id', 'PSN ID'
    STEAM = 'steam', 'Steam profile'


class Question(models.Model):
    """Switched off rather than deleted, so nothing that refers to it breaks."""

    CONTENT_FIELDS = ('label', 'help_text', 'type', 'required', 'max_length', 'options', 'show_if', 'tag_check')
    WITH_OPTIONS = (QuestionType.SELECT, QuestionType.MULTI_SELECT)
    WITH_LENGTH = (QuestionType.SHORT_TEXT, QuestionType.LONG_TEXT, QuestionType.URL)

    community = models.CharField(max_length=20, choices=Community.choices)
    key = models.CharField(
        max_length=40, validators=[question_key],
        help_text='A short permanent name, like "platforms". Conditions use it. It cannot be changed later.',
    )
    order = models.PositiveSmallIntegerField(help_text='Lower numbers come first. Leave gaps, like 10, 20, 30.')
    label = models.CharField(max_length=250)
    help_text = models.CharField(max_length=300, blank=True)
    type = models.CharField(max_length=20, choices=QuestionType.choices)
    required = models.BooleanField(default=False, help_text='Only applies while the question is showing.')
    max_length = models.PositiveSmallIntegerField(
        default=100, validators=[MinValueValidator(1), MaxValueValidator(MAX_ANSWER_LENGTH)],
        help_text='For text and links.',
    )
    options = models.JSONField(
        default=list, blank=True,
        help_text='For "Choose" questions: [{"value": "xbox", "label": "Xbox"}, ...]',
    )
    show_if = models.JSONField(
        null=True, blank=True,
        help_text='Blank means always. Example: {"question": "platforms", "op": "contains", "value": "xbox"}. '
                  'Combine with {"any": [...]} or {"all": [...]}.',
    )
    tag_check = models.CharField(max_length=20, choices=TagCheck.choices, blank=True, default=TagCheck.NONE)
    active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        ordering = ['community', 'order', 'id']
        constraints = [
            models.UniqueConstraint(fields=['community', 'key'], name='one_question_per_key'),
        ]

    def __str__(self):
        return f'{self.get_community_display()}: {self.key}'

    def choice_values(self):
        if self.type == QuestionType.YES_NO:
            return ['yes', 'no']
        return [option['value'] for option in self.options]

    def display_value(self, value):
        """An answer as a person would read it."""
        if self.type == QuestionType.CHECKBOX:
            return 'Yes' if value else 'No'
        if self.type == QuestionType.YES_NO:
            return value.capitalize()
        if self.type in self.WITH_OPTIONS:
            labels = {option['value']: option['label'] for option in self.options}
            picked = value if isinstance(value, list) else [value]
            return ', '.join(labels[v] for v in picked)
        return value

    def clean(self):
        # An empty object typed into the admin means "no condition".
        self.show_if = self.show_if or None
        self._clean_options()
        if self.pk:
            before = Question.objects.filter(pk=self.pk).values('community', 'key').first()
            if before and (before['community'], before['key']) != (self.community, self.key):
                raise ValidationError('The community and key cannot be changed. Switch this question off and add another.')
        others = Question.objects.filter(community=self.community, active=True).exclude(pk=self.pk)
        check_form([*others, self], FlagRule.objects.filter(community=self.community, active=True), checking=self)

    def _clean_options(self):
        if self.type not in self.WITH_OPTIONS:
            self.options = []
            return
        options = self.options
        valid = isinstance(options, list) and options and all(
            isinstance(option, dict)
            and set(option) == {'value', 'label'}
            and all(isinstance(text, str) and text.strip() for text in option.values())
            for option in options
        )
        if not valid:
            raise ValidationError({'options': 'List at least one choice, each with a "value" and a "label".'})
        values = [option['value'] for option in options]
        if len(set(values)) != len(values):
            raise ValidationError({'options': 'Each choice needs a different value.'})
        # Answers are tidied before they are compared, so an untidy value could never match.
        if any(clean_text(text) != text for option in options for text in option.values()):
            raise ValidationError({'options': 'Remove spaces at the start or end of each value and label.'})

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            before = Question.objects.filter(pk=self.pk).first()
            if before and any(getattr(before, f) != getattr(self, f) for f in self.CONTENT_FIELDS):
                self.version = before.version + 1
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = {*kwargs['update_fields'], 'version'}
        super().save(*args, **kwargs)


class Severity(models.TextChoices):
    INFO = 'info', 'Info'
    WARN = 'warn', 'Warning'
    ALERT = 'alert', 'Alert'


class FlagRule(models.Model):
    """A note on the application post when the answers match. It never blocks anything."""

    community = models.CharField(max_length=20, choices=Community.choices)
    key = models.CharField(max_length=40, validators=[question_key])
    condition = models.JSONField(
        help_text='Example: {"question": "age_ok", "op": "equals", "value": "no"}. '
                  'Combine with {"any": [...]} or {"all": [...]}.',
    )
    text = models.CharField(max_length=200, help_text='Members can read this. Keep it factual.')
    severity = models.CharField(max_length=10, choices=Severity.choices, default=Severity.INFO)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ['community', 'id']
        constraints = [
            models.UniqueConstraint(fields=['community', 'key'], name='one_flag_rule_per_key'),
        ]

    def __str__(self):
        return f'{self.get_community_display()}: {self.key}'

    def clean(self):
        questions = {q.key: q for q in Question.objects.filter(community=self.community, active=True)}
        found = conditions.problems(self.condition, questions)
        if found and self.active:
            raise ValidationError({'condition': found})


def check_form(questions, rules, checking):
    """
    Raises ValidationError if saving `checking` would leave a condition somewhere in
    the form that cannot work. Covers conditions on other questions and flag rules,
    which is how removing a choice or switching off a parent question would break them.
    """
    active = sorted((q for q in questions if q.active), key=lambda q: (q.order or 0))
    found = []
    for question in active:
        if not question.show_if:
            continue
        earlier = {q.key: q for q in active if (q.order or 0) < (question.order or 0)}
        for problem in conditions.problems(question.show_if, earlier):
            found.append(problem if question is checking else f'Question "{question.key}" would break: {problem}')
    everything = {q.key: q for q in active}
    for rule in rules:
        found += [f'Flag rule "{rule.key}" would break: {p}' for p in conditions.problems(rule.condition, everything)]
    if found:
        raise ValidationError(found)


class ApplicationStatus(models.TextChoices):
    SUBMITTED = 'submitted', 'Submitted'
    IN_REVIEW = 'in_review', 'In review'
    NEEDS_INFO = 'needs_info', 'Needs info'
    APPROVED = 'approved', 'Approved'
    DENIED = 'denied', 'Denied'
    WITHDRAWN = 'withdrawn', 'Withdrawn'
    WAIVED = 'waived', 'Waived'


OPEN_STATUSES = [ApplicationStatus.SUBMITTED, ApplicationStatus.IN_REVIEW, ApplicationStatus.NEEDS_INFO]


class ApplicationQuerySet(models.QuerySet):
    def open(self):
        return self.filter(status__in=OPEN_STATUSES)

    def never_joined(self):
        return self.open().filter(joined_at=None)

    def delete(self):
        raise RuntimeError('Applications are never deleted. Use erase() for a deletion request.')


class Application(models.Model):
    community = models.CharField(max_length=20, choices=Community.choices)
    discord_id = models.CharField('Discord id', max_length=20, validators=[snowflake])
    discord_username = models.CharField(
        'Discord username', max_length=100, blank=True, help_text='As it was when they applied.',
    )
    status = models.CharField(max_length=20, choices=ApplicationStatus.choices, default=ApplicationStatus.SUBMITTED)

    answers = models.JSONField(default=list, help_text='Written by answers.snapshot().')
    flags = models.JSONField(default=list, help_text='Shown on the post, which members can read.')
    staff_flags = models.JSONField(default=list, help_text='For the staff log only. Never put these on the post.')
    first_touch = models.JSONField(
        default=dict, blank=True, help_text='Where they first came from. Written by first_touch.clean_first_touch().',
    )

    created_at = models.DateTimeField('submitted at', auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    joined_at = models.DateTimeField(
        null=True, blank=True, help_text='When the bot first saw them in the server. Empty if they never joined.',
    )
    closed_at = models.DateTimeField(
        null=True, blank=True, help_text='When it was decided, withdrawn or waived.',
    )

    thread_id = models.CharField(max_length=20, blank=True)
    first_message_id = models.CharField(max_length=20, blank=True)
    thread_posted_at = models.DateTimeField(null=True, blank=True)
    post_removed_at = models.DateTimeField(null=True, blank=True)
    vote_snapshot = models.JSONField(null=True, blank=True)

    decided_by = models.CharField('decided by (Discord id)', max_length=20, blank=True)
    decision_reason = models.TextField(blank=True, help_text='The applicant can read this.')
    staff_note = models.TextField(blank=True, help_text='Staff only.')
    erased_at = models.DateTimeField(null=True, blank=True)

    objects = ApplicationQuerySet.as_manager()

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['discord_id', 'community'], name='application_person')]
        constraints = [
            models.UniqueConstraint(
                fields=['community', 'discord_id'],
                condition=models.Q(status__in=OPEN_STATUSES),
                name='one_open_application',
                violation_error_message='This person already has an open application here.',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status__in=OPEN_STATUSES, closed_at__isnull=True)
                    | (~models.Q(status__in=OPEN_STATUSES) & models.Q(closed_at__isnull=False))
                ),
                name='closed_at_matches_status',
            ),
        ]

    def __str__(self):
        # Not the username: Django keeps this text in its admin log, where erase() cannot reach it.
        return f'{self.get_community_display()} application {self.pk} ({self.discord_id})'

    @property
    def is_open(self):
        return self.status in OPEN_STATUSES

    @property
    def post_is_up(self):
        return bool(self.thread_id) and self.post_removed_at is None

    def waiting_question(self):
        """The question the applicant has to answer now, if there is one."""
        return self.questions.last() if self.status == ApplicationStatus.NEEDS_INFO else None

    def delete(self, *args, **kwargs):
        raise RuntimeError('Applications are never deleted. Use erase() for a deletion request.')

    @transaction.atomic
    def erase(self):
        """
        Answers a deletion request: clears everything about the person except the
        Discord id, the decision and its date. The Discord post is the bot's to remove.
        """
        if self.is_open:
            raise ValueError('Close the application before erasing it.')
        self.questions.all().delete()
        self.answers = []
        self.flags = []
        self.staff_flags = []
        self.first_touch = {}
        self.discord_username = ''
        self.decision_reason = ''
        self.staff_note = ''
        self.vote_snapshot = None
        self.erased_at = self.erased_at or timezone.now()
        # Only these, so a decision recorded since this row was loaded is not undone.
        self.save(update_fields=[
            'answers', 'flags', 'staff_flags', 'first_touch', 'discord_username', 'decision_reason', 'staff_note',
            'vote_snapshot', 'erased_at', 'updated_at',
        ])


class StaffQuestion(models.Model):
    """
    Something staff asked about an application, and the answer. Only the newest can be
    answered, and only while the application needs info.
    """

    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name='questions')
    request_id = models.CharField(max_length=64, help_text='Chosen by the bot, so asking twice by accident counts once.')
    text = models.TextField(help_text='The applicant can read this.')
    asked_by = models.CharField('asked by (Discord id)', max_length=20)
    asked_at = models.DateTimeField(auto_now_add=True)
    answer = models.TextField(blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    relayed_at = models.DateTimeField(null=True, blank=True, help_text='When the bot passed the answer on to staff.')

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(fields=['application', 'request_id'], name='one_question_per_request'),
        ]

    def __str__(self):
        return f'Question {self.pk} on application {self.application_id}'
