from django.contrib import admin

from .models import EnrollmentRecord


@admin.register(EnrollmentRecord)
class EnrollmentRecordAdmin(admin.ModelAdmin):
    list_display = ('course_id', 'section_id', 'canvas_enrollment_id', 'login_id', 'name',
                    'enrollment_state', 'created_at')
    list_filter = ('course_id',)
    search_fields = ('=course_id', 'login_id', 'name')
    ordering = ('-created_at', 'id')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
