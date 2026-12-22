import asyncio
import csv
import io
import secrets
import threading
import time
from ast import literal_eval
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

import requests
from canvas_oauth.exceptions import MissingTokenError
from canvas_oauth.models import CanvasOAuth2Token
from canvasapi import Canvas
from canvasapi.exceptions import CanvasException, Forbidden, InvalidAccessToken, RateLimitExceeded, Unauthorized
from django.contrib.auth import get_user_model
from django.core import mail
from django.db import DatabaseError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django_q.conf import Conf
from django_q.models import Task
from django_q.timeout import TimeoutHandler
from rest_framework.test import APITestCase
from rest_framework_tracking.models import APIRequestLog

from backend.ccm.background_tasks.bulk_unenroll_task import bulk_unenroll
from backend.ccm.canvas_api.bulk_unenroll_summary import SnapshotResult, SnapshotStatus, send_unenroll_summary
from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.canvas_api.constants import NOT_ELIGIBLE, REAUTHORIZE_ACCESS
from backend.ccm.canvas_api.exceptions import CanvasAccessTokenException
from backend.ccm.models import EnrollmentDeletionOutcome, EnrollmentSnapshot


def enrollment(pk, login_id, **fields):
    return {
        'id': pk, 'type': 'StudentEnrollment', 'role': 'StudentEnrollment',
        'course_id': 10, 'course_section_id': 20, 'enrollment_state': 'active',
        'user': {'login_id': login_id, 'name': f'Student {pk}', 'sortable_name': f'Student, {pk}'}, **fields,
    }


class BulkUnenrollTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='requester', email='Requester@umich.edu')
        self.client.force_login(self.user)
        self.url = reverse('bulkUnenroll', args=[10])

        canvas = Canvas('https://canvas.example', 'fake-token')
        self.canvas_request = self.enterContext(patch.object(canvas._Canvas__requester, 'request'))
        self.credentials = self.enterContext(patch.object(
            CanvasCredentialManager, 'get_canvasapi_instance', return_value=canvas,
        ))
        self.enterContext(patch.object(Conf, 'SYNC', True))
        self.enterContext(override_settings(EMAIL_DEBUG=False))
        self.pages = []
        self.section = {'id': 20, 'course_id': 10, 'sis_section_id': None}
        self.failing_delete_endpoints = set()
        self.canvas_request.side_effect = self.fake_canvas_request

    def fake_canvas_request(self, method, endpoint, **kwargs):
        if method == 'GET':
            if endpoint == 'courses/10/sections':
                return Mock(links={}, json=lambda: [self.section] if self.section else [])
            return self.pages.pop(0)
        if endpoint in self.failing_delete_endpoints:
            raise CanvasException('Enrollment cannot be deleted')
        return Mock(json=dict)

    def outcomes(self):
        return list(EnrollmentDeletionOutcome.objects.order_by('enrollment_snapshot__canvas_enrollment_id').values_list(
            'enrollment_snapshot__canvas_enrollment_id', 'success', 'failure_reason'))

    def test_submit_unenrolls_only_targets_and_logs_original_request(self):
        self.pages = [
            Mock(links={'next': {'url': 'https://canvas.example/api/v1/sections/20/enrollments?page=2'}},
                 json=lambda: [
                     enrollment(1, 'Keeper'), enrollment(2, 'ANN'), enrollment(3, 'pat+example.org'),
                     enrollment(4, 'faculty', type='TeacherEnrollment', role='TeacherEnrollment'),
                     enrollment(5, 'custom', role='Custom Student'), enrollment(6, None),
                     enrollment(7, 'target'),
                 ]),
            Mock(links={}, json=lambda: [enrollment(8, 'other+example.org', enrollment_state='invited')]),
        ]
        body = {'sectionId': 20, 'exclusionList': ['KEEPER', 'Ann@Med.UMICH.EDU', 'Pat@Example.org']}
        before = timezone.now()
        with self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='WARNING') as logs:
            response = self.client.post(self.url, body, format='json')
        self.assertIn('no readable login ID', logs.output[0])

        self.assertEqual(response.status_code, 200)
        task = Task.objects.get(pk=response.json()['task_id'])
        self.assertTrue(task.success)
        self.assertTrue(task.name.startswith('c10-s20-unenroll-'))
        self.assertEqual(self.credentials.call_args.args[0].user, self.user)
        calls = self.canvas_request.call_args_list
        self.assertEqual([call.args for call in calls[:3]], [
            ('GET', 'courses/10/sections'), ('GET', 'sections/20/enrollments'), ('GET', 'sections/20/enrollments?page=2'),
        ])
        self.assertIn(('include[]', 'user'), calls[1].kwargs['_kwargs'])
        self.assertIn(('type[]', 'StudentEnrollment'), calls[1].kwargs['_kwargs'])
        self.assertCountEqual([(call.args, call.kwargs['_kwargs']) for call in calls[3:]], [
            (('DELETE', 'courses/10/enrollments/7'), [('task', 'delete')]),
            (('DELETE', 'courses/10/enrollments/8'), [('task', 'delete')]),
        ])
        self.assertEqual(list(EnrollmentSnapshot.objects.order_by('canvas_enrollment_id').values_list(
            'canvas_enrollment_id', 'login_id', 'course_id', 'section_id', 'enrollment_state',
        )), [(7, 'target', 10, 20, 'active'), (8, 'other+example.org', 10, 20, 'invited')])
        created_times = set(EnrollmentSnapshot.objects.values_list('created_at', flat=True))
        self.assertEqual(len(created_times), 1)
        self.assertGreaterEqual(created_times.pop(), before)
        self.assertEqual(self.outcomes(), [(7, True, ''), (8, True, '')])

        log = APIRequestLog.objects.get(method='POST', path=self.url, user=self.user)
        self.assertGreaterEqual(log.requested_at, before)
        self.assertEqual(literal_eval(log.data), body)

    def test_exclusions_are_optional_and_repeated_requests_preserve_history(self):
        self.pages = [Mock(links={}, json=lambda: [enrollment(1, 'target')])] * 2
        for body in ({'sectionId': 20}, {'sectionId': 20, 'exclusionList': []}):
            self.assertEqual(self.client.post(self.url, body, format='json').status_code, 200)
        self.assertEqual(EnrollmentSnapshot.objects.filter(canvas_enrollment_id=1).count(), 2)
        self.assertEqual(EnrollmentDeletionOutcome.objects.count(), 2)

    def test_one_failed_delete_does_not_stop_the_rest_and_shows_in_admin(self):
        self.pages = [Mock(links={}, json=lambda: [enrollment(pk, f'student{pk}') for pk in (1, 2, 3)])]
        self.failing_delete_endpoints = {'courses/10/enrollments/2'}
        with self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
            response = self.client.post(self.url, {'sectionId': 20}, format='json')

        self.assertTrue(Task.objects.get(pk=response.json()['task_id']).success)
        self.assertEqual(self.outcomes(), [(1, True, ''), (2, False, 'Enrollment cannot be deleted'), (3, True, '')])
        self.client.force_login(get_user_model().objects.create_superuser(username='ccm-admin'))
        self.assertContains(self.client.get(reverse('admin:ccm_enrollmentsnapshot_changelist')),
                            'Enrollment cannot be deleted')

    def test_enrollments_outside_the_course_section_are_not_unenrolled(self):
        self.pages = [Mock(links={}, json=lambda: [
            enrollment(1, 'target'), enrollment(2, 'moved', course_section_id=21), enrollment(3, 'other', course_id=11),
        ])]
        with self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='WARNING') as logs:
            self.client.post(self.url, {'sectionId': 20}, format='json')

        self.assertEqual(sum('outside course 10, section 20' in line for line in logs.output), 2)
        self.assertEqual([call.args for call in self.canvas_request.call_args_list if call.args[0] == 'DELETE'],
                         [('DELETE', 'courses/10/enrollments/1')])
        self.assertEqual(self.outcomes(), [(1, True, '')])

    def test_deletes_share_one_concurrency_cap(self):
        self.pages = [Mock(links={}, json=lambda: [enrollment(pk, f'student{pk}') for pk in range(1, 5)])]
        lock, active, peak = threading.Lock(), 0, 0
        # Holds each delete until a second one is running, so the 2 allowed slots overlap on any machine.
        both_slots_busy = threading.Barrier(2, timeout=5)

        def count_concurrent_deletes(method, endpoint, **kwargs):
            nonlocal active, peak
            if method == 'DELETE':
                with lock:
                    active += 1
                    peak = max(peak, active)
                both_slots_busy.wait()
                # Only lets a broken cap admit a 3rd delete; a correct cap gives peak == 2 without it.
                time.sleep(0.05)
                with lock:
                    active -= 1
            return self.fake_canvas_request(method, endpoint, **kwargs)

        self.canvas_request.side_effect = count_concurrent_deletes
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 2):
            self.client.post(self.url, {'sectionId': 20}, format='json')
        self.assertEqual(peak, 2)
        self.assertEqual(EnrollmentDeletionOutcome.objects.filter(success=True).count(), 4)

    def test_invalid_submissions_do_not_queue_work(self):
        for body in ({}, {'sectionId': 0}, {'sectionId': 'bad'}, {'sectionId': 20, 'exclusions': ['student']},
                     {'sectionId': 20, 'exclusionList': 'one,two'}, {'sectionId': 20, 'exclusionList': ['a@']},
                     {'sectionId': 20, 'exclusionList': ['a'] * 1001}):
            with self.subTest(body_keys=list(body)):
                self.assertEqual(self.client.post(self.url, body, format='json').status_code, 500)
        self.client.logout()
        self.assertEqual(self.client.post(self.url, {'sectionId': 20}, format='json').status_code, 403)
        self.credentials.assert_not_called()
        self.assertFalse(Task.objects.exists())
        self.assertFalse(EnrollmentSnapshot.objects.exists())

    def test_admin_can_search_and_filter_snapshots_by_course(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='ccm-admin'))
        for course_id in (10, 11):
            EnrollmentSnapshot.objects.create(canvas_enrollment_id=1, login_id=f'user{course_id}',
                                              course_id=course_id, section_id=20, enrollment_state='active')
        url = reverse('admin:ccm_enrollmentsnapshot_changelist')
        for query in ({'q': '10'}, {'course_id__exact': '10'}):
            with self.subTest(query=query):
                response = self.client.get(url, query)
                self.assertContains(response, 'user10')
                self.assertNotContains(response, 'user11')

    def test_admin_cannot_add_change_or_delete_snapshots(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='ccm-admin'))
        snapshot = EnrollmentSnapshot.objects.create(canvas_enrollment_id=1, login_id='kept',
                                                     course_id=10, section_id=20, enrollment_state='active')
        for url in (reverse('admin:ccm_enrollmentsnapshot_add'),
                    reverse('admin:ccm_enrollmentsnapshot_change', args=[snapshot.pk]),
                    reverse('admin:ccm_enrollmentsnapshot_delete', args=[snapshot.pk])):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, {'login_id': 'changed', 'post': 'yes'}).status_code, 403)
        self.assertEqual(list(EnrollmentSnapshot.objects.values_list('login_id', flat=True)), ['kept'])

    def store_token(self):
        CanvasOAuth2Token.objects.update_or_create(
            user=self.user, defaults={'access_token': secrets.token_hex(8), 'expires': timezone.now()})

    def submit(self, **body):
        return self.client.post(self.url, {'sectionId': 20, **body}, format='json')

    def students(self, *pks):
        self.pages = [Mock(links={}, json=lambda: [enrollment(pk, f'student{pk}') for pk in pks])]

    def sent(self):
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['requester@umich.edu'])
        return message, {name: list(csv.reader(io.StringIO(content))) for name, content, _ in message.attachments}

    def test_finished_run_emails_counts_and_both_csvs(self):
        self.pages = [Mock(links={}, json=lambda: [
            enrollment(1, 'ann', user={'login_id': 'ann', 'name': 'Ann Lee', 'sortable_name': 'Lee, Ann Marie'}),
            enrollment(2, 'pat+example.org', user={'login_id': 'pat+example.org', 'name': 'Pat', 'sortable_name': 'Pat'}),
            enrollment(3, 'bad'), enrollment(4, 'keeper'),
        ])]
        self.failing_delete_endpoints = {'courses/10/enrollments/3'}
        with self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
            response = self.submit(exclusionList=['Keeper', 'jdoe', 'asmith@umich.edu'])

        self.assertEqual(response.status_code, 200)
        message, attachments = self.sent()
        self.assertEqual(message.subject, 'For course 10, section 20, 2/3 students unenrolled (1 failed)')
        for line in ('2 of 3 students were unenrolled from section 20 in course', "1 couldn't be unenrolled",
                     'Exclusions that matched a student: Keeper',
                     'Exclusions that matched NO student: jdoe, asmith@umich.edu', 'Multiple sections'):
            self.assertIn(line, message.body)
        self.assertEqual(attachments, {
            'successful_unenrollments_course_10_section_20.csv': [
                ['LOGIN_ID', 'ROLE', 'SECTION_ID', 'FIRST_NAME', 'LAST_NAME'],
                ['ann', 'student', '20', 'Ann Marie', 'Lee'], ['pat+example.org', 'student', '20', '', 'Pat']],
            'failed_unenrollments_course_10_section_20.csv': [
                ['LOGIN_ID', 'SECTION_ID', 'FIRST_NAME', 'LAST_NAME', 'OUTCOME', 'REASON'],
                ['bad', '20', '3', 'Student', 'failed', 'Enrollment cannot be deleted']],
        })
        self.assertEqual(list(EnrollmentSnapshot.objects.filter(login_id='ann').values_list('first_name', 'last_name')),
                         [('Ann Marie', 'Lee')])

    def test_all_succeeding_run_attaches_only_the_successful_csv(self):
        self.students(1)
        self.submit()
        message, attachments = self.sent()
        self.assertEqual(message.subject, 'For course 10, section 20, 1/1 students unenrolled')
        self.assertEqual(list(attachments), ['successful_unenrollments_course_10_section_20.csv'])

    def test_no_targets_after_exclusions_succeeds_without_attachments(self):
        self.pages = [Mock(links={}, json=lambda: [enrollment(1, 'keeper')])]
        response = self.submit(exclusionList=['keeper', 'ghost'])
        self.assertEqual(response.status_code, 200)
        message, attachments = self.sent()
        self.assertEqual(message.subject, 'For course 10, section 20, no students were unenrolled')
        self.assertIn('No students were left to unenroll in section 20 in course', message.body)
        self.assertIn('Exclusions that matched NO student: ghost', message.body)
        self.assertEqual(attachments, {})
        self.assertTrue(Task.objects.get(pk=response.json()['task_id']).success)

    def assert_stopped(self, response, subject, first_line):
        self.assertEqual(response.status_code, 500)
        self.assertFalse(Task.objects.exists())
        message, attachments = self.sent()
        self.assertEqual(message.subject, subject)
        self.assertTrue(message.body.startswith(f'<p>{first_line}</p>'), message.body)
        return attachments

    def test_unusable_token_stops_before_reading_the_section(self):
        for error in (MissingTokenError(), CanvasAccessTokenException()):
            with self.subTest(error=type(error).__name__):
                mail.outbox.clear()
                self.credentials.side_effect = error
                response = self.submit()
                self.assertEqual(response.status_code, 500)
                message, _ = self.sent()
                self.assertEqual(message.subject, 'Stopped early: for course 10, section 20, no students were unenrolled')
                self.assertIn("authorize its access to Canvas again. Relaunch it from the course, then resubmit.",
                              message.body)
        self.canvas_request.assert_not_called()

    def test_rejected_token_on_section_read_removes_the_stored_token(self):
        for error in (InvalidAccessToken('revoked'), Unauthorized([{'message': 'insufficient scopes on access token'}])):
            with self.subTest(error=type(error).__name__):
                mail.outbox.clear()
                self.store_token()
                self.canvas_request.side_effect = error
                self.assertEqual(self.submit().status_code, 500)
                self.assertIn(REAUTHORIZE_ACCESS, self.sent()[0].body)
                self.assertFalse(CanvasOAuth2Token.objects.filter(user=self.user).exists())

    def test_other_section_read_failure_keeps_the_token(self):
        self.store_token()
        self.canvas_request.side_effect = CanvasException('boom')
        response = self.submit()
        self.assert_stopped(response, 'Stopped early: for course 10, section 20, no students were unenrolled',
                            "No students were unenrolled: Canvas couldn't list the section's enrollments. "
                            "Resubmit; if it fails again, reply to this email.")
        self.assertTrue(CanvasOAuth2Token.objects.filter(user=self.user).exists())
        self.assertFalse(EnrollmentSnapshot.objects.exists())

    def test_snapshot_save_failure_deletes_nothing(self):
        self.students(1, 2)
        with patch.object(EnrollmentSnapshot.objects, 'bulk_create', side_effect=DatabaseError('down')):
            response = self.submit()
        self.assert_stopped(response, 'Stopped early: for course 10, section 20, 0/2 students unenrolled (2 not attempted)',
                            'Canvas Course Manager hit an error and stopped. Resubmit to unenroll the remaining students.')
        self.assertNotIn('DELETE', [call.args[0] for call in self.canvas_request.call_args_list])

    def test_rejected_token_during_deletes_stops_the_batch_and_removes_the_token(self):
        self.store_token()
        self.students(1, 2, 3)

        def reject_second(method, endpoint, **kwargs):
            if endpoint.endswith('/2'):
                raise InvalidAccessToken('revoked')
            return self.fake_canvas_request(method, endpoint, **kwargs)

        self.canvas_request.side_effect = reject_second
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 1), \
                self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
            response = self.submit()

        attachments = self.assert_stopped(
            response, 'Stopped early: for course 10, section 20, 1/3 students unenrolled (1 failed, 1 not attempted)',
            REAUTHORIZE_ACCESS)
        self.assertFalse(CanvasOAuth2Token.objects.filter(user=self.user).exists())
        self.assertEqual(self.outcomes()[0], (1, True, ''))
        self.assertEqual([row[0] for row in self.outcomes()], [1, 2, 3])
        self.assertTrue(self.outcomes()[2][2].startswith(f'Not attempted: {REAUTHORIZE_ACCESS}'))
        self.assertEqual([call.args[1] for call in self.canvas_request.call_args_list if call.args[0] == 'DELETE'],
                         ['courses/10/enrollments/1', 'courses/10/enrollments/2'])
        failed = attachments['failed_unenrollments_course_10_section_20.csv']
        self.assertEqual([(row[0], row[4]) for row in failed[1:]], [('student2', 'failed'), ('student3', 'not attempted')])

    def test_role_that_cannot_remove_students_keeps_the_token(self):
        self.store_token()
        self.students(1, 2)
        self.canvas_request.side_effect = lambda method, endpoint, **kwargs: (
            self.fake_canvas_request(method, endpoint, **kwargs) if method == 'GET'
            else (_ for _ in ()).throw(Unauthorized([{'message': 'user not authorized to perform that action'}])))
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 1), \
                self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
            response = self.submit()

        self.assert_stopped(response, 'Stopped early: for course 10, section 20, 0/2 students unenrolled (1 failed, 1 not attempted)',
                            "Your Canvas role in this course can't remove students. Reply to this email for help.")
        self.assertTrue(CanvasOAuth2Token.objects.filter(user=self.user).exists())

    def test_failed_outcome_save_stops_the_batch_and_leaves_at_most_the_cap_unconfirmed(self):
        self.students(*range(1, 26))
        save_outcome = EnrollmentDeletionOutcome.objects.acreate
        saved = []

        async def save_first_only(**fields):
            if saved:
                raise DatabaseError('down')
            saved.append(await save_outcome(**fields))

        with patch.object(EnrollmentDeletionOutcome.objects, 'acreate', side_effect=save_first_only), \
                patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 3):
            response = self.submit()

        self.assertEqual(response.status_code, 500)
        deletes = sum(call.args[0] == 'DELETE' for call in self.canvas_request.call_args_list)
        message, _ = self.sent()
        self.assertTrue(message.subject.startswith('Stopped early: for course 10, section 20, '))
        self.assertLessEqual(deletes - len(saved), 3)
        self.assertLess(deletes, 25)
        self.assertIn('not attempted', message.subject)
        self.assertIn('Canvas Course Manager hit an error and stopped.', message.body)

    def test_timeout_sends_the_email_with_unconfirmed_and_not_attempted_targets(self):
        self.students(1, 2, 3)
        release = threading.Event()
        self.addCleanup(release.set)

        class StopWorker(BaseException):
            pass

        def block_deletes(method, endpoint, **kwargs):
            if method == 'DELETE' and release.wait(10):
                # Ends the orphaned event loop thread once the test is over, so the process can exit.
                raise StopWorker
            return self.fake_canvas_request(method, endpoint, **kwargs)

        self.canvas_request.side_effect = block_deletes
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 1), \
                self.assertRaises(SystemExit), TimeoutHandler(1):
            bulk_unenroll(10, 20, [], self.user.pk, 'https://ccm.example/callback')

        message, attachments = self.sent()
        self.assertEqual(message.subject,
                         'Stopped early: for course 10, section 20, 0/3 students unenrolled (1 unconfirmed, 2 not attempted)')
        self.assertIn('Canvas Course Manager stopped at its 15-minute limit.', message.body)
        failed = attachments['failed_unenrollments_course_10_section_20.csv']
        self.assertEqual([row[4] for row in failed[1:]], ['unconfirmed', 'not attempted', 'not attempted'])

    def rate_limit(self, error, failures):
        self.students(1)
        remaining = [failures]

        def limited(method, endpoint, **kwargs):
            if method == 'DELETE' and remaining[0]:
                remaining[0] -= 1
                raise error
            return self.fake_canvas_request(method, endpoint, **kwargs)

        self.canvas_request.side_effect = limited
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.asyncio.sleep', AsyncMock()) as sleep, \
                patch('backend.ccm.background_tasks.bulk_unenroll_task.secrets.randbelow', return_value=0):
            with self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR') if failures > 3 else nullcontext():
                self.submit()
        return [call.args[0] for call in sleep.call_args_list]

    def test_rate_limited_delete_is_retried_and_recorded_as_unenrolled(self):
        for error in (RateLimitExceeded('Rate Limit Exceeded. X-Rate-Limit-Remaining: 0'), Forbidden('403 Forbidden (Rate Limit Exceeded)')):
            with self.subTest(error=type(error).__name__):
                EnrollmentDeletionOutcome.objects.all().delete()
                self.assertEqual(self.rate_limit(error, 2), [1, 2])
                self.assertEqual(self.outcomes(), [(1, True, '')])

    def test_delete_that_stays_rate_limited_is_recorded_as_failed(self):
        error = Forbidden('403 Forbidden (Rate Limit Exceeded)')
        self.assertEqual(self.rate_limit(error, 10), [1, 2, 4])
        self.assertEqual(self.outcomes(), [(1, False, str(error))])
        self.assertEqual(sum(call.args[0] == 'DELETE' for call in self.canvas_request.call_args_list), 4)

    def test_other_forbidden_errors_fail_without_retrying(self):
        self.assertEqual(self.rate_limit(Forbidden('user not authorized'), 1), [])
        self.assertEqual(self.outcomes(), [(1, False, 'user not authorized')])

    def test_section_that_is_not_confirmed_non_credit_deletes_nothing(self):
        for label, section in (('credit', {'id': 20, 'course_id': 10, 'sis_section_id': '123456789'}),
                               ('unknown credit status', {'id': 20, 'course_id': 10}),
                               ('not in the course', None)):
            with self.subTest(label), self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
                mail.outbox.clear()
                self.section = section
                self.students(1)
                response = self.submit(exclusionList=['keeper'])
                self.assertEqual(response.status_code, 500)
                message, attachments = self.sent()
                self.assertEqual(message.subject, 'Stopped early: for course 10, section 20, no students were unenrolled')
                self.assertTrue(message.body.startswith(f'<p>{NOT_ELIGIBLE}</p>'), message.body)
                self.assertNotIn('Exclusions', message.body)
                self.assertEqual(attachments, {})
                self.assertNotIn('DELETE', [call.args[0] for call in self.canvas_request.call_args_list])
                self.assertFalse(EnrollmentSnapshot.objects.exists())

    def test_non_credit_section_with_a_non_numeric_sis_id_is_unenrolled(self):
        self.section = {'id': 20, 'course_id': 10, 'sis_section_id': 'my-custom-section'}
        self.students(1)
        self.assertEqual(self.submit().status_code, 200)
        self.assertEqual(self.outcomes(), [(1, True, '')])

    def test_lost_canvas_response_is_unconfirmed_and_stops_the_batch(self):
        self.students(1, 2, 3)
        self.canvas_request.side_effect = lambda method, endpoint, **kwargs: (
            (_ for _ in ()).throw(requests.ConnectionError()) if endpoint.endswith('/2')
            else self.fake_canvas_request(method, endpoint, **kwargs))
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 1), \
                self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
            response = self.submit()
        self.assert_stopped(
            response, 'Stopped early: for course 10, section 20, 1/3 students unenrolled (1 unconfirmed, 1 not attempted)',
            'Canvas Course Manager lost contact with Canvas and stopped. Resubmit to unenroll the remaining students.')
        self.assertEqual([row[0] for row in self.outcomes()], [1, 3])

    def test_summary_escapes_exclusions_and_neutralizes_formula_cells(self):
        snapshot = EnrollmentSnapshot(login_id='=cmd', first_name='@Ann', last_name='-Lee', section_id=20)
        send_unenroll_summary('requester@umich.edu', 10, 20, [
            SnapshotResult(snapshot, SnapshotStatus.UNENROLLED), SnapshotResult(snapshot, SnapshotStatus.FAILED, '+boom')], ['<b>x</b>&y'], ['<b>x</b>&y'])
        message, attachments = self.sent()
        self.assertIn('Exclusions that matched NO student: &lt;b&gt;x&lt;/b&gt;&amp;y', message.body)
        self.assertEqual(attachments['successful_unenrollments_course_10_section_20.csv'][1],
                         ['=cmd', 'student', '20', "'@Ann", "'-Lee"])
        self.assertEqual(attachments['failed_unenrollments_course_10_section_20.csv'][1],
                         ["'=cmd", '20', "'@Ann", "'-Lee", 'failed', "'+boom"])

    def test_rate_limited_retry_is_skipped_once_another_delete_stops_the_job(self):
        self.students(1, 2)
        second_attempted = threading.Event()
        real_sleep = asyncio.sleep

        def deletes(method, endpoint, **kwargs):
            if method == 'DELETE' and endpoint.endswith('/2'):
                second_attempted.set()
                raise Forbidden('403 Forbidden (Rate Limit Exceeded)')
            if method == 'DELETE':
                second_attempted.wait(5)
                raise Unauthorized([{'message': 'user not authorized to perform that action'}])
            return self.fake_canvas_request(method, endpoint, **kwargs)

        async def wait_for_the_stop(delay):
            await real_sleep(0.3)

        self.canvas_request.side_effect = deletes
        with patch('backend.ccm.background_tasks.bulk_unenroll_task.MAX_CONCURRENCY', 2), \
                patch('backend.ccm.background_tasks.bulk_unenroll_task.asyncio.sleep', wait_for_the_stop), \
                self.assertLogs('backend.ccm.background_tasks.bulk_unenroll_task', level='ERROR'):
            response = self.submit()

        self.assertEqual(response.status_code, 500)
        self.assertEqual([call.args[1] for call in self.canvas_request.call_args_list if call.args[0] == 'DELETE'],
                         ['courses/10/enrollments/1', 'courses/10/enrollments/2'])
        self.assertEqual(self.outcomes(), [
            (1, False, str(Unauthorized([{'message': 'user not authorized to perform that action'}]))),
            (2, False, str(Forbidden('403 Forbidden (Rate Limit Exceeded)')))])
