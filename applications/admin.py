from django.contrib import admin, messages
from django.utils import timezone
from django.utils.html import format_html_join

from .models import Application, ApplicationSettings, ApplicationStatus, FlagRule, Question


@admin.register(ApplicationSettings)
class ApplicationSettingsAdmin(admin.ModelAdmin):
    list_display = ['community', 'intake_open', 'reminders_on', 'kicks_on', 'opened_at']
    readonly_fields = ['community', 'opened_at', 'updated_at']
    fieldsets = [
        (None, {'fields': ['community']}),
        ('Switches', {'fields': ['intake_open', 'reminders_on', 'kicks_on', 'opened_at']}),
        ('Application page', {'fields': ['notice']}),
        ('Links', {'fields': ['apply_url', 'discord_url']}),
        ('Discord channels', {
            'description': 'In Discord, turn on Developer Mode, right-click the channel, Copy Channel ID.',
            'fields': ['waiting_room_channel_id', 'apply_channel_id', 'forum_channel_id'],
        }),
        ('Discord roles', {
            'description': 'In Discord, open Server Settings, Roles, right-click the role, Copy Role ID.',
            'fields': ['verified_role_id', 'staff_role_ids'],
        }),
        ('Timing', {
            'fields': ['reminder_hours', 'kick_hours', 'staff_reminder_hours', 'post_removal_days',
                       'account_age_flag_days'],
        }),
        (None, {'fields': ['updated_at']}),
    ]

    # A migration creates one row per community.
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Question)
class QuestionAdmin(admin.ModelAdmin):
    list_display = ['key', 'community', 'order', 'label', 'type', 'required', 'active']
    list_filter = ['community', 'active', 'type']
    search_fields = ['key', 'label']
    ordering = ['community', 'order', 'id']
    fields = ['community', 'key', 'order', 'label', 'help_text', 'type', 'required', 'max_length',
              'options', 'show_if', 'tag_check', 'active', 'version']

    def get_readonly_fields(self, request, obj=None):
        return ['community', 'key', 'version'] if obj else ['version']

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FlagRule)
class FlagRuleAdmin(admin.ModelAdmin):
    list_display = ['key', 'community', 'severity', 'text', 'active']
    list_filter = ['community', 'severity', 'active']


class JoinedFilter(admin.SimpleListFilter):
    title = 'joined Discord'
    parameter_name = 'joined'

    def lookups(self, request, model_admin):
        return [('never', 'Applied, never joined')]

    def queryset(self, request, queryset):
        return queryset.never_joined() if self.value() == 'never' else queryset


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    """Read-only. Decisions are made in Discord, where the bot acts on them."""

    list_display = ['id', 'community', 'discord_username', 'discord_id', 'status', 'created_at', 'joined_at']
    list_filter = ['community', 'status', JoinedFilter]
    search_fields = ['discord_id', 'discord_username']
    date_hierarchy = 'created_at'
    actions = ['close_never_joined', 'erase_answers']
    fields = [
        'community', 'discord_username', 'discord_id', 'status', 'answer_list', 'flag_list', 'staff_flag_list',
        'question_list', 'came_from', 'created_at', 'joined_at', 'closed_at', 'decided_by', 'decision_reason', 'staff_note',
        'vote_snapshot', 'thread_id', 'thread_posted_at', 'post_removed_at', 'erased_at',
    ]
    readonly_fields = ['answer_list', 'flag_list', 'staff_flag_list', 'question_list', 'came_from']

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_erase_permission(self, request):
        return request.user.has_perm('applications.change_application')

    @admin.display(description='Answers')
    def answer_list(self, obj):
        return format_html_join('', '<p><strong>{}</strong><br>{}</p>',
                                ((entry['label'], entry['display']) for entry in obj.answers)) or '-'

    @admin.display(description='Staff questions')
    def question_list(self, obj):
        return format_html_join('', '<p><strong>{}</strong><br>{}</p>',
                                ((q.text, q.answer or 'Not answered.') for q in obj.questions.all())) or '-'

    @admin.display(description='First came from')
    def came_from(self, obj):
        return ', '.join(f'{key}: {label}' for key, label in obj.first_touch.items()) or '-'

    @admin.display(description='Flags')
    def flag_list(self, obj):
        return self._flags(obj.flags)

    @admin.display(description='Staff-only flags')
    def staff_flag_list(self, obj):
        return self._flags(obj.staff_flags)

    def _flags(self, flags):
        return format_html_join('', '<p>{}: {}</p>', ((f['severity'], f['text']) for f in flags)) or '-'

    @admin.action(description='Close as withdrawn (only people who never joined)', permissions=['erase'])
    def close_never_joined(self, request, queryset):
        """Staff decide in Discord, but there is no post to act on until a person joins."""
        closed = 0
        for application in queryset:
            now = timezone.now()
            # Checked in the update itself, in case the bot records a join at the same moment.
            changed = Application.objects.never_joined().filter(pk=application.pk).update(
                status=ApplicationStatus.WITHDRAWN, closed_at=now, updated_at=now,
                decision_reason='You had not joined our Discord server, so staff closed this application. '
                                'You are welcome to apply again.')
            if changed:
                self.log_change(request, application, 'Closed as withdrawn: never joined.')
                closed += 1
        self.message_user(request, f'Closed {closed}.')
        if closed < len(queryset):
            self.message_user(request, f'Skipped {len(queryset) - closed} that joined or were already closed.',
                              messages.WARNING)

    @admin.action(description='Erase answers (deletion request, cannot be undone)', permissions=['erase'])
    def erase_answers(self, request, queryset):
        still_open = 0
        erased = 0
        for application in queryset:
            if application.is_open:
                still_open += 1
                continue
            application.erase()
            self.log_change(request, application, 'Erased the answers.')
            erased += 1
        if erased:
            self.message_user(request, f'Erased {erased}. Remove any Discord post that still shows the answers.')
        if still_open:
            self.message_user(request, f'Skipped {still_open} still open. Decide them in Discord, or close the ones who never joined.', messages.WARNING)
