import threading
import time
from ast import literal_eval
from unittest.mock import Mock, patch

from canvasapi import Canvas
from canvasapi.exceptions import CanvasException
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from django_q.conf import Conf
from django_q.models import Task
from rest_framework.test import APITestCase
from rest_framework_tracking.models import APIRequestLog

from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.models import EnrollmentDeletionOutcome, EnrollmentSnapshot


def enrollment(pk, login_id, **fields):
    return {
        'id': pk, 'type': 'StudentEnrollment', 'role': 'StudentEnrollment',
        'course_id': 10, 'course_section_id': 20, 'enrollment_state': 'active',
        'user': {'login_id': login_id, 'name': f'Student {pk}'}, **fields,
    }


class BulkUnenrollTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='requester')
        self.client.force_login(self.user)
        self.url = reverse('bulkUnenroll', args=[10])

        canvas = Canvas('https://canvas.example', 'fake-token')
        self.canvas_request = self.enterContext(patch.object(canvas._Canvas__requester, 'request'))
        self.credentials = self.enterContext(patch.object(
            CanvasCredentialManager, 'get_canvasapi_instance', return_value=canvas,
        ))
        self.enterContext(patch.object(Conf, 'SYNC', True))
        self.pages = []
        self.failing_delete_endpoints = set()
        self.canvas_request.side_effect = self.fake_canvas_request

    def fake_canvas_request(self, method, endpoint, **kwargs):
        if method == 'GET':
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
        self.assertEqual([call.args for call in calls[:2]], [
            ('GET', 'sections/20/enrollments'), ('GET', 'sections/20/enrollments?page=2'),
        ])
        self.assertIn(('include[]', 'user'), calls[0].kwargs['_kwargs'])
        self.assertCountEqual([(call.args, call.kwargs['_kwargs']) for call in calls[2:]], [
            (('DELETE', 'courses/10/enrollments/7'), [('task', 'delete')]),
            (('DELETE', 'courses/10/enrollments/8'), [('task', 'delete')]),
        ])
        self.assertEqual(list(EnrollmentSnapshot.objects.order_by('canvas_enrollment_id').values_list(
            'canvas_enrollment_id', 'login_id', 'name', 'course_id', 'section_id', 'enrollment_state',
        )), [(7, 'target', 'Student 7', 10, 20, 'active'), (8, 'other+example.org', 'Student 8', 10, 20, 'invited')])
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
                                              name='Student', course_id=course_id, section_id=20, enrollment_state='active')
        url = reverse('admin:ccm_enrollmentsnapshot_changelist')
        for query in ({'q': '10'}, {'course_id__exact': '10'}):
            with self.subTest(query=query):
                response = self.client.get(url, query)
                self.assertContains(response, 'user10')
                self.assertNotContains(response, 'user11')

    def test_admin_cannot_add_change_or_delete_snapshots(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='ccm-admin'))
        snapshot = EnrollmentSnapshot.objects.create(canvas_enrollment_id=1, login_id='kept', name='Student',
                                                     course_id=10, section_id=20, enrollment_state='active')
        for url in (reverse('admin:ccm_enrollmentsnapshot_add'),
                    reverse('admin:ccm_enrollmentsnapshot_change', args=[snapshot.pk]),
                    reverse('admin:ccm_enrollmentsnapshot_delete', args=[snapshot.pk])):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, {'login_id': 'changed', 'post': 'yes'}).status_code, 403)
        self.assertEqual(list(EnrollmentSnapshot.objects.values_list('login_id', flat=True)), ['kept'])
