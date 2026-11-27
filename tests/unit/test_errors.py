from __future__ import annotations

import copy
import pickle
import re

import pytest

from platform_core.errors import REQUEST_ID_HEADER, ApiError, error_body


def test_error_body_shape_with_explicit_message() -> None:
    err = ApiError(status_code=404, code="project_not_found", message="Project does not exist")

    assert error_body(err, "req-123") == {
        "error": {
            "code": "project_not_found",
            "message": "Project does not exist",
            "request_id": "req-123",
        }
    }


def test_error_body_defaults_message_to_code() -> None:
    err = ApiError(status_code=429, code="quota_rejected")

    assert error_body(err, "req-456")["error"]["message"] == "quota_rejected"


def test_error_body_omits_detail_unless_provided() -> None:
    plain = ApiError(status_code=409, code="conflict")
    assert "detail" not in error_body(plain, "req-1")["error"]

    detailed = ApiError(
        status_code=409, code="user_in_use", message="referenced", detail={"conversations": 2}
    )
    assert error_body(detailed, "req-1")["error"]["detail"] == {"conversations": 2}


def test_detail_survives_pickle_and_deepcopy() -> None:
    err = ApiError(
        status_code=409, code="user_in_use", message="referenced", detail={"instances": 1}
    )
    assert pickle.loads(pickle.dumps(err)).detail == {"instances": 1}
    assert copy.deepcopy(err).detail == {"instances": 1}


def test_non_dict_detail_is_rejected() -> None:
    with pytest.raises(TypeError, match="detail must be a dict"):
        ApiError(status_code=409, code="conflict", detail=["x"])  # type: ignore[arg-type]


def test_request_id_header_constant() -> None:
    assert REQUEST_ID_HEADER == "x-platform-request-id"


def test_error_body_echoes_request_id_verbatim() -> None:
    err = ApiError(status_code=500, code="internal_error")

    assert error_body(err, "01J9Z5S8V7T4Q3R2P1N0M9K8J7")["error"]["request_id"] == (
        "01J9Z5S8V7T4Q3R2P1N0M9K8J7"
    )
    assert error_body(err, "")["error"]["request_id"] == ""


def test_error_body_returns_a_fresh_dict_each_call() -> None:
    err = ApiError(status_code=400, code="bad_request")

    first = error_body(err, "req-1")
    second = error_body(err, "req-1")

    assert first == second
    assert first is not second
    assert first["error"] is not second["error"]

    first["error"]["code"] = "tampered"
    assert second["error"]["code"] == "bad_request"


def test_str_returns_message_or_code() -> None:
    assert str(ApiError(status_code=400, code="bad_request", message="Missing field")) == (
        "Missing field"
    )
    assert str(ApiError(status_code=400, code="bad_request")) == "bad_request"


def test_empty_message_is_rejected() -> None:
    with pytest.raises(ValueError, match="message must be non-empty"):
        ApiError(status_code=400, code="bad_request", message="")


def test_non_string_message_is_rejected() -> None:
    with pytest.raises(TypeError, match="message must be a str"):
        ApiError(status_code=400, code="bad_request", message=0)  # type: ignore[arg-type]


def test_error_body_rejects_non_string_request_id() -> None:
    err = ApiError(status_code=500, code="internal_error")

    with pytest.raises(TypeError, match="request_id must be a str"):
        error_body(err, None)  # type: ignore[arg-type]


def test_api_error_survives_pickle_and_deepcopy() -> None:
    err = ApiError(status_code=409, code="conflict", message="Already exists")

    restored_pickle = pickle.loads(pickle.dumps(err))
    assert isinstance(restored_pickle, ApiError)
    assert (restored_pickle.status_code, restored_pickle.code, restored_pickle.message) == (
        409,
        "conflict",
        "Already exists",
    )
    assert str(restored_pickle) == "Already exists"

    restored_copy = copy.deepcopy(err)
    assert isinstance(restored_copy, ApiError)
    assert (restored_copy.status_code, restored_copy.code, restored_copy.message) == (
        409,
        "conflict",
        "Already exists",
    )
    assert str(restored_copy) == "Already exists"


def test_repr_shows_status_code_code_and_message() -> None:
    err = ApiError(status_code=404, code="project_not_found", message="Project does not exist")

    text = repr(err)
    assert "ApiError" in text
    assert "404" in text
    assert "project_not_found" in text
    assert "Project does not exist" in text


@pytest.mark.parametrize("status_code", [99, 600, 0, -1])
def test_status_code_outside_http_range_is_rejected(status_code: int) -> None:
    with pytest.raises(ValueError, match=rf"got {re.escape(str(status_code))}"):
        ApiError(status_code=status_code, code="bad_request")


@pytest.mark.parametrize("status_code", ["400", 404.5, 404.0, True])
def test_non_integer_status_code_is_rejected(status_code: object) -> None:
    with pytest.raises(TypeError, match="status_code must be an int"):
        ApiError(status_code=status_code, code="bad_request")  # type: ignore[arg-type]


@pytest.mark.parametrize("status_code", [100, 599])
def test_status_code_bounds_are_accepted(status_code: int) -> None:
    assert ApiError(status_code=status_code, code="bad_request").status_code == status_code


@pytest.mark.parametrize("code", ["", "   ", "\t\n", "Model Not Allowed", "bad-code"])
def test_invalid_codes_are_rejected(code: str) -> None:
    with pytest.raises(ValueError):
        ApiError(status_code=400, code=code)


@pytest.mark.parametrize(
    "code",
    ["model_not_allowed", "request_too_large", "quota_rejected", "api_error"],
)
def test_snake_case_codes_are_accepted(code: str) -> None:
    assert ApiError(status_code=400, code=code).code == code
