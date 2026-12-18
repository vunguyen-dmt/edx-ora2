"""
Base stateless API actions for acting upon learner submissions
"""

import json
import logging
import os

from opaque_keys.edx.keys import CourseKey
from submissions.api import Submission, SubmissionError, SubmissionRequestError

from openassessment.fileupload import api as file_upload_api
from openassessment.fileupload.exceptions import FileUploadError
from openassessment.workflow.errors import AssessmentWorkflowError
from openassessment.xblock.apis.submissions.errors import (
    DeleteNotAllowed,
    EmptySubmissionError,
    NoTeamToCreateSubmissionForError,
    DraftSaveException,
    FileChangeAfterSubmissionException,
    OnlyOneFileAllowedException,
    SubmissionFileMissingException,
    SubmissionValidationException,
    AnswerTooLongException,
    StudioPreviewException,
    MultipleSubmissionsException,
    SubmitInternalError,
    UnsupportedFileTypeException
)
from openassessment.xblock.utils.notifications import send_staff_notification

from openassessment.xblock.utils.validation import validate_submission
from openassessment.xblock.utils.data_conversion import (
    format_files_for_submission,
    prepare_submission_for_serialization,
)

logger = logging.getLogger(__name__)  # pylint: disable=invalid-name


def submit(text_responses, block_config_data, block_submission_data, block_workflow_data):
    """
    Submit response for a student.

    Args:
    * text_responses - List of text responses for submission
    * block_config_data - ORAConfigAPI
    * block_submission_data - SubmissionAPI
    * block_workflow_data - WorkflowAPI
    """
    success, msg = validate_submission(
        text_responses,
        block_config_data.prompts,
        block_config_data.translate,
        block_config_data.text_response,
    )
    if not success:
        raise SubmissionValidationException(msg)

    student_item_dict = block_config_data.student_item_dict

    # Short-circuit if no user is defined (as in Studio Preview mode)
    # Since students can't submit, they will never be able to progress in the workflow
    if block_config_data.in_studio_preview:
        raise StudioPreviewException()

    if block_submission_data.has_submitted:
        raise MultipleSubmissionsException()

    try:
        # a submission for a team generates matching submissions for all members
        if block_config_data.is_team_assignment():
            return create_team_submission(
                student_item_dict,
                text_responses,
                block_config_data,
                block_submission_data,
                block_workflow_data
            )
        else:
            return create_submission(
                student_item_dict,
                text_responses,
                block_config_data,
                block_submission_data,
                block_workflow_data
            )
    except SubmissionRequestError as err:
        # Handle the case of an answer that's too long as a special case,
        # so we can display a more specific error message.
        # Although we limit the number of characters the user can
        # enter on the client side, the submissions API uses the JSON-serialized
        # submission to calculate length.  If each character submitted
        # by the user takes more than 1 byte to encode (for example, double-escaped
        # newline characters or non-ASCII unicode), then the user might
        # exceed the limits set by the submissions API.  In that case,
        # we display an error message indicating that the answer is too long.
        answer_too_long = any(
            "maximum answer size exceeded" in answer_err.lower()
            for answer_err in err.field_errors.get("answer", [])
        )
        if answer_too_long:
            logger.exception(f"Response exceeds maximum allowed size: {student_item_dict}")
            max_size = f"({int(Submission.MAXSIZE / 1024)} KB)"
            base_error = block_config_data.translate("Response exceeds maximum allowed size.")
            extra_info = block_config_data.translate(
                "Note: if you have a spellcheck or grammar check browser extension, "
                "try disabling, reloading, and reentering your response before submitting."
            )
            raise AnswerTooLongException(f"{base_error} {max_size} {extra_info}") from err
        msg = (
            "The submissions API reported an invalid request error "
            "when submitting a response for the user: {student_item}"
        ).format(student_item=student_item_dict)
        logger.exception(msg)
        raise
    except EmptySubmissionError:
        msg = (
            "Attempted to submit submission for user {student_item}, "
            "but submission contained no content."
        ).format(student_item=student_item_dict)
        logger.exception(msg)
        raise
    except (
            SubmissionError,
            AssessmentWorkflowError,
            NoTeamToCreateSubmissionForError,
    ) as e:
        msg = (
            "An unknown error occurred while submitting "
            "a response for the user: {student_item}"
        ).format(
            student_item=student_item_dict
        )
        logger.exception(msg)
        raise SubmitInternalError from e


def _verify_uploaded_files_exist(uploaded_files, file_manager):
    """
    Filter the uploaded files of a submission down to those that actually exist
    in the file storage backend.

    File metadata is saved before the browser uploads the file to storage, so an
    interrupted upload leaves an entry that points at no stored file. Such entries
    from the current learner are deleted, so the learner can upload the file again,
    and the submission is blocked with SubmissionFileMissingException. Such entries
    from teammates (the current learner cannot delete them) are excluded from the
    returned list. A storage backend error never blocks the submission.
    """
    current_student_id = file_manager.student_item_dict['student_id']
    verified_files = []
    missing_own_file_names = []
    for upload in uploaded_files:
        if not upload.exists:
            # Placeholder for a deleted file, kept to preserve file indices.
            verified_files.append(upload)
            continue
        try:
            is_in_storage = bool(file_upload_api.get_download_url(upload.key))
        except FileUploadError:
            logger.exception("Could not verify that file %s exists in storage. Allowing submit.", upload.key)
            is_in_storage = True
        if is_in_storage:
            verified_files.append(upload)
        elif upload.student_id == current_student_id:
            missing_own_file_names.append(upload.name or upload.description or str(upload.index + 1))
            try:
                file_manager.delete_upload(upload.index)
            except Exception:  # pylint: disable=broad-except
                logger.exception("Could not remove metadata of missing file %s", upload.key)
        else:
            logger.warning("File %s of a teammate is missing from storage. Excluded from the submission.", upload.key)
    if missing_own_file_names:
        raise SubmissionFileMissingException(missing_own_file_names)
    return verified_files


def create_submission(
        student_item_dict,
        submission_data,
        block_config_data,
        block_submission_data,
        block_workflow_data
):
    """
    Creates submission for the submitted assessment response or a list for a team assessment.

    The submission and its workflow are created while the learner's StudentItem row is locked,
    after checking that the learner has no active submission. ``has_submitted`` alone cannot stop a
    second, concurrent submit: it reads the learner's ``submission_uuid``, which the first request
    only saves when its handler returns, so both requests would create a submission and the
    graders would see two. Under the lock the second request waits, finds the first submission
    and raises MultipleSubmissionsException. Reset submissions are soft-deleted (status "D") and
    hidden by ``Submission.objects``, so resubmission after a reset is unaffected.
    """
    # Import is placed here to avoid model import at project startup.
    from django.db import transaction
    from submissions import api
    from submissions.models import StudentItem

    # Serialize the submission
    submission_dict = prepare_submission_for_serialization(submission_data)

    # Add files
    uploaded_files = block_submission_data.files.get_uploads_for_submission()
    uploaded_files = _verify_uploaded_files_exist(uploaded_files, block_submission_data.files.file_manager)
    submission_dict.update(format_files_for_submission(uploaded_files))

    # Validate
    if block_submission_data.submission_is_empty(submission_dict):
        raise EmptySubmissionError

    # Create submission and workflow under the learner's lock. The submit handler runs outside a
    # request transaction, so leaving this block commits and releases the lock.
    with transaction.atomic():
        locked_student_item, _ = StudentItem.objects.select_for_update().get_or_create(**student_item_dict)
        if Submission.objects.filter(student_item=locked_student_item).exists():
            raise MultipleSubmissionsException()
        submission = api.create_submission(student_item_dict, submission_dict)
        block_workflow_data.create_workflow(submission["uuid"])

    # Set student submission_uuid
    block_config_data._block.submission_uuid = submission["uuid"]  # pylint: disable=protected-access
    has_staff_step = block_workflow_data.workflow_requirements.get('staff', {}).get('required', False)

    if has_staff_step:
        if block_config_data.course:
            course_id = block_config_data.course.id
        else:
            course_id = CourseKey.from_string(student_item_dict.get("course_id"))

        usage_id = block_config_data._block.scope_ids.usage_id  # pylint: disable=protected-access
        group_by_id = getattr(usage_id, "block_id", '')

        send_staff_notification(
            course_id,
            student_item_dict.get("item_id"),
            block_config_data._block.display_name,  # pylint: disable=protected-access
            group_by_id
        )

    # Emit analytics event...
    block_config_data.publish_event(
        "openassessmentblock.create_submission",
        {
            "submission_uuid": submission["uuid"],
            "attempt_number": submission["attempt_number"],
            "created_at": submission["created_at"],
            "submitted_at": submission["submitted_at"],
            "answer": submission["answer"],
        },
    )

    return submission


def create_team_submission(
        student_item_dict,
        submission_data,
        block_config_data,
        block_submission_data,
        block_workflow_data
):
    """
    A student submitting for a team should generate matching submissions for every member of the team.

    The submissions and the team workflow are created while the StudentItem rows of all team members
    are locked, after checking that the team has no active submission. Without the lock, two teammates
    submitting at the same time could both pass that check and the graders would see the team twice.
    The rows are locked in sorted order so that two such requests cannot deadlock.
    """

    if not block_config_data.has_team:
        student_id = student_item_dict["student_id"]
        course_id = block_config_data.course_id
        msg = f"Student {student_id} has no team for course {course_id}"
        logger.exception(msg)
        raise NoTeamToCreateSubmissionForError(msg)

    # Import is placed here to avoid model import at project startup.
    from django.db import transaction
    from submissions import team_api
    from submissions.models import StudentItem, TeamSubmission

    team_info = block_config_data.get_team_info()

    # Serialize the submission
    submission_dict = prepare_submission_for_serialization(submission_data)

    # Add files
    uploaded_files = block_submission_data.files.get_uploads_for_submission()
    uploaded_files = _verify_uploaded_files_exist(uploaded_files, block_submission_data.files.file_manager)
    submission_dict.update(format_files_for_submission(uploaded_files))

    # Validate
    if block_submission_data.submission_is_empty(submission_dict):
        raise EmptySubmissionError

    submitter_anonymous_user_id = block_config_data.get_anonymous_user_id_from_xmodule_runtime()
    user = block_config_data.get_real_user(submitter_anonymous_user_id)

    anonymous_student_ids = block_config_data.get_anonymous_user_ids_for_team()

    # Create submissions and workflow under the team's lock. The submit handler runs outside a
    # request transaction, so leaving this block commits and releases the lock.
    with transaction.atomic():
        for member_student_id in sorted(anonymous_student_ids):
            StudentItem.objects.select_for_update().get_or_create(
                **{**student_item_dict, "student_id": member_student_id}
            )
        if TeamSubmission.objects.filter(
                course_id=block_config_data.course_id,
                item_id=student_item_dict["item_id"],
                team_id=team_info["team_id"],
        ).exists():
            raise MultipleSubmissionsException()
        submission = team_api.create_submission_for_team(
            block_config_data.course_id,
            student_item_dict["item_id"],
            team_info["team_id"],
            user.id,
            anonymous_student_ids,
            submission_dict,
        )
        block_workflow_data.create_team_workflow(submission["team_submission_uuid"])

    # Emit analytics event...
    block_config_data.publish_event(
        "openassessmentblock.create_team_submission",
        {
            "submission_uuid": submission["team_submission_uuid"],
            "team_id": team_info["team_id"],
            "attempt_number": submission["attempt_number"],
            "created_at": submission["created_at"],
            "submitted_at": submission["submitted_at"],
            "answer": submission["answer"],
        },
    )
    return submission


def save_submission_draft(student_submission_data, block_config_data, block_submission_data):
    """
    Save the current student's response submission.
    If the student already has a response saved, this will overwrite it.

    Args:
        data (dict): Data should have a single key 'submission' that contains
            the text of the student's response. Optionally, the data could
            have a 'file_urls' key that is the path to an associated file for
            this submission.
        suffix (str): Not used.

    Returns:
        dict: Contains a bool 'success' and unicode string 'msg'.
    """
    success, msg = validate_submission(
        student_submission_data,
        block_config_data.prompts,
        block_config_data.translate,
        block_config_data.text_response,
    )
    if not success:
        raise SubmissionValidationException(msg)
    try:
        block_submission_data.saved_response = json.dumps(prepare_submission_for_serialization(student_submission_data))
        block_submission_data.has_saved = True

        # Emit analytics event...
        block_config_data.publish_event(
            "openassessmentblock.save_submission",
            {"saved_response": block_submission_data.saved_response},
        )
    except Exception as e:  # pylint: disable=broad-except
        raise DraftSaveException from e


def append_file_data(file_data, block_config, submission_info):
    """
    Appends a list of file data to the current block state

    Args:
        block_config (ORAConfigAPI)
        submission_info (SubmissionAPI)
        files_to_append (list of {
            'description': (str)
            'name': (str)
            'size': (int)
        })

    Raises:
        FileChangeAfterSubmissionException: the response was already submitted.
    """
    if submission_info.has_submitted:
        raise FileChangeAfterSubmissionException()
    try:
        new_files = submission_info.files.file_manager.append_uploads(*file_data)
    except FileUploadError as exc:
        logger.exception(
            "append_file_data: file description for data %s failed with error %s", file_data, exc, exc_info=True
        )
        raise
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception(
            "append_file_data: unhandled exception for data %s. Error: %s", file_data, exc, exc_info=True
        )
        raise FileUploadError(exc) from exc

    # Emit analytics event...
    block_config.publish_event(
        "openassessmentblock.save_files_descriptions",
        {"saved_response": submission_info.files.saved_files_descriptions},
    )
    return new_files


def remove_uploaded_file(file_index, block_config, submission_info):
    """
    Removes uploaded user file.

    Raises:
        FileChangeAfterSubmissionException: the response was already submitted.
    """
    if submission_info.has_submitted:
        raise FileChangeAfterSubmissionException()
    file_key = submission_info.files.get_file_key(file_index)
    if not submission_info.files.can_delete_file(file_index):
        raise DeleteNotAllowed()
    try:
        submission_info.files.delete_uploaded_file(file_index)
        # Emit analytics event...
        block_config.publish_event(
            "openassessmentblock.remove_uploaded_file",
            {"student_item_key": file_key},
        )
        logger.debug("Deleted file %s", file_key)
    except FileUploadError as exc:
        logger.exception(
            "FileUploadError: Error when deleting file %s : %s",
            file_key,
            exc,
            exc_info=True,
        )
        raise
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception(
            "FileUploadError: unhandled exception for %s. Error: %s",
            file_key,
            exc,
            exc_info=True,
        )
        raise FileUploadError(exc) from exc


def get_upload_url(content_type, file_name, file_index, block_config, submission_info):
    """
    Request a URL to be used for uploading content for a given file

    Returns:
        A URL to be used to upload content associated with this submission.

    Raises:
        FileChangeAfterSubmissionException: the response was already submitted.
    """
    if submission_info.has_submitted:
        raise FileChangeAfterSubmissionException()
    if not block_config.allow_multiple_files:
        if submission_info.files.has_any_file_in_upload_space():
            raise OnlyOneFileAllowedException()

    _, file_ext = os.path.splitext(file_name)
    file_ext = file_ext.strip(".") if file_ext else None

    # Validate that there are no data issues and file type is allowed
    if not submission_info.files.is_supported_upload_type(file_ext, content_type):
        raise UnsupportedFileTypeException(file_ext)

    # Attempt to upload
    try:
        key = submission_info.files.get_file_key(file_index)
        url = submission_info.files.get_upload_url(key, content_type)
        return url
    except FileUploadError:
        logger.exception("FileUploadError:Error retrieving upload URL")
        raise
