from django.db import models
from django.utils import timezone


class EnrollmentSnapshot(models.Model):
    canvas_enrollment_id = models.BigIntegerField()
    login_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    first_name = models.CharField(max_length=255, blank=True)
    last_name = models.CharField(max_length=255, blank=True)
    course_id = models.BigIntegerField(db_index=True)
    section_id = models.BigIntegerField()
    enrollment_state = models.CharField(max_length=32)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)


class EnrollmentDeletionOutcome(models.Model):
    enrollment_snapshot = models.OneToOneField(EnrollmentSnapshot, on_delete=models.CASCADE)
    success = models.BooleanField()
    failure_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
