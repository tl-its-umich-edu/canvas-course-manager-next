from django.core.validators import validate_email
from rest_framework import serializers
from .constants import ALLOWED_ROLES, MAX_ALLOWED_ENROLLMENTS

class CourseSerializer(serializers.Serializer):
    # Define the fields you want to update. Adjust fields according to the Canvas API.
    newName = serializers.CharField(max_length=255, required=True)

class CourseSectionSerializer(serializers.Serializer):
    sections = serializers.ListField(
        child=serializers.CharField(max_length=255, required=True)
    )

    def validate_sections(self, value):
        if len(value) > 60:
            raise serializers.ValidationError("The list cannot be more than 60 items.")
        return value

class SectionUsersSerializer(serializers.Serializer):
    loginId = serializers.CharField(required=True)
    role = serializers.CharField(required=True)


def validate_exclusion_entry(entry: str) -> None:
    if not (entry.isascii() and entry.isalpha()):
        validate_email(entry)


class BulkUnenrollRequestSerializer(serializers.Serializer):
    sectionId = serializers.IntegerField(min_value=1)
    exclusionList = serializers.ListField(
        child=serializers.CharField(max_length=255, validators=[validate_exclusion_entry]),
        max_length=1000, default=list,
    )

    def validate(self, data):
        # A mistyped or malformed user-to-exclude must prevent the job from starting
        # eg. invalid email address
        disallowed_input = self.initial_data.keys() - self.fields.keys() 
        if disallowed_input:
            raise serializers.ValidationError(f"Invalid fields: {', '.join(sorted(disallowed_input))}.")
        return data


class RoleValidationMixin:
    # Accept all roles from ClientEnrollmentType (case-insensitive)
    ALLOWED_ROLES = set(ALLOWED_ROLES)

    def validate_roles(self, items, item_type='user'):
        errors = []
        for item in items:
            role = item.get('role')
            login_id = item.get('loginId')
            if not role or role.lower() not in self.ALLOWED_ROLES:
                errors.append({
                    'loginId': login_id,
                    'role': role,
                    'error': f"Role '{role}' is not allowed. Allowed roles: {', '.join(sorted(self.ALLOWED_ROLES))}."
                })
        if errors:
            raise serializers.ValidationError(errors)

class SingleSectionEnrollRequestSerializer(serializers.Serializer, RoleValidationMixin):
    users = SectionUsersSerializer(many=True)

    def validate(self, data):
        users = data.get('users', [])
        if len(users) > MAX_ALLOWED_ENROLLMENTS:
            raise serializers.ValidationError({
                'users': f'Cannot enroll more than {MAX_ALLOWED_ENROLLMENTS} users in a single request.'
            })
        self.validate_roles(users, item_type='user')
        return data

class MultiSectionEnrollSerializer(serializers.Serializer):
    sectionId = serializers.IntegerField(required=True)
    loginId = serializers.CharField(required=True)
    role = serializers.CharField(required=True)

class MultiSectionEnrollRequestSerializer(serializers.Serializer, RoleValidationMixin):
    enrollments = MultiSectionEnrollSerializer(many=True)

    def validate(self, data):
        self.validate_roles(data.get('enrollments', []), item_type='enrollment')
        return data
    
class AdminSectionsQuerySerializer(serializers.Serializer):
    term_id = serializers.CharField(required=True)
    instructor_name = serializers.CharField(required=False, allow_null=True)
    course_name = serializers.CharField(required=False, allow_null=True)

    def validate(self, data):
        # XOR: Only one of instructor_name or course_name must be provided, not both or neither
        if not (data.get('instructor_name') is not None) ^ (data.get('course_name') is not None):
            raise serializers.ValidationError("Provide either 'instructor_name' or 'course_name' as a parameter. Both cannot be provided together.")
        return data
    
class InstructorSectionsQuerySerializer(serializers.Serializer):
    term_id = serializers.CharField(required=True)

class CrosslistSectionsSerializer(serializers.Serializer):
    # used for validating both merge and unmerge requests

    sectionIds = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
    )

    def validate(self, data):
        sectionIds = data.get('sectionIds', [])
        if len(sectionIds) > 250:
            raise serializers.ValidationError("No more than 250 section IDs can be merged at once.")
        if len(sectionIds) != len(set(sectionIds)):
            raise serializers.ValidationError("Duplicate section IDs are not allowed.")
        return data

class CanvasObjectROSerializer(serializers.BaseSerializer):
    """
    Serializer for generic Canvas objects from the Canvas API
    Adapted from the Django REST Framework documentation:
    https://www.django-rest-framework.org/api-guide/serializers/#creating-new-base-classes
    """
    def __init__(self, *args, allowed_fields=None, append_fields=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.allowed_fields = allowed_fields
        self.append_fields = append_fields
    
    def retrieve_primitive(self, value):
        """
        Recursively retrieve primitive values from input
        """
        if isinstance(value, dict):
            return {k: self.retrieve_primitive(v) for k, v in value.items()}
        elif isinstance(value, list):
            return [self.retrieve_primitive(item) for item in value]
        elif isinstance(value, (str, int, bool, float, type(None))):
            return value
        else:
            # Fallback for other types
            return str(value)

    def convert_canvas_object_to_primitives(self, instance):
        data = {}
        for attr in dir(instance):
            value = getattr(instance, attr)
            if attr.startswith('_'):
                continue  # skip private/internal attrs
            if callable(value):
                continue  # skip methods
            elif hasattr(value, '__dict__') and isinstance(value, object):
                # Try JSON serializing nested CanvasObjects by getting their dict
                data[attr] = self.convert_canvas_object_to_primitives(value)
            elif isinstance(value, list) and not any(isinstance(item, (str, int, bool, float, type(None))) for item in value):
                # If the list contains CanvasObjects, convert them to primitives
                data[attr] = [self.convert_canvas_object_to_primitives(item) for item in value]
            else:
                data[attr] = self.retrieve_primitive(value)
        return data

    def to_representation(self, instance):
        data = self.convert_canvas_object_to_primitives(instance)
        # Filter out fields not in allowed_fields
        if self.allowed_fields:
            data = {key: value for key, value in data.items() if key in self.allowed_fields}
        
        # Append fields from append_fields if provided
        if self.append_fields:
            for key, value in self.append_fields.items():
                if key not in data:
                    data[key] = value
        
        return data
    
# Serializer to validate login_id as an email address
class LoginIdSerializer(serializers.Serializer):
    login_id = serializers.EmailField()

# Serializer for validating external users payload
class ExternalUserSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    givenName = serializers.CharField(max_length=255, required=True)
    surname = serializers.CharField(max_length=255, required=True)

class ExternalUsersRequestSerializer(serializers.Serializer):
    users = ExternalUserSerializer(many=True, required=True)