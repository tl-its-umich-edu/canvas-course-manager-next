import logging

from canvasapi.section import Section
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.utils import timezone

from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.canvas_api.constants import ROLE_TO_ENROLLMENT_TYPE
from backend.ccm.canvas_api.enroll_users import process_login_id
from backend.ccm.models import EnrollmentSnapshot

logger = logging.getLogger(__name__)


def record_target_enrollments(course_id: int, section_id: int, exclusion_list: list[str],
                              user_id: int, canvas_callback_url: str) -> None:
    request = RequestFactory().get(canvas_callback_url)
    request.user = get_user_model().objects.get(pk=user_id)
    request.build_absolute_uri = lambda path: canvas_callback_url
    canvas = CanvasCredentialManager().get_canvasapi_instance(request)
    section = Section(canvas._Canvas__requester, {'id': section_id})
    excluded = {process_login_id(entry).casefold() for entry in exclusion_list}
    created_at = timezone.now()

    snapshots = []
    for enrollment in section.get_enrollments(include=['user'], per_page=100):
        if enrollment.course_id != course_id or enrollment.course_section_id != section_id:
            logger.warning('Skipping enrollment %s: outside course %s, section %s.', enrollment.id, course_id, section_id)
            continue
        if not (enrollment.type == enrollment.role == ROLE_TO_ENROLLMENT_TYPE['student']):
            continue
        user = getattr(enrollment, 'user', None) or {}
        login_id = user.get('login_id')
        if not login_id:
            logger.warning('Skipping enrollment %s in section %s: no readable login ID.', enrollment.id, section_id)
            continue
        if login_id.casefold() not in excluded:
            snapshots.append(EnrollmentSnapshot(
                canvas_enrollment_id=enrollment.id, login_id=login_id, name=user['name'],
                course_id=course_id, section_id=section_id, enrollment_state=enrollment.enrollment_state,
                created_at=created_at,
            ))

    EnrollmentSnapshot.objects.bulk_create(snapshots)
