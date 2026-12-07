from datetime import datetime

from django.urls import reverse
from django_q.tasks import async_task
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import authentication, permissions, serializers, status
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_tracking.mixins import LoggingMixin

from backend.ccm.background_tasks.bulk_unenroll_task import record_target_enrollments
from .canvasapi_serializer import BulkUnenrollRequestSerializer
from .exceptions import CanvasErrorHandler


class BulkUnenrollView(LoggingMixin, APIView):
    logging_methods = ['POST']
    authentication_classes = [authentication.SessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser]
    serializer_class = BulkUnenrollRequestSerializer

    @extend_schema(
        summary='Record the target enrollments for Bulk Unenroll',
        responses=inline_serializer('BulkUnenrollTask', {'task_id': serializers.CharField()}),
    )
    def post(self, request: Request, course_id: int) -> Response:
        if course_id != request.session.get('course', {}).get('id'):
            return Response({'message': 'Submit from the course where CCM was launched.'},
                            status=status.HTTP_403_FORBIDDEN)

        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            errors = CanvasErrorHandler()
            errors.handle_serializer_errors(serializer.errors, str(request.data), status.HTTP_400_BAD_REQUEST)
            return Response(errors.to_dict(), status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        timestamp = datetime.now().strftime('%Y/%m/%d-%H:%M:%S-%f')
        try:
            task_id = async_task(
                record_target_enrollments, course_id=course_id, section_id=data['sectionId'],
                exclusion_list=data['exclusionList'], user_id=request.user.pk,
                canvas_callback_url=request.build_absolute_uri(reverse('canvas-oauth-callback')),
                task_name=f"c{course_id}-s{data['sectionId']}-unenroll-{timestamp}",
            )
        except Exception as exc:
            errors = CanvasErrorHandler()
            errors.django_q_task_error(exc, str(request.data))
            return Response(errors.to_dict(), status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({'task_id': task_id})
