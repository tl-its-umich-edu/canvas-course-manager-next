import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime

from asgiref.sync import async_to_sync
from canvas_oauth.exceptions import MissingTokenError
from canvas_oauth.models import CanvasOAuth2Token
from canvasapi import Canvas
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
    CANNOT_REMOVE_STUDENTS, CRASHED, INSUFFICIENT_SCOPES_ON_ACCESS_TOKEN, LOST_CONTACT, MAX_CONCURRENCY,
    RATE_LIMIT_RETRY_DELAYS, REAUTHORIZE_ACCESS, ROLE_TO_ENROLLMENT_TYPE, SECTION_READ_FAILED, TIMED_OUT, UNCONFIRMED_REASON,
)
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
    """What one Bulk Unenroll task knows, kept in memory."""
    
    course_id: int
    section_id: int
    user: User
    exclusions: list[str] = field(default_factory=list)
    targets: list[TargetEnrollment] = field(default_factory=list)
    unmatched_exclusions: list[str] | None = None  # None until the section's enrollments are read
    stop_reason: str = ''  # Set once; no new DELETE is sent after that


def bulk_unenroll(course_id: int, section_id: int, exclusion_list: list[str],
                  user_id: int, canvas_callback_url: str) -> None:
    """Django Q task: unenroll a section's students except the excluded ones, then email the requester."""
    job_state = UnenrollJobState(course_id, section_id, get_user_model().objects.get(pk=user_id),
                                 exclusions=exclusion_list)
    start_time = time.perf_counter()
    # BaseException because Django Q's timeout is a SystemExit, which `except Exception` never sees.
    try:
        run_unenroll(job_state, canvas_callback_url)
    except BaseException as e:
        job_state.stop_reason = job_state.stop_reason or (TIMED_OUT if isinstance(e, TimeoutException) else CRASHED)
        send_summary(job_state)
        raise
    else:
        send_summary(job_state)
    finally:
        logger.info('Bulk unenroll of section %s: %s targets, total %.1fs', section_id, len(job_state.targets),
                    time.perf_counter() - start_time)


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
    created_at = timezone.now()
    read_start_time = time.perf_counter()
    try:
        add_targets(job_state, canvas, created_at)
    except Exception as e:
        logger.error(f"Failed to retrieve and build enrollment record: {e}")
        job_state.targets.clear()
        if is_access_rejected(e):
            job_state.stop_reason = REAUTHORIZE_ACCESS
            CanvasOAuth2Token.objects.filter(user=job_state.user).delete()
        else:
            job_state.stop_reason = SECTION_READ_FAILED
        raise
    finally:
        logger.info('Bulk unenroll of section %s: reading enrollments took %.1fs', job_state.section_id,
                    time.perf_counter() - read_start_time)

    save_snapshots(job_state, created_at)
    deletes_start_time = time.perf_counter()
    try:
        unenroll_targets(job_state)
    except TimeoutException:
        # Stop new DELETEs before spending time on the save.
        job_state.stop_reason = job_state.stop_reason or TIMED_OUT
        for target in job_state.targets:
            if not target.delete_sent:
                target.result = DeletionResult(success=False, failure_reason=not_attempted_reason(job_state.stop_reason))
        raise
    finally:
        logger.info('Bulk unenroll of section %s: deletes took %.1fs', job_state.section_id,
                    time.perf_counter() - deletes_start_time)
        save_outcomes(job_state)


def add_targets(job_state: UnenrollJobState, canvas: Canvas, created_at: datetime) -> None:
    """Add the section's students to unenroll to the job state, and record the unmatched exclusions."""
    excluded = {process_login_id(entry).casefold() for entry in job_state.exclusions}
    student_login_ids = set()
    seen_enrollment_ids = set()
    section = Section(canvas._Canvas__requester, {'id': job_state.section_id})
    for enrollment in section.get_enrollments(type=['StudentEnrollment'], include=['user'], per_page=100):
        if enrollment.course_id != job_state.course_id or enrollment.course_section_id != job_state.section_id:
            logger.warning('Skipping enrollment %s: outside course %s, section %s.', enrollment.id, job_state.course_id, job_state.section_id)
            continue
        if enrollment.id in seen_enrollment_ids:  # Canvas can repeat an enrollment across pages
            continue
        seen_enrollment_ids.add(enrollment.id)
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
    job_state.unmatched_exclusions = [
        entry for entry in job_state.exclusions if process_login_id(entry).casefold() not in student_login_ids]


def save_snapshots(job_state: UnenrollJobState, created_at: datetime) -> None:
    # MySQL's bulk insert returns no IDs, and each outcome links to its snapshot's ID, so read them back.
    with transaction.atomic():
        EnrollmentSnapshot.objects.bulk_create([target.snapshot for target in job_state.targets])
        ids = dict(EnrollmentSnapshot.objects.filter(
            course_id=job_state.course_id, section_id=job_state.section_id, created_at=created_at,
        ).values_list('canvas_enrollment_id', 'pk'))
    for target in job_state.targets:
        target.snapshot.pk = ids[target.snapshot.canvas_enrollment_id]


def save_outcomes(job_state: UnenrollJobState) -> None:
    # A target with no result gets no row, which is how the database shows an unconfirmed DELETE.
    not_unenrolled = [t.enrollment.id for t in job_state.targets if not (t.result and t.result.success)]
    logger.info('Section %s: %s of %s unenrolled. Enrollments not confirmed unenrolled: %s', job_state.section_id,
                len(job_state.targets) - len(not_unenrolled), len(job_state.targets), not_unenrolled)
    EnrollmentDeletionOutcome.objects.bulk_create([
        EnrollmentDeletionOutcome(enrollment_snapshot=t.snapshot, success=t.result.success,
                                  failure_reason=t.result.failure_reason)
        for t in job_state.targets if t.result])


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
    async with semaphore:
        if job_state.stop_reason:
            target.result = DeletionResult(success=False, failure_reason=not_attempted_reason(job_state.stop_reason))
            return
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
            # No result is set, which makes it unconfirmed. Stop sending more.
            logger.error('No answer from Canvas for enrollment %s: %s', target.enrollment.id, e)
            job_state.stop_reason = job_state.stop_reason or LOST_CONTACT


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
