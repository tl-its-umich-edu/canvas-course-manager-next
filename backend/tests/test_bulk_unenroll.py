from ast import literal_eval
from unittest.mock import Mock, patch

from canvasapi import Canvas
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from django_q.conf import Conf
from django_q.models import Task
from rest_framework.test import APITestCase
from rest_framework_tracking.models import APIRequestLog

from backend.ccm.canvas_api.canvas_credential_manager import CanvasCredentialManager
from backend.ccm.models import DeletionOutcome, EnrollmentRecord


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
        session = self.client.session
        session['course'] = {'id': 10}
        session.save()
        self.url = reverse('bulkUnenroll', args=[10])

        canvas = Canvas('https://canvas.example', 'fake-token')
        self.canvas_request = self.enterContext(patch.object(canvas._Canvas__requester, 'request'))
        self.credentials = self.enterContext(patch.object(
            CanvasCredentialManager, 'get_canvasapi_instance', return_value=canvas,
        ))
        self.enterContext(patch.object(Conf, 'SYNC', True))

    def test_submit_records_only_targets_and_logs_original_request(self):
        self.canvas_request.side_effect = [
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
        self.assertEqual([call.args for call in self.canvas_request.call_args_list], [
            ('GET', 'sections/20/enrollments'), ('GET', 'sections/20/enrollments?page=2'),
        ])
        self.assertIn(('include[]', 'user'), self.canvas_request.call_args_list[0].kwargs['_kwargs'])
        self.assertEqual(list(EnrollmentRecord.objects.order_by('canvas_enrollment_id').values_list(
            'canvas_enrollment_id', 'login_id', 'name', 'course_id', 'section_id', 'enrollment_state',
        )), [(7, 'target', 'Student 7', 10, 20, 'active'), (8, 'other+example.org', 'Student 8', 10, 20, 'invited')])
        created_times = set(EnrollmentRecord.objects.values_list('created_at', flat=True))
        self.assertEqual(len(created_times), 1)
        self.assertGreaterEqual(created_times.pop(), before)
        self.assertFalse(DeletionOutcome.objects.exists())

        log = APIRequestLog.objects.get(method='POST', path=self.url, user=self.user)
        self.assertGreaterEqual(log.requested_at, before)
        self.assertEqual(literal_eval(log.data), body)

    def test_exclusions_are_optional_and_repeated_requests_preserve_history(self):
        self.canvas_request.return_value = Mock(links={}, json=lambda: [enrollment(1, 'target')])
        for body in ({'sectionId': 20}, {'sectionId': 20, 'exclusionList': []}):
            self.assertEqual(self.client.post(self.url, body, format='json').status_code, 200)
        self.assertEqual(EnrollmentRecord.objects.filter(canvas_enrollment_id=1).count(), 2)

    def test_invalid_submissions_do_not_queue_work(self):
        for body in ({}, {'sectionId': 0}, {'sectionId': 'bad'}, {'sectionId': 20, 'exclusions': ['student']},
                     {'sectionId': 20, 'exclusionList': 'one,two'}, {'sectionId': 20, 'exclusionList': ['a@']},
                     {'sectionId': 20, 'exclusionList': ['a'] * 1001}):
            with self.subTest(body_keys=list(body)):
                self.assertEqual(self.client.post(self.url, body, format='json').status_code, 400)
        body = {'sectionId': 20}
        wrong_course = reverse('bulkUnenroll', args=[11])
        self.assertEqual(self.client.post(wrong_course, body, format='json').status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(self.url, body, format='json').status_code, 403)
        self.credentials.assert_not_called()
        self.assertFalse(Task.objects.exists())
        self.assertFalse(EnrollmentRecord.objects.exists())

    def test_out_of_scope_enrollment_aborts_without_partial_records(self):
        for mismatch in ({'course_id': 11}, {'course_section_id': 21}):
            with self.subTest(mismatch=mismatch):
                self.canvas_request.return_value = Mock(links={}, json=lambda: [
                    enrollment(1, 'target'), enrollment(2, 'other', **mismatch),
                ])
                # In sync mode the task's failure surfaces in the submit response.
                response = self.client.post(self.url, {'sectionId': 20}, format='json')
                self.assertEqual(response.status_code, 500)
                self.assertIn('outside course 10, section 20', response.json()['errors'][0]['message'])
                self.assertFalse(EnrollmentRecord.objects.exists())

    def test_admin_can_search_and_filter_records_by_course(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='ccm-admin'))
        for course_id in (10, 11):
            EnrollmentRecord.objects.create(canvas_enrollment_id=1, login_id=f'user{course_id}',
                                            name='Student', course_id=course_id, section_id=20, enrollment_state='active')
        url = reverse('admin:ccm_enrollmentrecord_changelist')
        for query in ({'q': '10'}, {'course_id__exact': '10'}):
            with self.subTest(query=query):
                response = self.client.get(url, query)
                self.assertContains(response, 'user10')
                self.assertNotContains(response, 'user11')

    def test_admin_cannot_add_change_or_delete_records(self):
        self.client.force_login(get_user_model().objects.create_superuser(username='ccm-admin'))
        record = EnrollmentRecord.objects.create(canvas_enrollment_id=1, login_id='kept', name='Student',
                                                course_id=10, section_id=20, enrollment_state='active')
        for url in (reverse('admin:ccm_enrollmentrecord_add'),
                    reverse('admin:ccm_enrollmentrecord_change', args=[record.pk]),
                    reverse('admin:ccm_enrollmentrecord_delete', args=[record.pk])):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, {'login_id': 'changed', 'post': 'yes'}).status_code, 403)
        self.assertEqual(list(EnrollmentRecord.objects.values_list('login_id', flat=True)), ['kept'])
