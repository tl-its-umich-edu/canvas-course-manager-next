import asyncio
import logging
import secrets
from dataclasses import dataclass, field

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
    FAILED, NOT_ATTEMPTED, UNCONFIRMED, UNENROLLED, SnapshotResult, send_unenroll_summary,
)
from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.canvas_api.constants import INSUFFICIENT_SCOPES_ON_ACCESS_TOKEN, MAX_CONCURRENCY, ROLE_TO_ENROLLMENT_TYPE
from backend.ccm.canvas_api.course_section_api_handler import is_credit_section
from backend.ccm.canvas_api.enroll_users import process_login_id
from backend.ccm.canvas_api.exceptions import CanvasAccessTokenException
from backend.ccm.models import EnrollmentDeletionOutcome, EnrollmentSnapshot

logger = logging.getLogger(__name__)

RATE_LIMIT_RETRY_DELAYS = (1, 2, 4)
RENEW_ACCESS = "CCM's Canvas access for your account needs renewing. Relaunch CCM from the course, then resubmit."
CANNOT_REMOVE_STUDENTS = "Your Canvas role in this course can't remove students. Reply to this email for help."
SECTION_READ_FAILED = ("No students were unenrolled: Canvas couldn't list the section's enrollments. "
                       "Resubmit; if it fails again, reply to this email.")
CRASHED = 'CCM hit an error and stopped. Resubmit to unenroll the remaining students.'
TIMED_OUT = 'CCM stopped at its 15-minute limit. Resubmit to unenroll the remaining students.'
NOT_ELIGIBLE = ("No students were unenrolled: only non-credit sections can be bulk unenrolled, and this one is an official "
                "MPathways section or CCM couldn't confirm it isn't.")
LOST_CONTACT = 'CCM lost contact with Canvas and stopped. Resubmit to unenroll the remaining students.'
UNCONFIRMED_REASON = 'CCM stopped before confirming deletion. The student may already be unenrolled.'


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
class UnenrollJob:
    course_id: int
    section_id: int
    user: User
    targets: list[TargetEnrollment] = field(default_factory=list)
    unmatched_exclusions: list[str] = field(default_factory=list)
    stop_reason: str = ''


def bulk_unenroll(course_id: int, section_id: int, exclusion_list: list[str],
                  user_id: int, canvas_callback_url: str) -> None:
    job = UnenrollJob(course_id, section_id, get_user_model().objects.get(pk=user_id))
    # BaseException because Django Q's timeout is a SystemExit, which `except Exception` never sees.
    try:
        run_unenroll(job, exclusion_list, canvas_callback_url)
    except BaseException as e:
        job.stop_reason = job.stop_reason or (TIMED_OUT if isinstance(e, TimeoutException) else CRASHED)
        send_summary(job)
        raise
    send_summary(job)


def run_unenroll(job: UnenrollJob, exclusion_list: list[str], canvas_callback_url: str) -> None:
    request = RequestFactory().get(canvas_callback_url)
    request.user = job.user
    request.build_absolute_uri = lambda path: canvas_callback_url
    try:
        canvas = CanvasCredentialManager().get_canvasapi_instance(request)
    except (MissingTokenError, CanvasAccessTokenException):
        logger.error(f"No usable Canvas token for user {job.user.username}")
        job.stop_reason = RENEW_ACCESS
        raise
    excluded = {process_login_id(entry).casefold() for entry in exclusion_list}
    student_login_ids = set()
    created_at = timezone.now()

    try:
        section = find_section(canvas, job.course_id, job.section_id)
        # Only an explicit non-credit SIS ID passes; an omitted one means the requester can't read SIS IDs.
        if section is None or not hasattr(section, 'sis_section_id') or is_credit_section(section.sis_section_id):
            job.stop_reason = NOT_ELIGIBLE
            raise JobStopped(NOT_ELIGIBLE)
        for enrollment in section.get_enrollments(include=['user'], per_page=100):
            if enrollment.course_id != job.course_id or enrollment.course_section_id != job.section_id:
                logger.warning('Skipping enrollment %s: outside course %s, section %s.', enrollment.id, job.course_id, job.section_id)
                continue
            if not (enrollment.type == enrollment.role == ROLE_TO_ENROLLMENT_TYPE['student']):
                continue
            user = getattr(enrollment, 'user', None) or {}
            login_id = user.get('login_id')
            if not login_id:
                logger.warning('Skipping enrollment %s in section %s: no readable login ID.', enrollment.id, job.section_id)
                continue
            student_login_ids.add(login_id.casefold())
            if login_id.casefold() not in excluded:
                last_name, _, first_name = user['sortable_name'].partition(', ')
                job.targets.append(TargetEnrollment(enrollment, EnrollmentSnapshot(
                    canvas_enrollment_id=enrollment.id, login_id=login_id, name=user['name'],
                    first_name=first_name, last_name=last_name,
                    course_id=job.course_id, section_id=job.section_id, enrollment_state=enrollment.enrollment_state,
                    created_at=created_at,
                )))
    except JobStopped:
        logger.error('Section %s in course %s is not a non-credit section.', job.section_id, job.course_id)
        raise
    except Exception as e:
        logger.error(f"Failed to retrieve and build enrollment record: {e}")
        job.targets.clear()
        if is_access_rejected(e):
            job.stop_reason = RENEW_ACCESS
            CanvasOAuth2Token.objects.filter(user=job.user).delete()
        else:
            job.stop_reason = SECTION_READ_FAILED
        raise
    job.unmatched_exclusions = [entry for entry in exclusion_list if process_login_id(entry).casefold() not in student_login_ids]

    # Saved one by one to return IDs on MySQL, and each outcome links to its snapshot.
    with transaction.atomic():
        for target in job.targets:
            target.snapshot.save()

    unenroll_targets(job)


def find_section(canvas: Canvas, course_id: int, section_id: int) -> Section | None:
    # Lists the course's sections like the section picker does: GET /sections/:id is not in CCM's Canvas scopes.
    course = Course(canvas._Canvas__requester, {'id': course_id})
    return next((section for section in course.get_sections(per_page=100) if section.id == section_id), None)


def is_access_rejected(e: Exception) -> bool:
    return isinstance(e, InvalidAccessToken) or (
        isinstance(e, Unauthorized) and INSUFFICIENT_SCOPES_ON_ACCESS_TOKEN in str(e).lower())


@async_to_sync
async def unenroll_targets(job: UnenrollJob) -> None:
    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    await asyncio.gather(*(unenroll_target(semaphore, job, target) for target in job.targets))
    if job.stop_reason:
        raise JobStopped(job.stop_reason)


async def unenroll_target(semaphore: asyncio.Semaphore, job: UnenrollJob, target: TargetEnrollment) -> None:
    # The slot is held until the outcome is saved, so a crash leaves at most MAX_CONCURRENCY unconfirmed deletes.
    async with semaphore:
        if job.stop_reason:
            target.result = DeletionResult(success=False, failure_reason=not_attempted_reason(job.stop_reason))
        else:
            target.delete_sent = True
            try:
                await delete_enrollment(job, target.enrollment)
                target.result = DeletionResult(success=True)
            except CanvasException as e:
                logger.error('Failed to unenroll enrollment %s: %s', target.enrollment.id, e)
                target.result = DeletionResult(success=False, failure_reason=str(e))
                await stop_if_access_rejected(job, e)
            except Exception as e:
                # Canvas never answered (dropped connection, read timeout), so it may have deleted the student.
                # No outcome row is saved, which is how the database shows an unconfirmed delete. Stop sending
                # more, so unconfirmed deletes stay within MAX_CONCURRENCY.
                logger.error('No answer from Canvas for enrollment %s: %s', target.enrollment.id, e)
                job.stop_reason = job.stop_reason or LOST_CONTACT
                return
        try:
            await EnrollmentDeletionOutcome.objects.acreate(
                enrollment_snapshot=target.snapshot, success=target.result.success,
                failure_reason=target.result.failure_reason)
        except Exception:
            # Set before this slot is released, so a waiting target sees it and sends no new DELETE.
            job.stop_reason = job.stop_reason or CRASHED
            raise


async def delete_enrollment(job: UnenrollJob, enrollment: Enrollment) -> None:
    rate_limited = None
    for delay in (*RATE_LIMIT_RETRY_DELAYS, None):
        if rate_limited and job.stop_reason:
            raise rate_limited  # Another target stopped the job while this one waited.
        try:
            await asyncio.to_thread(enrollment.deactivate, 'delete')
            return
        except Forbidden as e:
            # canvasapi raises RateLimitExceeded only for a 429; Canvas also sends rate limits as a plain 403.
            if 'rate limit exceeded' not in str(e).lower() or delay is None:
                raise
            rate_limited = e
        await asyncio.sleep(delay + secrets.randbelow(1000) / 1000)  # backoff + up to 1s of jitter


async def stop_if_access_rejected(job: UnenrollJob, e: Exception) -> None:
    if is_access_rejected(e):
        job.stop_reason = job.stop_reason or RENEW_ACCESS
        await CanvasOAuth2Token.objects.filter(user=job.user).adelete()
    elif isinstance(e, Unauthorized):
        job.stop_reason = job.stop_reason or CANNOT_REMOVE_STUDENTS


def not_attempted_reason(stop_reason: str) -> str:
    return f'Not attempted: {stop_reason}'


def snapshot_result(target: TargetEnrollment, stop_reason: str) -> SnapshotResult:
    if target.result is None:
        if target.delete_sent:
            return SnapshotResult(target.snapshot, UNCONFIRMED, UNCONFIRMED_REASON)
        return SnapshotResult(target.snapshot, NOT_ATTEMPTED, not_attempted_reason(stop_reason))
    if target.result.success:
        return SnapshotResult(target.snapshot, UNENROLLED)
    return SnapshotResult(target.snapshot, FAILED if target.delete_sent else NOT_ATTEMPTED, target.result.failure_reason)


def send_summary(job: UnenrollJob) -> None:
    if not job.user.email:
        logger.warning('User %s has no email address, so the unenroll summary for course %s, section %s cannot be sent.',
                       job.user.username, job.course_id, job.section_id)
        return
    send_unenroll_summary(
        job.user.email.lower(), job.course_id, job.section_id,
        [snapshot_result(target, job.stop_reason) for target in job.targets], job.unmatched_exclusions, job.stop_reason)
