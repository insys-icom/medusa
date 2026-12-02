from types import SimpleNamespace

import pytest
import requests

from medusa.depmgr import LocalDepManager, ServerDepManager, get_dep_manager


# Mocks
class FakeSuite:
    def __init__(self) -> None:
        self.full_name = "suite"
        self.deps_static = {"dev1"}
        self.deps_dynamic = {}
        self.deps = {"dev1"}


class FakeResponse:
    def __init__(
        self, status_code: int, data: dict | None = None, text: str = ""
    ) -> None:
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text

    def json(self) -> dict:
        return self._data


@pytest.fixture
def stage():
    return SimpleNamespace(
        deps_static_cnt={"dev1": 1, "dev2": 1}, deps_dynamic_cnt={}
    )


@pytest.fixture
def suite():
    return FakeSuite()


# Tests for LocalDepManager
# Test for LocalDepManager.__init__()
def test_local_depmgr_init(stage) -> None:
    # Act
    depmgr = LocalDepManager(stage)

    # Assert
    assert depmgr.all == {"dev1", "dev2"}
    assert depmgr.available == {"dev1", "dev2"}
    assert depmgr.in_use == set()


# Tests for LocalDepManager.try_lock()
def test_local_depmgr_try_lock_success(stage, suite, monkeypatch) -> None:
    # Arrange
    depmgr = LocalDepManager(stage)

    monkeypatch.setattr(
        "medusa.depmgr.resolve_dynamic_dependencies",
        lambda available_options: {},
    )

    # Act
    result = depmgr.try_lock(suite)

    # Assert
    assert result is True
    assert depmgr.available == {"dev2"}
    assert depmgr.in_use == {"dev1"}


def test_local_depmgr_try_lock_static_unavailable(stage, suite) -> None:
    # Arrange
    depmgr = LocalDepManager(stage)
    depmgr.available.remove("dev1")
    depmgr.in_use.add("dev1")

    # Act
    result = depmgr.try_lock(suite)

    # Assert
    assert result is False
    assert depmgr.available == {"dev2"}
    assert depmgr.in_use == {"dev1"}


def test_local_depmgr_try_lock_dynamic_failed(
    stage, suite, monkeypatch
) -> None:
    # Arrange
    suite.deps_static = set()
    suite.deps_dynamic = {
        "$DUT": SimpleNamespace(
            has_value=False,
            options={"dev1", "dev2"},
            value=None,
        )
    }

    depmgr = LocalDepManager(stage)

    monkeypatch.setattr(
        "medusa.depmgr.resolve_dynamic_dependencies",
        lambda available_options: None,
    )

    # Act
    result = depmgr.try_lock(suite)

    # Assert
    assert result is False
    assert depmgr.available == {"dev1", "dev2"}
    assert depmgr.in_use == set()


# Tests for LocalDepManager.free()
def test_local_depmgr_free(stage, suite) -> None:
    # Arrange
    depmgr = LocalDepManager(stage)
    depmgr.available.remove("dev1")
    depmgr.in_use.add("dev1")

    # Act
    depmgr.free(suite)

    # Assert
    assert depmgr.available == {"dev1", "dev2"}
    assert depmgr.in_use == set()


def test_local_depmgr_free_partial(stage, suite) -> None:
    # Arrange
    suite.deps_static = {"dev1", "dev2"}
    suite.deps = {"dev1", "dev2"}

    depmgr = LocalDepManager(stage)
    depmgr.available.clear()
    depmgr.in_use.update({"dev1", "dev2"})

    # Act
    depmgr.free(suite, {"dev1"})

    # Assert
    assert depmgr.available == {"dev1"}
    assert depmgr.in_use == {"dev2"}


@pytest.mark.parametrize(
    "devices",
    [{"unknown"}, {"dev1"}],
)
def test_local_depmgr_free_invalid_devices(stage, suite, devices) -> None:
    # Arrange
    depmgr = LocalDepManager(stage)

    # Act / Assert
    with pytest.raises(AssertionError):
        depmgr.free(suite, devices)


# Tests for ServerDepManager
# Test for ServerDepManager.__init__()
def test_server_depmgr_init(stage) -> None:
    # Act
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    # Assert
    assert depmgr.all == {"dev1", "dev2"}
    assert depmgr.active_sessions == {}
    assert depmgr.server_url == "http://localhost:8081"


# Tests for _get_session_data()
def test_server_depmgr_get_session_data_empty(stage, suite) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    # Act
    session_id, devices = depmgr._get_session_data(suite)

    # Assert
    assert session_id is None
    assert devices == set()


def test_server_depmgr_get_session_data_existing(stage, suite) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    depmgr.active_sessions[suite] = ("1234-5678-9014", {"dev1", "dev2"})

    # Act
    session_id, devices = depmgr._get_session_data(suite)

    # Assert
    assert session_id == "1234-5678-9014"
    assert devices == {"dev1", "dev2"}


# Tests for _build_lock_payload()
def test_server_depmgr_build_lock_payload(stage, suite) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    # Act
    payload = depmgr._build_lock_payload(suite, None)

    # Assert
    assert payload == {
        "deps_static": ["dev1"],
        "deps_dynamic": {},
    }


def test_server_depmgr_build_lock_payload_existing_session(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    # Act
    payload = depmgr._build_lock_payload(suite, "1234-5678-9014")

    # Assert
    assert payload == {
        "session_id": "1234-5678-9014",
        "deps_static": ["dev1"],
        "deps_dynamic": {},
    }


# Tests for _build_free_payload()
def test_server_depmgr_build_free_payload_partial(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    # Act
    payload = depmgr._build_free_payload("1234-5678-9014", {"dev1"}, False)

    # Assert
    assert payload == {
        "session_id": "1234-5678-9014",
        "devices": ["dev1"],
    }


def test_server_depmgr_build_free_payload_close_session(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    # Act
    payload = depmgr._build_free_payload(
        "1234-5678-9014", {"dev1", "dev2"}, True
    )

    # Assert
    assert payload == {"session_id": "1234-5678-9014"}


# Tests for _get_devices_to_free()
def test_server_depmgr_get_devices_to_free_all(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_devices = {"dev1", "dev2"}

    # Act
    devices = depmgr._get_devices_to_free(
        "1234-5678-9014", session_devices, None
    )

    # Assert
    assert devices == {"dev1", "dev2"}


def test_server_depmgr_get_devices_to_free_partial(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_devices = {"dev1", "dev2"}

    # Act
    devices = depmgr._get_devices_to_free(
        "1234-5678-9014", session_devices, {"dev1"}
    )

    # Assert
    assert devices == {"dev1"}


def test_server_depmgr_get_devices_to_free_invalid(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_devices = {"dev1", "dev2"}

    # Act
    devices = depmgr._get_devices_to_free(
        "1234-5678-9014", session_devices, {"dev3"}
    )

    # Assert
    assert devices is None


# Tests for _extract_session_id()
def test_server_depmgr_extract_session_id(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    response = FakeResponse(200, {"session_id": "1234-5678-9014"})

    # Act
    result = depmgr._extract_session_id(response, None)

    # Assert
    assert result == ({"session_id": "1234-5678-9014"}, "1234-5678-9014")


def test_server_depmgr_extract_session_id_missing(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    response = FakeResponse(200, {})

    # Act
    result = depmgr._extract_session_id(response, None)

    # Assert
    assert result is None


def test_server_depmgr_extract_session_id_existing(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    response = FakeResponse(200, {"session_id": "1234-5678-9014"})

    # Act
    result = depmgr._extract_session_id(response, "1234-5678-9014")

    # Assert
    assert result == ({"session_id": "1234-5678-9014"}, "1234-5678-9014")


def test_server_depmgr_extract_session_id_mismatch(stage) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    response = FakeResponse(200, {"session_id": "different-session"})

    # Act
    result = depmgr._extract_session_id(response, "1234-5678-9014")

    # Assert
    assert result is None


# Tests for _validate_dynamic_assignments()
def test_server_depmgr_validate_dynamic_assignments_valid(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    suite.deps_dynamic = {
        "$DUT": SimpleNamespace(
            options={"dev1", "dev2"},
            has_value=False,
        )
    }

    # Act
    depmgr._validate_dynamic_assignments({"$DUT": "dev1"}, suite)

    # Assert
    assert suite.deps_dynamic["$DUT"].has_value is False


def test_server_depmgr_validate_dynamic_assignments_missing(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    suite.deps_dynamic = {
        "$DUT": SimpleNamespace(options={"dev1"}, has_value=False)
    }

    # Act / Assert
    with pytest.raises(
        ValueError, match="Dynamic dependency assignments do not match"
    ):
        depmgr._validate_dynamic_assignments({}, suite)


def test_server_depmgr_validate_dynamic_assignments_invalid_device(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    suite.deps_dynamic = {
        "$DUT": SimpleNamespace(
            options={"dev1"},
            has_value=False,
        )
    }

    # Act / Assert
    with pytest.raises(ValueError, match="Invalid assignment"):
        depmgr._validate_dynamic_assignments({"$DUT": "dev2"}, suite)


def test_server_depmgr_validate_dynamic_assignments_value_mismatch(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    suite.deps_dynamic = {
        "$DUT": SimpleNamespace(
            options={"dev1", "dev2"},
            has_value=True,
            value="dev1",
        )
    }

    # Act / Assert
    with pytest.raises(ValueError, match="but it was expected to be"):
        depmgr._validate_dynamic_assignments({"$DUT": "dev2"}, suite)


# Tests for _validate_lock_confirmation()
def test_server_depmgr_validate_lock_confirmation_valid(stage, suite) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    data = {
        "status": "locked",
        "deps_assigned": {},
        "devices": ["dev1"],
    }

    # Act
    assigned, devices = depmgr._validate_lock_confirmation(data, suite, set())

    # Assert
    assert assigned == {}
    assert devices == {"dev1"}


def test_server_depmgr_validate_lock_confirmation_invalid_status(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    data = {"status": "error"}

    # Act / Assert
    with pytest.raises(ValueError, match="Unexpected lock response"):
        depmgr._validate_lock_confirmation(data, suite, set())


def test_server_depmgr_validate_lock_confirmation_invalid_fields(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    data = {
        "status": "locked",
        "deps_assigned": [],
        "devices": ["dev1"],
    }

    # Act / Assert
    with pytest.raises(ValueError, match="Invalid lock confirmation fields"):
        depmgr._validate_lock_confirmation(data, suite, set())


def test_server_depmgr_validate_lock_confirmation_device_mismatch(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    data = {
        "status": "locked",
        "deps_assigned": {},
        "devices": ["dev2"],
    }

    # Act / Assert
    with pytest.raises(
        ValueError, match="Server's device list does not match its assignments"
    ):
        depmgr._validate_lock_confirmation(data, suite, set())


def test_server_depmgr_validate_lock_confirmation_device_outside_stage(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    suite.deps_static = {"dev1", "unknown"}
    data = {
        "status": "locked",
        "deps_assigned": {},
        "devices": ["dev1", "unknown"],
    }

    # Act / Assert
    with pytest.raises(
        ValueError, match="Server assigned a device outside this stage"
    ):
        depmgr._validate_lock_confirmation(data, suite, set())


def test_server_depmgr_validate_lock_confirmation_existing_devices(
    stage, suite
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    existing_devices = {"dev2"}
    data = {
        "status": "locked",
        "deps_assigned": {},
        "devices": ["dev1", "dev2"],
    }

    # Act
    assigned, devices = depmgr._validate_lock_confirmation(
        data, suite, existing_devices
    )

    # Assert
    assert assigned == {}
    assert devices == {"dev1", "dev2"}


# Tests for _update_local_session()
def test_server_depmgr_update_local_session_partial(stage, suite) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    depmgr.active_sessions[suite] = ("1234-5678-9014", {"dev1", "dev2"})

    # Act
    depmgr._update_local_session(
        suite, "1234-5678-9014", {"dev1", "dev2"}, {"dev1"}, False
    )

    # Assert
    assert depmgr.active_sessions[suite] == ("1234-5678-9014", {"dev2"})


def test_server_depmgr_update_local_session_close(stage, suite) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    depmgr.active_sessions[suite] = ("1234-5678-9014", {"dev1"})

    # Act
    depmgr._update_local_session(
        suite, "1234-5678-9014", {"dev1"}, {"dev1"}, True
    )

    # Assert
    assert suite not in depmgr.active_sessions


# Tests for _send_lock_request()
def test_server_depmgr_send_lock_request_success(stage, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    payload = {"deps_static": ["dev1"], "deps_dynamic": {}}

    def fake_post(url, json, timeout):
        assert url == "http://localhost:8081/lock"
        assert json == payload
        assert timeout == 5
        return FakeResponse(200)

    monkeypatch.setattr("medusa.depmgr.requests.post", fake_post)

    # Act
    response = depmgr._send_lock_request(payload, None)

    # Assert
    assert response.status_code == 200


def test_server_depmgr_send_lock_request_dependencies_unavailable(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        lambda *args, **kwargs: FakeResponse(409),
    )

    # Act
    response = depmgr._send_lock_request({}, None)

    # Assert
    assert response is None
    assert "dependencies unavailable" in caplog.text


def test_server_depmgr_send_lock_request_session_not_found(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        lambda *args, **kwargs: FakeResponse(404),
    )

    # Act
    response = depmgr._send_lock_request({}, "1234-5678-9014")

    # Assert
    assert response is None
    assert "Session '1234-5678-9014' no longer exists" in caplog.text


def test_server_depmgr_send_lock_request_connection_error(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    def raise_connection_error(*args, **kwargs):
        raise requests.ConnectionError("Server unavailable")

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        raise_connection_error,
    )

    # Act
    response = depmgr._send_lock_request({}, None)

    # Assert
    assert response is None
    assert "Lock request failed: Server unavailable" in caplog.text


# Tests for _send_free_request()
def test_server_depmgr_send_free_request_success(stage, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    payload = {"session_id": "1234-5678-9014"}

    def fake_post(url, json, timeout):
        assert url == "http://localhost:8081/free"
        assert json == payload
        assert timeout == 5
        return FakeResponse(200)

    monkeypatch.setattr("medusa.depmgr.requests.post", fake_post)

    # Act
    response = depmgr._send_free_request(payload)

    # Assert
    assert response.status_code == 200


def test_server_depmgr_send_free_request_session_not_found(
    stage, monkeypatch
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    payload = {"session_id": "1234-5678-9014"}

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        lambda *args, **kwargs: FakeResponse(404),
    )

    # Act
    response = depmgr._send_free_request(payload)

    # Assert
    assert response.status_code == 404


def test_server_depmgr_send_free_request_http_error(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    payload = {"session_id": "1234-5678-9014"}

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        lambda *args, **kwargs: FakeResponse(
            500, text="Internal Server Error"
        ),
    )

    # Act
    response = depmgr._send_free_request(payload)

    # Assert
    assert response is None
    assert "Server rejected free request: 500" in caplog.text


def test_server_depmgr_send_free_request_connection_error(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    payload = {"session_id": "1234-5678-9014"}

    def raise_connection_error(*args, **kwargs):
        raise requests.ConnectionError("Server unavailable")

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        raise_connection_error,
    )

    # Act
    response = depmgr._send_free_request(payload)

    # Assert
    assert response is None
    assert "Failed to release session: Server unavailable" in caplog.text


# Tests for _send_keepalive_request()
def test_server_depmgr_send_keepalive_request_success(
    stage, monkeypatch
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"

    def fake_post(url, json, timeout):
        assert url == "http://localhost:8081/alive"
        assert json == {"session_id": session_id}
        assert timeout == 5
        return FakeResponse(200)

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        fake_post,
    )

    # Act
    response = depmgr._send_keepalive_request(session_id)

    # Assert
    assert response is True


def test_server_depmgr_send_keepalive_request_http_error(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        lambda *args, **kwargs: FakeResponse(
            500, text="Internal Server Error"
        ),
    )

    # Act
    response = depmgr._send_keepalive_request(session_id)

    # Assert
    assert response is False
    assert "Keepalive request failed: 500" in caplog.text


def test_server_depmgr_send_keepalive_request_connection_error(
    stage, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"

    def raise_connection_error(*args, **kwargs):
        raise requests.ConnectionError("Server unavailable")

    monkeypatch.setattr(
        "medusa.depmgr.requests.post",
        raise_connection_error,
    )

    # Act
    response = depmgr._send_keepalive_request(session_id)

    # Assert
    assert response is False
    assert (
        f"Keepalive request failed for session {session_id}: Server unavailable"
        in caplog.text
    )


# Tests for try_lock()
def test_server_depmgr_try_lock_success(stage, suite, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    devices = {"dev1", "dev2"}

    monkeypatch.setattr(
        depmgr,
        "_get_session_data",
        lambda suite: (None, set()),
    )
    monkeypatch.setattr(
        depmgr,
        "_build_lock_payload",
        lambda suite, session_id: {
            "deps_static": ["dev1"],
            "deps_dynamic": {},
        },
    )
    monkeypatch.setattr(
        depmgr,
        "_send_lock_request",
        lambda payload, session_id: FakeResponse(200),
    )
    monkeypatch.setattr(
        depmgr,
        "_extract_session_id",
        lambda response, session_id: (
            {"session_id": "1234-5678-9014"},
            "1234-5678-9014",
        ),
    )
    monkeypatch.setattr(
        depmgr,
        "_validate_lock_confirmation",
        lambda data, suite, existing_devices: ({}, devices),
    )

    # Act
    response = depmgr.try_lock(suite)

    # Assert
    assert response is True
    assert depmgr.active_sessions[suite] == (session_id, devices)


def test_server_depmgr_try_lock_request_failed(
    stage, suite, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    monkeypatch.setattr(
        depmgr,
        "_get_session_data",
        lambda suite: (None, set()),
    )
    monkeypatch.setattr(
        depmgr, "_build_lock_payload", lambda suite, session_id: {}
    )
    monkeypatch.setattr(
        depmgr,
        "_send_lock_request",
        lambda payload, session_id: None,
    )

    # Act
    response = depmgr.try_lock(suite)

    # Assert
    assert response is False
    assert depmgr.active_sessions == {}
    assert "Failed to send lock request" in caplog.text


def test_server_depmgr_try_lock_request_invalid_session_id(
    stage, suite, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")

    monkeypatch.setattr(
        depmgr,
        "_get_session_data",
        lambda suite: (None, set()),
    )
    monkeypatch.setattr(
        depmgr,
        "_build_lock_payload",
        lambda suite, session_id: {},
    )
    monkeypatch.setattr(
        depmgr,
        "_send_lock_request",
        lambda payload, session_id: FakeResponse(200),
    )
    monkeypatch.setattr(
        depmgr,
        "_extract_session_id",
        lambda response, session_id: None,
    )

    # Act
    response = depmgr.try_lock(suite)

    # Assert
    assert response is False
    assert depmgr.active_sessions == {}
    assert "Failed to extract session ID" in caplog.text


def test_server_depmgr_try_lock_request_invalid_confirmation(
    stage, suite, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    released_sessions = []

    def raise_value_error(data, suite, existing_devices):
        raise ValueError("Invalid confirmation")

    monkeypatch.setattr(
        depmgr,
        "_get_session_data",
        lambda suite: (None, set()),
    )
    monkeypatch.setattr(
        depmgr,
        "_build_lock_payload",
        lambda suite, session_id: {},
    )
    monkeypatch.setattr(
        depmgr,
        "_send_lock_request",
        lambda payload, session_id: FakeResponse(200),
    )
    monkeypatch.setattr(
        depmgr,
        "_extract_session_id",
        lambda response, session_id: (
            {"session_id": "1234-5678-9014"},
            "1234-5678-9014",
        ),
    )
    monkeypatch.setattr(
        depmgr, "_validate_lock_confirmation", raise_value_error
    )
    monkeypatch.setattr(
        depmgr,
        "_release_invalid_session",
        lambda session_id: released_sessions.append(session_id),
    )

    # Act
    response = depmgr.try_lock(suite)

    # Assert
    assert response is False
    assert depmgr.active_sessions == {}
    assert released_sessions == [session_id]
    assert "Invalid lock confirmation" in caplog.text


def test_server_depmgr_try_lock_request_invalid_confirmation_existing_session(
    stage, suite, monkeypatch, caplog
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    existing_devices = {"dev1"}
    released_sessions = []

    def raise_value_error(data, suite, existing_devices):
        raise ValueError("Invalid confirmation")

    monkeypatch.setattr(
        depmgr,
        "_get_session_data",
        lambda suite: (session_id, existing_devices),
    )
    monkeypatch.setattr(
        depmgr,
        "_build_lock_payload",
        lambda suite, session_id: {},
    )
    monkeypatch.setattr(
        depmgr,
        "_send_lock_request",
        lambda payload, session_id: FakeResponse(200),
    )
    monkeypatch.setattr(
        depmgr,
        "_extract_session_id",
        lambda response, session_id: (
            {"session_id": session_id},
            session_id,
        ),
    )
    monkeypatch.setattr(
        depmgr,
        "_validate_lock_confirmation",
        raise_value_error,
    )
    monkeypatch.setattr(
        depmgr,
        "_release_invalid_session",
        lambda session_id: released_sessions.append(session_id),
    )

    # Act
    response = depmgr.try_lock(suite)

    # Assert
    assert response is False
    assert depmgr.active_sessions == {}
    assert released_sessions == []
    assert "Invalid lock confirmation" in caplog.text


def test_server_depmgr_try_lock_request_dynamic_success(
    stage, suite, monkeypatch
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    devices = {"dev1", "dev2"}

    dyn_dep = SimpleNamespace(
        has_value=False,
        value=None,
        options={"dev1", "dev2"},
    )
    suite.deps_dynamic = {"$DUT": dyn_dep}

    monkeypatch.setattr(
        depmgr,
        "_get_session_data",
        lambda suite: (None, set()),
    )
    monkeypatch.setattr(
        depmgr,
        "_build_lock_payload",
        lambda suite, session_id: {},
    )
    monkeypatch.setattr(
        depmgr,
        "_send_lock_request",
        lambda payload, session_id: FakeResponse(200),
    )
    monkeypatch.setattr(
        depmgr,
        "_extract_session_id",
        lambda response, session_id: (
            {"session_id": "1234-5678-9014"},
            "1234-5678-9014",
        ),
    )
    monkeypatch.setattr(
        depmgr,
        "_validate_lock_confirmation",
        lambda data, suite, existing_devices: (
            {"$DUT": "dev2"},
            devices,
        ),
    )

    # Act
    response = depmgr.try_lock(suite)

    # Assert
    assert response is True
    assert dyn_dep.value == "dev2"
    assert depmgr.active_sessions[suite] == (session_id, devices)


# Tests for free()
def test_server_depmgr_free(stage, suite, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    devices = {"dev1", "dev2"}
    depmgr.active_sessions[suite] = (session_id, devices)

    sent_payload = {}

    def fake_send_free_request(payload):
        sent_payload.update(payload)
        return FakeResponse(200)

    monkeypatch.setattr(depmgr, "_send_free_request", fake_send_free_request)

    # Act
    depmgr.free(suite)

    # Assert
    assert sent_payload == {"session_id": session_id}
    assert suite not in depmgr.active_sessions


def test_server_depmgr_free_partial(stage, suite, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    devices = {"dev1", "dev2"}
    depmgr.active_sessions[suite] = (session_id, devices)

    sent_payload = {}

    def fake_send_free_request(payload):
        sent_payload.update(payload)
        return FakeResponse(200)

    monkeypatch.setattr(depmgr, "_send_free_request", fake_send_free_request)

    # Act
    depmgr.free(suite, {"dev1"})

    # Assert
    assert sent_payload == {
        "session_id": session_id,
        "devices": ["dev1"],
    }
    assert depmgr.active_sessions[suite] == (session_id, {"dev2"})


def test_server_depmgr_free_session_not_found(
    stage, suite, monkeypatch
) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    devices = {"dev1", "dev2"}
    depmgr.active_sessions[suite] = (session_id, devices)

    sent_payload = {}

    def fake_send_free_request(payload):
        sent_payload.update(payload)
        return FakeResponse(404)

    monkeypatch.setattr(depmgr, "_send_free_request", fake_send_free_request)

    # Act
    depmgr.free(suite, {"dev1"})

    # Assert
    assert sent_payload == {"session_id": session_id, "devices": ["dev1"]}
    assert suite not in depmgr.active_sessions


def test_server_depmgr_free_request_failed(stage, suite, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    session_id = "1234-5678-9014"
    devices = {"dev1", "dev2"}
    depmgr.active_sessions[suite] = (session_id, devices)

    monkeypatch.setattr(
        depmgr,
        "_send_free_request",
        lambda payload: None,
    )

    # Act
    depmgr.free(suite, {"dev1"})

    # Assert
    assert depmgr.active_sessions[suite] == (session_id, devices)


# Tests for keepalive()
def test_server_depmgr_keepalive(stage, suite, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    depmgr.active_sessions[suite] = ("1234-5678-9014", {"dev1"})

    another_suite = FakeSuite()
    depmgr.active_sessions[another_suite] = ("4109-8765-4321", {"dev2"})

    sent_sessions = []

    def fake_send_keepalive_request(session_id):
        sent_sessions.append(session_id)
        return True

    monkeypatch.setattr(
        depmgr, "_send_keepalive_request", fake_send_keepalive_request
    )

    # Act
    depmgr.keepalive()

    # Assert
    assert set(sent_sessions) == {"1234-5678-9014", "4109-8765-4321"}


def test_server_depmgr_keepalive_no_sessions(stage, monkeypatch) -> None:
    # Arrange
    depmgr = ServerDepManager(stage, "http://localhost:8081")
    sent_sessions = []

    monkeypatch.setattr(
        depmgr,
        "_send_keepalive_request",
        lambda session_id: sent_sessions.append(session_id),
    )

    # Act
    depmgr.keepalive()

    # Assert
    assert sent_sessions == []


# Tests for get_dep_manager()
def test_get_dep_manager_with_server(stage) -> None:
    # Arrange
    settings = SimpleNamespace(server_url="http://localhost:8081")

    # Act
    depmgr = get_dep_manager(stage, settings)

    # Assert
    assert isinstance(depmgr, ServerDepManager)
    assert depmgr.server_url == "http://localhost:8081"


def test_get_dep_manager_without_server(stage) -> None:
    # Arrange
    settings = SimpleNamespace(server_url=None)

    # Act
    depmgr = get_dep_manager(stage, settings)

    # Assert
    assert isinstance(depmgr, LocalDepManager)
