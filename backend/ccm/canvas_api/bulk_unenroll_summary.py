import csv
import html
import io
from dataclasses import dataclass
from enum import StrEnum

from django.conf import settings

from backend.ccm.canvas_api.email_users import send_email
from backend.ccm.models import EnrollmentSnapshot


class SnapshotStatus(StrEnum):
    UNENROLLED = 'unenrolled'
    FAILED = 'failed'
    UNCONFIRMED = 'unconfirmed'
    NOT_ATTEMPTED = 'not attempted'


@dataclass
class SnapshotResult:
    snapshot: EnrollmentSnapshot
    status: SnapshotStatus
    reason: str = ''


def safe_cell(value: str) -> str:
    # A leading = + - @ (or tab/CR) makes spreadsheet apps run the cell as a formula.
    return f"'{value}" if value.startswith(('=', '+', '-', '@', '\t', '\r')) else value


def build_csv(header: list[str], rows: list[list]) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    writer.writerows(rows)
    return output.getvalue()


def successful_csv(results: list[SnapshotResult]) -> str:
    return build_csv(['LOGIN_ID', 'ROLE', 'SECTION_ID', 'FIRST_NAME', 'LAST_NAME'], [
        [r.snapshot.login_id, 'student', r.snapshot.section_id,
         safe_cell(r.snapshot.first_name), safe_cell(r.snapshot.last_name)]
        for r in results if r.status == SnapshotStatus.UNENROLLED])


def failed_csv(results: list[SnapshotResult]) -> str:
    return build_csv(['LOGIN_ID', 'SECTION_ID', 'FIRST_NAME', 'LAST_NAME', 'OUTCOME', 'REASON'], [
        [safe_cell(r.snapshot.login_id), r.snapshot.section_id, safe_cell(r.snapshot.first_name),
         safe_cell(r.snapshot.last_name), r.status, safe_cell(r.reason)]
        for r in results if r.status != SnapshotStatus.UNENROLLED])


def exclusion_lines(exclusions: list[str], unmatched: list[str] | None) -> list[str]:
    if unmatched is None:  # The section was never read
        return []
    matched = [entry for entry in exclusions if entry not in unmatched]
    groups = (('Exclusions that matched a student', matched), ('Exclusions that matched NO student', unmatched))
    return [f"{label}: {html.escape(', '.join(entries))}" for label, entries in groups if entries]


def send_unenroll_summary(to_email: str, course_id: int, section_id: int, results: list[SnapshotResult],
                          exclusions: list[str], unmatched_exclusions: list[str] | None,
                          stop_reason: str = '') -> None:
    total = len(results)
    counts = {status: sum(r.status == status for r in results) for status in SnapshotStatus}
    unenrolled = counts[SnapshotStatus.UNENROLLED]
    course_link = f"<a href='https://{settings.CANVAS_OAUTH_CANVAS_DOMAIN}/courses/{course_id}'>{course_id}</a>"

    prefix = 'Stopped early: for' if stop_reason else 'For'
    subject = f'{prefix} course {course_id}, section {section_id}, '
    if total:
        problems = ', '.join(f'{counts[s]} {s}' for s in SnapshotStatus if s != SnapshotStatus.UNENROLLED and counts[s])
        subject += f'{unenrolled}/{total} students unenrolled' + (f' ({problems})' if problems else '')
    else:
        subject += 'no students were unenrolled'

    lines = [stop_reason] if stop_reason else []
    if total:
        lines.append(f'{unenrolled} of {total} students were unenrolled from section {section_id} in course {course_link}.')
        if unenrolled < total:
            lines.append(f"{total - unenrolled} couldn't be unenrolled. Reasons are in the failed_ CSV.")
    elif not stop_reason:
        lines.append(f'No students were left to unenroll in section {section_id} in course {course_link}.')
    lines.extend(exclusion_lines(exclusions, unmatched_exclusions))
    if unenrolled:
        lines.append('If you need to re-add these students, remove any unnecessary rows from the successful_ CSV, '
                     'then upload it in Add U-M Users > Multiple sections.')

    suffix = f'course_{course_id}_section_{section_id}.csv'
    attachments = [(f'{name}_unenrollments_{suffix}', content, 'text/csv') for name, content in (
        ('successful', successful_csv(results) if unenrolled else ''),
        ('failed', failed_csv(results) if unenrolled < total else ''),
    ) if content]
    send_email(to_email=to_email, subject=subject, body=''.join(f'<p>{line}</p>' for line in lines),
               attachments=attachments)
