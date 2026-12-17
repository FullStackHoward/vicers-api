from rest_framework import serializers

from applications.models import ApplicationSettings

from .models import MinecraftRealm


class MinecraftRealmSerializer(serializers.ModelSerializer):
    class Meta:
        model = MinecraftRealm
        fields = ['channel_id', 'invite_url', 'link_unavailable', 'updated_at']


class ApplicationSettingsSerializer(serializers.ModelSerializer):
    """
    The switches as they count now: reminders and kicks read as off while nobody can
    apply. Nothing about applicants, because every Vice bot can read this.
    """

    reminders_on = serializers.BooleanField(source='reminding')
    kicks_on = serializers.BooleanField(source='kicking')
    staff_role_ids = serializers.ListField(source='staff_roles')

    class Meta:
        model = ApplicationSettings
        fields = [
            'accepting', 'reminders_on', 'kicks_on', 'opened_at',
            'apply_url', 'rules_url', 'discord_url',
            'waiting_room_channel_id', 'apply_channel_id', 'forum_channel_id', 'staff_log_channel_id',
            'chat_channel_id', 'verified_role_id', 'staff_role_ids',
            'reminder_hours', 'kick_hours', 'staff_reminder_hours', 'post_removal_days', 'updated_at',
        ]
