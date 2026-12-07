from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from common.guest import client_ip, client_user_agent

from .container import comment_service
from .models import PushSubscription
from .push import public_key
from .serializers import (
    CommentCreateSerializer, CommentPreviewResultSerializer, CommentPreviewSerializer, CommentSerializer,
    PushEndpointSerializer, PushSubscriptionSerializer,
)
from .services import Author, CommentError, InvalidMarkup


def error_response(error: CommentError) -> Response:
    """400 {"field": ["message"]}; invalid markup also carries {"markup": {"code", "position"}}."""
    body = {error.field: [error.message]}
    if isinstance(error, InvalidMarkup):
        body['markup'] = {'code': error.code, 'position': error.position}
    return Response(body, status=status.HTTP_400_BAD_REQUEST)


class CommentPreviewView(APIView):
    """Validate and sanitize the text exactly as posting would; nothing is saved, no CAPTCHA needed."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'comment_preview'

    @extend_schema(
        request=CommentPreviewSerializer,
        responses={
            200: CommentPreviewResultSerializer,
            400: OpenApiResponse(description='{"text": ["message"], "markup": {"code", "position"}}'),
        },
    )
    def post(self, request):
        serializer = CommentPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            text = comment_service().preview(serializer.validated_data['text'])
        except CommentError as error:
            return error_response(error)
        return Response({'text': text})


class CommentCreateView(APIView):
    """Post a comment or a reply. Reading goes through GraphQL."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'comment_create'

    @extend_schema(
        request=CommentCreateSerializer,
        responses={
            201: CommentSerializer,
            400: OpenApiResponse(description='Field errors: {"field": ["message"]}; invalid markup also returns '
                                             '"markup": {"code", "position"}; a wrong CAPTCHA — "captcha"'),
            429: OpenApiResponse(description='Too many comments, try later'),
        },
    )
    def post(self, request):
        serializer = CommentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        author = Author(
            user=request.user if getattr(request.user, 'is_authenticated', False) else None,
            guest_key=request.guest_key,
            ip=client_ip(request),
            user_agent=client_user_agent(request),
        )
        try:
            comment = comment_service().create(serializer.to_new_comment(), author)
        except CommentError as error:
            return error_response(error)

        return Response(CommentSerializer(comment).data, status=status.HTTP_201_CREATED)


class PushView(APIView):
    """Notifications of replies on this device (Web Push)."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'push'

    @extend_schema(responses=inline_serializer('PushKey', {
        'public_key': serializers.CharField(help_text='applicationServerKey for pushManager.subscribe()'),
    }))
    def get(self, request):
        return Response({'public_key': public_key()})

    @extend_schema(request=PushSubscriptionSerializer, responses={204: None})
    def post(self, request):
        """Subscribe; again after signing in or out: the device then belongs to the new person."""
        serializer = PushSubscriptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = request.user if getattr(request.user, 'is_authenticated', False) else None
        PushSubscription.objects.update_or_create(endpoint=data['endpoint'], defaults={
            **data['keys'], 'user': user, 'guest_key': None if user else request.guest_key,
        })
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=PushEndpointSerializer, responses={204: None})
    def delete(self, request):
        serializer = PushEndpointSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # The address is a secret of the browser: knowing it is the permission
        PushSubscription.objects.filter(endpoint=serializer.validated_data['endpoint']).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
