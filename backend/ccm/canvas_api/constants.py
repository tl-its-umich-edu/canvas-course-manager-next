# Constant for insufficient scopes error message, one place to change if canvas changes it
INSUFFICIENT_SCOPES_ON_ACCESS_TOKEN = 'insufficient scopes on access token'
ALLOWED_ROLES = (
    "student",
    "teacher",
    "ta",
    "observer",
    "designer",
    "assistant",
    "librarian",
    "grader",
)

# Maximum number of enrollments allowed in a single section enrollment request
MAX_ALLOWED_ENROLLMENTS = 5000

MAX_SEARCH_COURSES = 400

ROLE_TO_ENROLLMENT_TYPE = {
    role: f"{role.capitalize()}Enrollment"
    for role in ALLOWED_ROLES
    if role not in ("assistant", "librarian", "grader")
}

MAX_CONCURRENCY = 10
CANVAS_ROOT_ACCOUNT_ID = 1

# Bulk Unenroll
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
