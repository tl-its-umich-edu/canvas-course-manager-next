from django.contrib import admin

from .models import EnrollmentSnapshot


@admin.register(EnrollmentSnapshot)
class EnrollmentSnapshotAdmin(admin.ModelAdmin):
    list_display = ('course_id', 'section_id', 'login_id', 'first_name', 'last_name', 'enrollment_state', 'created_at',
                    'enrollmentdeletionoutcome__success', 'enrollmentdeletionoutcome__failure_reason')
    list_select_related = ('enrollmentdeletionoutcome',)
    list_filter = ('course_id',)
    search_fields = ('=course_id', 'login_id', 'first_name', 'last_name')
    ordering = ('-created_at', 'id')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
