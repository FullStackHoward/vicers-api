"""
What the application pages on ViceGamers.com and ViceCreators.com call.

Every error is `{"error": code, "detail": sentence}`, and the sentence can be shown to
the applicant as it is. A 401 always means "sign in again".

Flags, staff notes and who decided are never in a response.
"""

import logging
from dataclasses import replace
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import exceptions, serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from arcade import discord_api
from arcade.views import avatar_url
from community.models import Community
from vicers.parsers import LimitedJSONParser

from . import bot_check, conf, identity
from .answers import CleanTextField, clean_answers, form_version, snapshot
from .first_touch import clean_first_touch
from .flags import flags_for
from .models import MAX_ANSWER_LENGTH, Application, ApplicationSettings, ApplicationStatus
from .standing import standing
from .throttles import ApplicantThrottle, VisitorThrottle

logger = logging.getLogger(__name__)

# Withdrawing and applying again makes a new Discord post each time.
DAILY_LIMIT = 5


class Refused(exceptions.APIException):
    """A refusal the page can act on by its code."""

    def __init__(self, status_code, code, detail, **extra):
        super().__init__(detail, code)
        self.status_code = status_code
        self.extra = {'error': code, **extra}


def discord_unavailable():
    return Refused(503, 'discord_unavailable', 'Discord is not answering right now. Please try again in a minute.')


class ApplicationsView(APIView):
    # Set explicitly: production has no default permission class.
    authentication_classes = [identity.ApplicantIdentity]
    permission_classes = [IsAuthenticated]
    throttle_classes = [ApplicantThrottle]
    parser_classes = [LimitedJSONParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if 'community' in kwargs and kwargs['community'] not in Community.values:
            raise exceptions.NotFound('There is no such community.')

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        detail = getattr(exc, 'detail', None)
        if isinstance(exc, serializers.ValidationError):
            detail = 'Something was missing from that request. Reload the page and try again.'
        elif isinstance(exc, exceptions.NotAuthenticated):
            detail = 'Sign in with Discord first.'
        elif isinstance(exc, exceptions.Throttled):
            detail = 'That was a lot of requests. Please wait a minute and try again.'
        response.data = {
            'error': getattr(exc, 'default_code', 'error'),
            'detail': str(detail or 'Something went wrong.'),
            **getattr(exc, 'extra', {}),
        }
        return response

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response


class FormView(ApplicationsView):
    """Public: whether a community is accepting applications, and its questions if so."""

    authentication_classes = []
    permission_classes = []
    throttle_classes = []

    def get(self, request, community):
        settings = ApplicationSettings.for_community(community)
        accepting = settings.accepting
        questions = list(settings.active_questions()) if accepting else []
        return Response({
            'community': community,
            'accepting': accepting,
            'client_id': conf.public_client_id(),
            'turnstile_site_key': bot_check.site_key(),
            'notice': settings.notice,
            'form_version': form_version(questions),
            'questions': [
                {
                    'key': question.key,
                    'label': question.label,
                    'help_text': question.help_text,
                    'type': question.type,
                    'required': question.required,
                    'max_length': question.max_length if question.type in question.WITH_LENGTH else None,
                    'options': question.options,
                    'show_if': question.show_if,
                }
                for question in questions
            ],
        })


class SignInSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=200)
    redirect_uri = serializers.CharField(max_length=200)


class SignInView(ApplicationsView):
    """
    Swaps Discord's sign-in code for a token naming the applicant.

    Discord sends the person back to the application page with the code. Discord's own
    access token is used once, here, and neither kept nor handed to the page.
    """

    authentication_classes = []
    permission_classes = []
    throttle_classes = [VisitorThrottle]

    def post(self, request):
        sent = SignInSerializer(data=request.data)
        sent.is_valid(raise_exception=True)
        redirect_uri = sent.validated_data['redirect_uri']
        if redirect_uri not in conf.redirect_uris():
            raise Refused(400, 'bad_redirect', 'Please sign in from the application page.')

        try:
            exchanged = discord_api.exchange_code(
                sent.validated_data['code'], redirect_uri, conf.client_id(), conf.client_secret())
            user = discord_api.current_user(exchanged['access_token'])
        except discord_api.DiscordUnavailable:
            raise discord_unavailable()
        except discord_api.DiscordError as error:
            if error.status == 400:
                raise Refused(400, 'sign_in_expired', 'That sign-in did not go through. Please sign in again.')
            # 401 here means our own client id or secret is wrong.
            logger.error('Applications: Discord refused a sign-in: %s (%s)', error, error.status)
            raise discord_unavailable()

        applicant = identity.Applicant(
            discord_id=str(user['id']),
            username=user.get('username') or '',
            display_name=user.get('global_name') or user.get('username') or '',
        )
        return Response({
            'identity': identity.sign(applicant),
            'expires_in': identity.TTL_SECONDS,
            'account': {**account(applicant), 'avatar_url': avatar_url(user)},
        })


def account(applicant):
    return {
        'discord_id': applicant.discord_id,
        'username': applicant.username,
        'display_name': applicant.display_name,
    }


def describe(applicant, current):
    """Everything the page shows about where this person stands."""
    application = current.application
    question = application and application.waiting_question()
    return {
        'account': account(applicant),
        'accepting': current.settings.accepting,
        'can_apply': current.can_apply,
        'accepted': current.accepted,
        'in_server': current.here.in_server,
        'discord_url': current.discord_url,
        'application': application and {
            'status': application.status,
            'open': application.is_open,
            'submitted_at': application.created_at,
            'closed_at': application.closed_at,
            'reason': question.text if question else application.decision_reason,
            'question': question and {'id': question.pk, 'text': question.text, 'asked_at': question.asked_at},
        },
    }


class StatusView(ApplicationsView):
    def get(self, request, community):
        return Response(describe(request.user, standing(community, request.user.discord_id)))


class ApplyView(ApplicationsView):
    def post(self, request, community):
        person = request.user
        # First, so someone sending again after a lost reply hears that it did go through,
        # whatever has changed since. Also before asking Discord, so sending the same
        # application over and over costs it nothing.
        mine = Application.objects.filter(community=community, discord_id=person.discord_id)
        if mine.open().exists():
            raise already_open()

        settings = ApplicationSettings.for_community(community)
        if not settings.accepting:
            raise Refused(403, 'closed', f'{settings.get_community_display()} is not accepting applications right now.')

        body = request.data if isinstance(request.data, dict) else {}
        # A field people never see. Only a script fills it in.
        if body.get('leave_blank'):
            raise Refused(400, 'rejected', 'That did not go through. Reload the page and try again.')

        questions = list(settings.active_questions())
        if body.get('form_version') != form_version(questions):
            raise Refused(409, 'form_changed',
                          'The questions changed while you were filling this in. Please check your answers and send again.')
        try:
            values, errors = clean_answers(questions, body.get('answers'))
        except ValidationError:
            raise Refused(400, 'bad_answers', 'Your answers did not arrive. Please try again.')
        if errors:
            raise Refused(400, 'answers_need_fixing', 'Some answers need another look.', fields=errors)

        if mine.filter(created_at__gt=timezone.now() - timedelta(days=1)).count() >= DAILY_LIMIT:
            raise Refused(429, 'daily_limit', 'You have applied several times today. Please try again tomorrow.')

        # After everything that can be refused without it, because a token works only once.
        check_for_bots(body.get('turnstile_token'))

        current = standing(community, person.discord_id, fresh=True)
        if current.accepted:
            raise Refused(409, 'already_accepted', 'You are already accepted, so there is no need to apply.')
        if current.unsure:
            raise discord_unavailable()

        flags, staff_flags = flags_for(community, person.discord_id, values)
        try:
            with transaction.atomic():
                application = Application.objects.create(
                    community=community,
                    discord_id=person.discord_id,
                    discord_username=person.username,
                    answers=snapshot(questions, values),
                    flags=flags,
                    staff_flags=staff_flags,
                    first_touch=clean_first_touch(body.get('first_touch')),
                )
        except IntegrityError:
            # Sent twice at once. The database let one through.
            raise already_open()

        return Response(describe(person, replace(current, application=application)), status=status.HTTP_201_CREATED)


def check_for_bots(token):
    if not bot_check.is_on():
        return
    try:
        passed = bot_check.passed(token)
    except bot_check.Unavailable as error:
        logger.error('Applications: the bot check could not be confirmed: %s', error)
        raise Refused(503, 'bot_check_unavailable',
                      'We could not confirm the bot check just now. Please try again in a minute.')
    if not passed:
        raise Refused(400, 'bot_check_failed',
                      'The bot check did not go through. Wait for it to finish, then send again. '
                      'If you do not see one, reload the page.')


def already_open():
    return Refused(409, 'already_open', 'You already have an open application here.')


class AnswerSerializer(serializers.Serializer):
    question = serializers.IntegerField()
    answer = CleanTextField(allow_blank=True)


class AnswerView(ApplicationsView):
    """The applicant answers what staff asked, and the application goes back to staff."""

    def post(self, request, community):
        sent = AnswerSerializer(data=request.data)
        sent.is_valid(raise_exception=True)
        answer = sent.validated_data['answer']
        if not answer:
            raise Refused(400, 'answer_needs_fixing', 'Please write an answer first.')
        if len(answer) > MAX_ANSWER_LENGTH:
            raise Refused(400, 'answer_needs_fixing', f'Keep this to {MAX_ANSWER_LENGTH} characters or fewer.')

        with transaction.atomic():
            application = Application.objects.select_for_update().open().filter(
                community=community, discord_id=request.user.discord_id).first()
            question = application and application.waiting_question()
            # The id says which question they were reading, in case staff have asked another.
            if not question or question.pk != sent.validated_data['question']:
                raise Refused(409, 'question_changed',
                              'That question is not waiting for an answer any more. Reload the page to see where things stand.')
            question.answer = answer
            question.answered_at = timezone.now()
            question.save(update_fields=['answer', 'answered_at'])
            application.status = ApplicationStatus.IN_REVIEW
            application.save(update_fields=['status', 'updated_at'])
        return Response(describe(request.user, standing(community, request.user.discord_id)))


class WithdrawView(ApplicationsView):
    def post(self, request, community):
        now = timezone.now()
        # One update, so it cannot overwrite a decision staff make at the same moment.
        withdrawn = Application.objects.open().filter(
            community=community, discord_id=request.user.discord_id,
        ).update(status=ApplicationStatus.WITHDRAWN, closed_at=now, updated_at=now)
        if not withdrawn:
            raise Refused(409, 'nothing_open', 'You have no open application here. Reload the page to see where it stands.')
        return Response(describe(request.user, standing(community, request.user.discord_id)))
