import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from asgiref.sync import async_to_sync
from canvas_oauth.exceptions import MissingTokenError
from canvas_oauth.models import CanvasOAuth2Token
from canvasapi import Canvas
from canvasapi.course import Course
from canvasapi.enrollment import Enrollment
from canvasapi.exceptions import CanvasException, Forbidden, InvalidAccessToken, Unauthorized
from canvasapi.section import Section
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.db import transaction
from django.test import RequestFactory
from django.utils import timezone
from django_q.exceptions import TimeoutException

from backend.ccm.canvas_api.bulk_unenroll_summary import (
    SnapshotResult, SnapshotStatus, send_unenroll_summary,
)
from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.canvas_api.constants import (
    CANNOT_REMOVE_STUDENTS, CRASHED, INSUFFICIENT_SCOPES_ON_ACCESS_TOKEN, LOST_CONTACT, MAX_CONCURRENCY, NOT_ELIGIBLE,
    RATE_LIMIT_RETRY_DELAYS, REAUTHORIZE_ACCESS, ROLE_TO_ENROLLMENT_TYPE, SECTION_READ_FAILED, TIMED_OUT, UNCONFIRMED_REASON,
)
from backend.ccm.canvas_api.course_section_api_handler import is_credit_section
from backend.ccm.canvas_api.enroll_users import process_login_id
from backend.ccm.canvas_api.exceptions import CanvasAccessTokenException
from backend.ccm.models import EnrollmentDeletionOutcome, EnrollmentSnapshot

logger = logging.getLogger(__name__)

class JobStopped(Exception):
    pass


@dataclass
class DeletionResult:
    success: bool
    failure_reason: str = ''


@dataclass
class TargetEnrollment:
    enrollment: Enrollment
    snapshot: EnrollmentSnapshot
    delete_sent: bool = False
    result: DeletionResult | None = None


@dataclass
class UnenrollJobState:
    """
    What one Bulk Unenroll task knows so far. It is kept in memory, so the summary email
    can still be sent in case the database is the reason the task stopped.
    """
    course_id: int
    section_id: int
    user: User
    exclusions: list[str] = field(default_factory=list)
    targets: list[TargetEnrollment] = field(default_factory=list)
    unmatched_exclusions: list[str] | None = None  # None until the section's enrollments are read
    stop_reason: str = ''  # Set once; no new DELETE is sent after that


def bulk_unenroll(course_id: int, section_id: int, exclusion_list: list[str],
                  user_id: int, canvas_callback_url: str) -> None:
    """
    Django Q task: unenrolls a non-credit section's students, except the excluded ones,
    then emails the requester a summary, whether or not the run finished.
    """
    job_state = UnenrollJobState(course_id, section_id, get_user_model().objects.get(pk=user_id),
                                 exclusions=exclusion_list)
    # BaseException because Django Q's timeout is a SystemExit, which `except Exception` never sees.
    try:
        run_unenroll(job_state, canvas_callback_url)
    except BaseException as e:
        job_state.stop_reason = job_state.stop_reason or (TIMED_OUT if isinstance(e, TimeoutException) else CRASHED)
        send_summary(job_state)
        raise
    send_summary(job_state)


def run_unenroll(job_state: UnenrollJobState, canvas_callback_url: str) -> None:
    request = RequestFactory().get(canvas_callback_url)
    request.user = job_state.user
    request.build_absolute_uri = lambda path: canvas_callback_url
    try:
        canvas = CanvasCredentialManager().get_canvasapi_instance(request)
    except (MissingTokenError, CanvasAccessTokenException):
        logger.error(f"No usable Canvas token for user {job_state.user.username}")
        job_state.stop_reason = REAUTHORIZE_ACCESS
        raise
    excluded = {process_login_id(entry).casefold() for entry in job_state.exclusions}
    student_login_ids = set()
    created_at = timezone.now()

    try:
        section = find_section(canvas, job_state.course_id, job_state.section_id)
        # Only an explicit non-credit SIS ID passes; an omitted one means the requester can't read SIS IDs.
        if section is None or not hasattr(section, 'sis_section_id') or is_credit_section(section.sis_section_id):
            job_state.stop_reason = NOT_ELIGIBLE
            raise JobStopped(NOT_ELIGIBLE)
        for enrollment in section.get_enrollments(type=['StudentEnrollment'], include=['user'], per_page=100):
            if enrollment.course_id != job_state.course_id or enrollment.course_section_id != job_state.section_id:
                logger.warning('Skipping enrollment %s: outside course %s, section %s.', enrollment.id, job_state.course_id, job_state.section_id)
                continue
            if enrollment.role != ROLE_TO_ENROLLMENT_TYPE['student']:  # Custom roles built on Student are kept
                continue
            user = getattr(enrollment, 'user', None) or {}
            login_id = user.get('login_id')
            if not login_id:
                logger.warning('Skipping enrollment %s in section %s: no readable login ID.', enrollment.id, job_state.section_id)
                continue
            student_login_ids.add(login_id.casefold())
            if login_id.casefold() not in excluded:
                last_name, _, first_name = user['sortable_name'].partition(', ')
                job_state.targets.append(TargetEnrollment(enrollment, EnrollmentSnapshot(
                    canvas_enrollment_id=enrollment.id, login_id=login_id, first_name=first_name, last_name=last_name,
                    course_id=job_state.course_id, section_id=job_state.section_id, enrollment_state=enrollment.enrollment_state,
                    created_at=created_at,
                )))
    except JobStopped:
        logger.error('Section %s in course %s is not a non-credit section.', job_state.section_id, job_state.course_id)
        raise
    except Exception as e:
        logger.error(f"Failed to retrieve and build enrollment record: {e}")
        job_state.targets.clear()
        if is_access_rejected(e):
            job_state.stop_reason = REAUTHORIZE_ACCESS
            CanvasOAuth2Token.objects.filter(user=job_state.user).delete()
        else:
            job_state.stop_reason = SECTION_READ_FAILED
        raise
    job_state.unmatched_exclusions = [
        entry for entry in job_state.exclusions if process_login_id(entry).casefold() not in student_login_ids]

    save_snapshots(job_state, created_at)
    unenroll_targets(job_state)


def save_snapshots(job_state: UnenrollJobState, created_at: datetime) -> None:
    # MySQL's bulk insert returns no IDs, and each outcome links to its snapshot's ID, so read them back.
    with transaction.atomic():
        EnrollmentSnapshot.objects.bulk_create([target.snapshot for target in job_state.targets])
        ids = dict(EnrollmentSnapshot.objects.filter(
            course_id=job_state.course_id, section_id=job_state.section_id, created_at=created_at,
        ).values_list('canvas_enrollment_id', 'pk'))
    for target in job_state.targets:
        target.snapshot.pk = ids[target.snapshot.canvas_enrollment_id]


def find_section(canvas: Canvas, course_id: int, section_id: int) -> Section | None:
    # Lists the course's sections like the section picker does: GET /sections/:id is not in CCM's Canvas scopes.
    course = Course(canvas._Canvas__requester, {'id': course_id})
    return next((section for section in course.get_sections(per_page=100) if section.id == section_id), None)


def is_access_rejected(e: Exception) -> bool:
    return isinstance(e, InvalidAccessToken) or (
        isinstance(e, Unauthorized) and INSUFFICIENT_SCOPES_ON_ACCESS_TOKEN in str(e).lower())


@async_to_sync
async def unenroll_targets(job_state: UnenrollJobState) -> None:
    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    await asyncio.gather(*(unenroll_target(semaphore, job_state, target) for target in job_state.targets))
    if job_state.stop_reason:
        raise JobStopped(job_state.stop_reason)


async def unenroll_target(semaphore: asyncio.Semaphore, job_state: UnenrollJobState, target: TargetEnrollment) -> None:
    # The slot is held until the outcome is saved, so a crash leaves at most MAX_CONCURRENCY unconfirmed deletes.
    async with semaphore:
        if job_state.stop_reason:
            target.result = DeletionResult(success=False, failure_reason=not_attempted_reason(job_state.stop_reason))
        else:
            target.delete_sent = True
            try:
                await delete_enrollment(job_state, target.enrollment)
                target.result = DeletionResult(success=True)
            except CanvasException as e:
                logger.error('Failed to unenroll enrollment %s: %s', target.enrollment.id, e)
                target.result = DeletionResult(success=False, failure_reason=str(e))
                await stop_if_access_rejected(job_state, e)
            except Exception as e:
                # Canvas never answered (dropped connection, read timeout), so it may have deleted the student.
                # No outcome row is saved, which is how the database shows an unconfirmed delete. Stop sending
                # more, so unconfirmed deletes stay within MAX_CONCURRENCY.
                logger.error('No answer from Canvas for enrollment %s: %s', target.enrollment.id, e)
                job_state.stop_reason = job_state.stop_reason or LOST_CONTACT
                return
        try:
            await EnrollmentDeletionOutcome.objects.acreate(
                enrollment_snapshot=target.snapshot, success=target.result.success,
                failure_reason=target.result.failure_reason)
        except Exception:
            # Set before this slot is released, so a waiting target sees it and sends no new DELETE.
            job_state.stop_reason = job_state.stop_reason or CRASHED
            raise


async def delete_enrollment(job_state: UnenrollJobState, enrollment: Enrollment) -> None:
    for delay in (*RATE_LIMIT_RETRY_DELAYS, None):
        try:
            await asyncio.to_thread(enrollment.deactivate, 'delete')
            return
        except Forbidden as e:
            # canvasapi raises RateLimitExceeded only for a 429; Canvas also sends rate limits as a plain 403.
            if 'rate limit exceeded' not in str(e).lower() or delay is None:
                raise
            await asyncio.sleep(delay + secrets.randbelow(1000) / 1000)  # backoff + up to 1s of jitter
            if job_state.stop_reason:
                raise  # Another target stopped the job while this one waited.


async def stop_if_access_rejected(job_state: UnenrollJobState, e: Exception) -> None:
    if is_access_rejected(e):
        job_state.stop_reason = job_state.stop_reason or REAUTHORIZE_ACCESS
        await CanvasOAuth2Token.objects.filter(user=job_state.user).adelete()
    elif isinstance(e, Unauthorized):
        job_state.stop_reason = job_state.stop_reason or CANNOT_REMOVE_STUDENTS


def not_attempted_reason(stop_reason: str) -> str:
    return f'Not attempted: {stop_reason}'


def snapshot_result(target: TargetEnrollment, stop_reason: str) -> SnapshotResult:
    if target.result is None:
        if target.delete_sent:
            return SnapshotResult(target.snapshot, SnapshotStatus.UNCONFIRMED, UNCONFIRMED_REASON)
        return SnapshotResult(target.snapshot, SnapshotStatus.NOT_ATTEMPTED, not_attempted_reason(stop_reason))
    if target.result.success:
        return SnapshotResult(target.snapshot, SnapshotStatus.UNENROLLED)
    status = SnapshotStatus.FAILED if target.delete_sent else SnapshotStatus.NOT_ATTEMPTED
    return SnapshotResult(target.snapshot, status, target.result.failure_reason)


def send_summary(job_state: UnenrollJobState) -> None:
    if not job_state.user.email:
        logger.warning('User %s has no email address, so the unenroll summary for course %s, section %s cannot be sent.',
                       job_state.user.username, job_state.course_id, job_state.section_id)
        return
    send_unenroll_summary(
        job_state.user.email.lower(), job_state.course_id, job_state.section_id,
        [snapshot_result(target, job_state.stop_reason) for target in job_state.targets],
        job_state.exclusions, job_state.unmatched_exclusions, job_state.stop_reason)
