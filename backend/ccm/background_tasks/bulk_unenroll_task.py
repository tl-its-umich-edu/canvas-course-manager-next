import asyncio
import logging

from asgiref.sync import async_to_sync
from canvasapi.enrollment import Enrollment
from canvasapi.section import Section
from django.contrib.auth import get_user_model
from django.db import DatabaseError, IntegrityError, transaction
from django.test import RequestFactory
from django.utils import timezone

from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.canvas_api.constants import MAX_CONCURRENCY, ROLE_TO_ENROLLMENT_TYPE
from backend.ccm.canvas_api.enroll_users import process_login_id
from canvasapi.exceptions import CanvasException
from backend.ccm.models import EnrollmentDeletionOutcome, EnrollmentSnapshot

logger = logging.getLogger(__name__)


def bulk_unenroll(
    course_id: int,
    section_id: int,
    exclusion_list: list[str],
    user_id: int,
    canvas_callback_url: str,
) -> None:
    request = RequestFactory().get(canvas_callback_url)
    request.user = get_user_model().objects.get(pk=user_id)
    request.build_absolute_uri = lambda path: canvas_callback_url
    try:
        canvas = CanvasCredentialManager().get_canvasapi_instance(request)
    except Exception as e:
        logger.error(
            f"Failed to get Canvas API instance for user {request.user.username}: {e}"
        )
        # TODO: add to error log for final email
        return
    section = Section(canvas._Canvas__requester, {"id": section_id})
    excluded = {process_login_id(entry).casefold() for entry in exclusion_list}
    created_at = timezone.now()

    targets = []
    try:
        for enrollment in section.get_enrollments(include=["user"], per_page=100):
            if (
                enrollment.course_id != course_id
                or enrollment.course_section_id != section_id
            ):
                logger.warning(
                    "Skipping enrollment %s: outside course %s, section %s.",
                    enrollment.id,
                    course_id,
                    section_id,
                )
                continue
            if not (
                enrollment.type == enrollment.role == ROLE_TO_ENROLLMENT_TYPE["student"]
            ):
                continue
            user = getattr(enrollment, "user", None) or {}
            login_id = user.get("login_id")
            if not login_id:
                logger.warning(
                    "Skipping enrollment %s in section %s: no readable login ID.",
                    enrollment.id,
                    section_id,
                )
                continue
            if login_id.casefold() not in excluded:
                targets.append(
                    (
                        enrollment,
                        EnrollmentSnapshot(
                            canvas_enrollment_id=enrollment.id,
                            login_id=login_id,
                            name=user["name"],
                            course_id=course_id,
                            section_id=section_id,
                            enrollment_state=enrollment.enrollment_state,
                            created_at=created_at,
                        ),
                    )
                )
    except (CanvasException, Exception) as e:
        logger.error(f"Failed to retrieve and build enrollment record: {e}")
        # TODO: add to error log for final email
        return

    try:
        # Saved one by one to return IDs on MySQL, and each outcome links to its snapshot.
        with transaction.atomic():
            for _, snapshot in targets:
                snapshot.save()
    except (DatabaseError, IntegrityError) as e:
        logger.error(f"Problematic database operation: {e}")
        # TODO: add to error log for final email
        return

    unenroll_targets(targets)


@async_to_sync
async def unenroll_targets(
    targets: list[tuple[Enrollment, EnrollmentSnapshot]],
) -> None:
    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    await asyncio.gather(
        *(
            unenroll_target(semaphore, enrollment, snapshot)
            for enrollment, snapshot in targets
        )
    )


async def unenroll_target(
    semaphore: asyncio.Semaphore, enrollment: Enrollment, snapshot: EnrollmentSnapshot
) -> None:
    try:
        async with semaphore:
            await asyncio.to_thread(enrollment.deactivate, "delete")
        outcome = {"success": True}
    except Exception as e:
        logger.error("Failed to unenroll enrollment %s: %s", enrollment.id, e)
        outcome = {"success": False, "failure_reason": str(e)}
    await EnrollmentDeletionOutcome.objects.acreate(
        enrollment_snapshot=snapshot, **outcome
    )
