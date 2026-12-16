"""
What the Vice Verify Bot calls. It shows applications to staff in Discord and reports
back what happened there.

Every write can be sent again after a lost reply: the second one changes nothing and gets
the same answer. One that no longer fits gets a 409 with the application as it stands.

This uses its own secret. The other bots share BOT_API_SECRET and have no business reading
what applicants wrote.
"""

import hmac
import logging
from collections import defaultdict
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import exceptions, permissions, serializers
from rest_framework.response import Response

from botconfig.models import snowflake
from community.models import Community

from . import conf
from .answers import CleanTextField
from .flags import staff_flags_for
from .models import MAX_ANSWER_LENGTH, Application, ApplicationSettings, ApplicationStatus, StaffQuestion
from .views import ApplicationsView, Refused

logger = logging.getLogger(__name__)

MAX_PEOPLE = 100


class IsApplicationsBot(permissions.BasePermission):
    message = 'This endpoint is for the Vice Verify Bot.'

    def has_permission(self, request, view):
        secret = conf.bot_secret()
        if not secret:
            logger.error('Applications: APPLICATIONS_BOT_SECRET is not set, so the bot was refused.')
            return False
        sent = request.headers.get('X-Bot-Secret', '')
        # As bytes: comparing text raises on anything outside ASCII.
        return hmac.compare_digest(sent.encode('utf-8', 'replace'), secret.encode())


class BotView(ApplicationsView):
    authentication_classes = []
    permission_classes = [IsApplicationsBot]
    throttle_classes = []

    def read(self, serializer_class, data=None):
        sent = serializer_class(data=self.request.data if data is None else data)
        if not sent.is_valid():
            raise Refused(400, 'invalid', 'Some values were missing or wrong.', fields=sent.errors)
        return sent.validated_data


class DiscordIdField(serializers.CharField):
    def __init__(self, **kwargs):
        super().__init__(max_length=20, validators=[snowflake], **kwargs)


def describe_question(question):
    return {
        'id': question.pk,
        'text': question.text,
        'asked_by': question.asked_by,
        'asked_at': question.asked_at,
        'answer': question.answer,
        'answered_at': question.answered_at,
        'relayed_at': question.relayed_at,
    }


def describe(application, removal_days):
    closed_at = application.closed_at
    return {
        'id': application.pk,
        'community': application.community,
        'discord_id': application.discord_id,
        'username': application.discord_username,
        'status': application.status,
        'open': application.is_open,
        'answers': application.answers,
        'flags': application.flags,
        'staff_only_flags': application.staff_flags,
        'questions': [describe_question(question) for question in application.questions.all()],
        'submitted_at': application.created_at,
        'joined_at': application.joined_at,
        'closed_at': closed_at,
        'decided_by': application.decided_by,
        'reason': application.decision_reason,
        'thread_id': application.thread_id,
        'message_id': application.first_message_id,
        'posted_at': application.thread_posted_at,
        'post_removed_at': application.post_removed_at,
        'erased': application.erased_at is not None,
        'post_should_go': application.post_is_up and closed_at is not None and (
            application.erased_at is not None or timezone.now() >= closed_at + timedelta(days=removal_days)),
    }


def removal_days(community):
    return ApplicationSettings.for_community(community).post_removal_days


class ApplicationListView(BotView):
    """
    Everything the bot may still have to do something about: open applications, and closed
    ones whose post is still in Discord. Oldest first.
    """

    def get(self, request, community):
        found = (
            Application.objects.filter(community=community)
            .filter(Q(closed_at=None) | Q(post_removed_at=None) & ~Q(thread_id=''))
            .prefetch_related('questions').order_by('created_at', 'id')
        )
        days = removal_days(community)
        return Response({'community': community, 'applications': [describe(one, days) for one in found]})


class PeopleQuery(serializers.Serializer):
    discord_id = serializers.ListField(child=DiscordIdField(), min_length=1, max_length=MAX_PEOPLE)


class PeopleView(BotView):
    """
    Whether these people have applied, in both communities at once. Everyone asked about
    gets an entry, so a missing one is never mistaken for "has not applied".
    """

    def get(self, request):
        wanted = self.read(PeopleQuery, {'discord_id': request.query_params.getlist('discord_id')})['discord_id']
        theirs = defaultdict(list)
        for application in Application.objects.filter(discord_id__in=wanted).order_by('-created_at', '-id'):
            theirs[application.discord_id].append(application)
        return Response({'people': [self.person(discord_id, theirs[discord_id]) for discord_id in dict.fromkeys(wanted)]})

    def person(self, discord_id, applications):
        closed = [one for one in applications if not one.is_open]
        return {
            'discord_id': discord_id,
            'has_open_application': len(closed) < len(applications),
            # The waiting room clock starts again here, whichever community it was in.
            'last_closed_at': max((one.closed_at for one in closed), default=None),
            'communities': {
                community: {
                    'open': next((self.brief(one) for one in applications
                                  if one.community == community and one.is_open), None),
                    'last_closed': max((self.brief(one) for one in closed if one.community == community),
                                       key=lambda one: one['closed_at'], default=None),
                }
                for community in Community.values
            },
        }

    def brief(self, application):
        return {'id': application.pk, 'status': application.status, 'closed_at': application.closed_at}


class ChangeView(BotView):
    """
    One change to one application, made while that person's applications are locked.
    `change` returns whether anything changed, or raises through `conflict`.
    """

    serializer_class = serializers.Serializer

    def post(self, request, pk):
        sent = self.read(self.serializer_class)
        with transaction.atomic():
            found = Application.objects.filter(pk=pk).first()
            if not found:
                raise exceptions.NotFound('There is no such application.')
            application = lock_person(found.discord_id)[pk]
            changed = self.change(application, **sent)
        return Response({'changed': changed, 'application': self.described(application)})

    def described(self, application):
        return describe(application, removal_days(application.community))

    def conflict(self, code, detail, application):
        return Refused(409, code, detail, application=self.described(application))

    def require_open(self, application):
        if not application.is_open:
            raise self.conflict('already_closed', f'This application is already {application.status}.', application)


class JoinedView(ChangeView):
    """The bot saw the applicant in the server."""

    def change(self, application):
        if application.joined_at or not application.is_open:
            return False
        application.joined_at = timezone.now()
        application.save(update_fields=['joined_at', 'updated_at'])
        return True


class PostSerializer(serializers.Serializer):
    thread_id = DiscordIdField()
    message_id = DiscordIdField()
    replaces = DiscordIdField(required=False)


class PostedView(ChangeView):
    """
    The application is in the forum. Accepted for a closed one too: if it closed while the
    bot was posting, the bot has to know there is a post to close.
    """

    serializer_class = PostSerializer

    def change(self, application, thread_id, message_id, replaces=''):
        if application.thread_id == thread_id:
            return False
        if application.thread_id != replaces:
            raise self.conflict('other_post', 'This application already has a different post.', application)
        now = timezone.now()
        application.thread_id = thread_id
        application.first_message_id = message_id
        application.thread_posted_at = now
        application.post_removed_at = None
        # Only people in the server get a post, in case the report of their joining was lost.
        application.joined_at = application.joined_at or now
        if application.status == ApplicationStatus.SUBMITTED:
            application.status = ApplicationStatus.IN_REVIEW
        application.save(update_fields=[
            'thread_id', 'first_message_id', 'thread_posted_at', 'post_removed_at', 'joined_at', 'status', 'updated_at'])
        return True


class PostRemovedSerializer(serializers.Serializer):
    thread_id = DiscordIdField()


class PostRemovedView(ChangeView):
    serializer_class = PostRemovedSerializer

    def change(self, application, thread_id):
        if application.thread_id != thread_id:
            raise self.conflict('other_post', 'That is not this application\'s post.', application)
        if application.post_removed_at:
            return False
        application.post_removed_at = timezone.now()
        application.save(update_fields=['post_removed_at', 'updated_at'])
        return True


class QuestionSerializer(serializers.Serializer):
    request_id = serializers.RegexField(r'^[\w-]{1,64}$')
    asked_by = DiscordIdField()
    text = CleanTextField(max_length=MAX_ANSWER_LENGTH)


class AskView(ChangeView):
    """
    Staff need to know more. The applicant sees the question on the application page and
    answers there. A newer question takes the place of one still unanswered.
    """

    serializer_class = QuestionSerializer

    def change(self, application, request_id, asked_by, text):
        # Looked up first: a repeat can arrive after the answer, or after the decision.
        if application.questions.filter(request_id=request_id).exists():
            return False
        self.require_open(application)
        application.questions.create(request_id=request_id, asked_by=asked_by, text=text)
        application.status = ApplicationStatus.NEEDS_INFO
        application.save(update_fields=['status', 'updated_at'])
        return True


class RelayedView(BotView):
    """The answer is in the post, so it does not need passing on again."""

    def post(self, request, pk):
        question = StaffQuestion.objects.filter(pk=pk).first()
        if not question:
            raise exceptions.NotFound('There is no such question.')
        if not question.answered_at:
            raise Refused(409, 'not_answered', 'This question has no answer yet.')
        changed = StaffQuestion.objects.filter(pk=pk, relayed_at=None).update(relayed_at=timezone.now())
        question.refresh_from_db()
        return Response({'changed': bool(changed), 'question': describe_question(question)})


class VotesSerializer(serializers.Serializer):
    yes = serializers.IntegerField(min_value=0)
    no = serializers.IntegerField(min_value=0)


class DecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField([ApplicationStatus.APPROVED, ApplicationStatus.DENIED])
    decided_by = DiscordIdField()
    reason = CleanTextField(max_length=MAX_ANSWER_LENGTH, required=False, allow_blank=True)
    staff_note = CleanTextField(max_length=MAX_ANSWER_LENGTH, required=False, allow_blank=True)
    votes = VotesSerializer(required=False)


def waived_by_nobody(application):
    """
    Staff let someone in by giving the role, and the bot waives anyone it sees with the
    role. If that got here first, what staff did still has to be recorded. A waive naming
    a staff member stands.
    """
    return application.status == ApplicationStatus.WAIVED and not (application.decided_by or application.erased_at)


class DecisionView(ChangeView):
    """
    Approved or denied. Someone approved is accepted in both communities, so an application
    they have open in the other one is closed too. After a denial, the other community's
    staff are told instead, and still decide for themselves.
    """

    serializer_class = DecisionSerializer

    def change(self, application, decision, decided_by, reason='', staff_note='', votes=None):
        if (application.status, application.decided_by) == (decision, decided_by):
            return False
        if not (decision == ApplicationStatus.APPROVED and waived_by_nobody(application)):
            self.require_open(application)
            application.closed_at = timezone.now()
        application.status = decision
        application.decided_by = decided_by
        application.decision_reason = reason
        application.staff_note = staff_note
        application.vote_snapshot = votes
        application.save(update_fields=[
            'status', 'decided_by', 'decision_reason', 'staff_note', 'vote_snapshot', 'closed_at', 'updated_at'])

        # Locked already, with the rest of what this person sent.
        others = Application.objects.open().filter(discord_id=application.discord_id)
        if decision == ApplicationStatus.APPROVED:
            # Not one sent since, if this arrives late.
            others.filter(created_at__lte=application.closed_at).update(
                status=ApplicationStatus.WAIVED, decided_by=decided_by,
                closed_at=application.closed_at, updated_at=timezone.now())
        else:
            for other in others.exclude(community=application.community):
                other.staff_flags = staff_flags_for(other.community, other.discord_id)
                other.save(update_fields=['staff_flags', 'updated_at'])
        return True


class WaiveSerializer(serializers.Serializer):
    decided_by = DiscordIdField(required=False)


class WaiveView(ChangeView):
    """
    This person got in without a decision on this application: staff verified them, or
    they were already accepted in the other community.
    """

    serializer_class = WaiveSerializer

    def change(self, application, decided_by=''):
        if decided_by and waived_by_nobody(application):
            # The bot saw the role before this arrived. Keep who gave it.
            application.decided_by = decided_by
            application.save(update_fields=['decided_by', 'updated_at'])
            return True
        if not application.is_open:
            return False
        application.status = ApplicationStatus.WAIVED
        application.decided_by = decided_by
        application.closed_at = timezone.now()
        application.save(update_fields=['status', 'decided_by', 'closed_at', 'updated_at'])
        return True


def lock_person(discord_id):
    """
    Locks everything this person sent, in both communities, always in the same order. A
    decision in one can close the other, and two at once must not wait on each other.
    """
    theirs = Application.objects.select_for_update().filter(discord_id=discord_id).order_by('id')
    return {application.pk: application for application in theirs}
