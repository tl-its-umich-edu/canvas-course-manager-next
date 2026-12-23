import unittest
from django.test import SimpleTestCase
from backend.ccm.canvas_scopes import DEFAULT_CANVAS_SCOPES

class TestCanvasScope(SimpleTestCase):
    def test_canvas_scopes(self):
        expected_scopes = [
            'url:GET|/api/v1/courses',
            'url:GET|/api/v1/courses/:id',
            'url:PUT|/api/v1/courses/:id',
            'url:GET|/api/v1/courses/:course_id/sections',
            'url:POST|/api/v1/courses/:course_id/sections',
            'url:POST|/api/v1/sections/:id/crosslist/:new_course_id',
            'url:DELETE|/api/v1/sections/:id/crosslist',
            'url:GET|/api/v1/sections/:section_id/enrollments',
            'url:POST|/api/v1/sections/:section_id/enrollments',
            'url:DELETE|/api/v1/courses/:course_id/enrollments/:id',
            'url:GET|/api/v1/accounts',
            'url:GET|/api/v1/accounts/:account_id/courses',
        ]
        self.assertEqual(DEFAULT_CANVAS_SCOPES, expected_scopes, "Canvas scopes do not match the expected values")

if __name__ == "__main__":
    unittest.main()
