from datetime import datetime
from http import HTTPStatus

from django.urls import reverse
from django_q.tasks import async_task
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import authentication, permissions, serializers
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_tracking.mixins import LoggingMixin

from backend.ccm.background_tasks.bulk_unenroll_task import bulk_unenroll
from .canvasapi_serializer import BulkUnenrollRequestSerializer
from .exceptions import CanvasErrorHandler


class BulkUnenrollView(LoggingMixin, APIView):
    logging_methods = ['POST']
    authentication_classes = [authentication.SessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser]
    serializer_class = BulkUnenrollRequestSerializer

    def __init__(self):
        self.canvas_error = CanvasErrorHandler()
        super().__init__()

    @extend_schema(
        summary="Unenroll a section's Student enrollments, except the exclusion list",
        responses=inline_serializer('BulkUnenrollTask', {'task_id': serializers.CharField()}),
    )
    def post(self, request: Request, course_id: int) -> Response:
        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            self.canvas_error.handle_serializer_errors(serializer.errors, str(request.data))
            error_response = self.canvas_error.to_dict()
            return Response(error_response, status=error_response.get('statusCode'))

        data = serializer.validated_data
        timestamp = datetime.now().strftime('%Y/%m/%d-%H:%M:%S-%f')
        try:
            task_id = async_task(
                bulk_unenroll, course_id=course_id, section_id=data['sectionId'],
                exclusion_list=data['exclusionList'], user_id=request.user.pk,
                canvas_callback_url=request.build_absolute_uri(reverse('canvas-oauth-callback')),
                task_name=f"c{course_id}-s{data['sectionId']}-unenroll-{timestamp}",
            )
            return Response({'task_id': task_id}, status=HTTPStatus.OK)
        except Exception as exc:
            self.canvas_error.django_q_task_error(exc, str(request.data))
            error_response = self.canvas_error.to_dict()
            return Response(error_response, status=error_response.get('statusCode'))
