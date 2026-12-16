from collections.abc import Callable
from types import SimpleNamespace
from typing import Literal, cast

import pytest
import requests

from medusa.data import Stage
from medusa.depmgr import (
    DepManagerError,
    LocalDepManager,
    ServerDepManager,
    get_dep_manager,
)
from medusa.settings import Settings
from medusa.suite import DynDep, Suite

URL = "http://localhost:8081"
SESSION_ID = "1234-5678-9014"
DEFAULT_RESPONSE = object()


# Mocks
class FakeSuite:
    def __init__(self) -> None:
        self.full_name = "suite"
        self.deps_static = {"dev1"}
        self.deps_dynamic: dict[str, DynDep] = {}

    @property
    def deps(self) -> set[str]:
        return set(self.deps_static) | {
            dyn.value for dyn in self.deps_dynamic.values()
        }


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        data: dict | list | None = None,
        text: str = "",
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text
        self._json_error = json_error

    def json(self) -> dict | list:
        if self._json_error:
            raise self._json_error
        return self._data


def dyn_dep(options: set[str], value: str | None = None) -> DynDep:
    dep = DynDep(options)

    if value is not None:
        dep.value = value

    return dep


@pytest.fixture
def stage() -> Stage:
    return cast(
        Stage,
        SimpleNamespace(
            deps_static_cnt={"dev1": 1, "dev2": 1}, deps_dynamic_cnt={}
        ),
    )


@pytest.fixture
def suite() -> Suite:
    return cast(Suite, FakeSuite())


@pytest.fixture
def local_depmgr(stage: Stage) -> LocalDepManager:
    return LocalDepManager(stage)


@pytest.fixture
def server_depmgr(stage: Stage) -> ServerDepManager:
    return ServerDepManager(stage, URL)


@pytest.fixture
def fake_post(monkeypatch: pytest.MonkeyPatch):
    """Replace requests.post with a fake that returns (or raises) `result`.
    Returns the list of recorded (url, json, timeout) calls."""

    calls = []

    def install(result):
        def _post(url, json, timeout):
            calls.append((url, json, timeout))
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr("medusa.depmgr.requests.post", _post)
        return calls

    return install


@pytest.fixture
def patch_lock_flow(
    server_depmgr: ServerDepManager, monkeypatch: pytest.MonkeyPatch
):
    """Stub the server-facing steps of ServerDepManager.try_lock().
    Returns the list of session IDs passed to _release_invalid_session()."""

    def install(
        response=DEFAULT_RESPONSE,
        extracted=({"session_id": SESSION_ID}, SESSION_ID),
        confirmation=({}, {"dev1"}),
    ):
        if response is DEFAULT_RESPONSE:
            response = FakeResponse(200)

        def validate(data, suite, existing_devices):
            if isinstance(confirmation, Exception):
                raise confirmation
            return confirmation

        released = []
        monkeypatch.setattr(
            server_depmgr, "_send_lock_request", lambda *_: response
        )
        monkeypatch.setattr(
            server_depmgr, "_extract_session_id", lambda *_: extracted
        )
        monkeypatch.setattr(
            server_depmgr, "_validate_lock_confirmation", validate
        )
        monkeypatch.setattr(
            server_depmgr, "_release_invalid_session", released.append
        )
        return released

    return install


# Tests for LocalDepManager
# Test for LocalDepManager.__init__()
def test_local_depmgr_init(local_depmgr: LocalDepManager) -> None:
    # Assert
    assert local_depmgr.all == {"dev1", "dev2"}
    assert local_depmgr.available == {"dev1", "dev2"}
    assert local_depmgr.in_use == set()


# Tests for LocalDepManager.try_lock()
def test_local_depmgr_try_lock_success(
    local_depmgr: LocalDepManager, suite: Suite
) -> None:
    # Act
    result = local_depmgr.try_lock(suite)

    # Assert
    assert result is True
    assert local_depmgr.available == {"dev2"}
    assert local_depmgr.in_use == {"dev1"}


def test_local_depmgr_try_lock_static_unavailable(
    local_depmgr: LocalDepManager, suite: Suite
) -> None:
    # Arrange
    local_depmgr.available.remove("dev1")
    local_depmgr.in_use.add("dev1")

    # Act
    result = local_depmgr.try_lock(suite)

    # Assert
    assert result is False
    assert local_depmgr.available == {"dev2"}
    assert local_depmgr.in_use == {"dev1"}


@pytest.mark.parametrize(
    ("deps_static", "dep", "busy", "expected_value"),
    [
        pytest.param(
            {"dev1"},
            dyn_dep({"dev1", "dev2"}),
            set(),
            "dev2",
            id="static_excluded_from_options",
        ),
        pytest.param(
            set(),
            dyn_dep({"dev1", "dev2"}, value="dev2"),
            set(),
            "dev2",
            id="preset_value",
        ),
        pytest.param(
            set(),
            dyn_dep({"dev1", "dev2"}),
            {"dev1"},
            "dev2",
            id="busy_option_skipped",
        ),
    ],
)
def test_local_depmgr_try_lock_dynamic_success(
    local_depmgr: LocalDepManager,
    suite: Suite,
    deps_static: set[str],
    dep: DynDep,
    busy: set[str],
    expected_value: str,
) -> None:
    # Arrange
    suite.deps_static = frozenset(deps_static)
    suite.deps_dynamic = {"$DUT": dep}
    local_depmgr.available -= busy
    local_depmgr.in_use |= busy

    # Act
    result = local_depmgr.try_lock(suite)

    # Assert
    assert result is True
    assert dep.value == expected_value
    assert local_depmgr.in_use == deps_static | busy | {expected_value}
    assert local_depmgr.available == local_depmgr.all - local_depmgr.in_use


def test_local_depmgr_try_lock_dynamic_failed(
    local_depmgr: LocalDepManager,
    suite: Suite,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    suite.deps_static = cast(frozenset[str], set())
    suite.deps_dynamic = {"$DUT": dyn_dep({"dev1", "dev2"})}

    monkeypatch.setattr(
        "medusa.depmgr.resolve_dynamic_dependencies",
        lambda available_options: None,
    )

    # Act
    result = local_depmgr.try_lock(suite)

    # Assert
    assert result is False
    assert local_depmgr.available == {"dev1", "dev2"}
    assert local_depmgr.in_use == set()


# Tests for LocalDepManager.free()
@pytest.mark.parametrize(
    ("devices", "expected_available", "expected_in_use"),
    [
        pytest.param(None, {"dev1", "dev2"}, set(), id="all"),
        pytest.param({"dev1"}, {"dev1"}, {"dev2"}, id="partial"),
    ],
)
def test_local_depmgr_free(
    local_depmgr: LocalDepManager,
    suite: Suite,
    devices: set[str] | None,
    expected_available: set[str],
    expected_in_use: set[str],
) -> None:
    # Arrange
    suite.deps_static = cast(frozenset[str], {"dev1", "dev2"})
    local_depmgr.available.clear()
    local_depmgr.in_use.update({"dev1", "dev2"})

    # Act
    local_depmgr.free(suite, devices)

    # Assert
    assert local_depmgr.available == expected_available
    assert local_depmgr.in_use == expected_in_use


@pytest.mark.parametrize(
    "devices",
    [
        pytest.param({"unknown"}, id="outside_stage"),
        pytest.param({"dev1"}, id="not_in_use"),
    ],
)
def test_local_depmgr_free_invalid_devices(
    local_depmgr: LocalDepManager, suite: Suite, devices: set[str]
) -> None:
    # Act / Assert
    with pytest.raises(AssertionError):
        local_depmgr.free(suite, devices)


# Tests for ServerDepManager
# Test for ServerDepManager.__init__()
def test_server_depmgr_init(server_depmgr: ServerDepManager) -> None:
    # Assert
    assert server_depmgr.all == {"dev1", "dev2"}
    assert server_depmgr.active_sessions == {}
    assert server_depmgr.server_url == URL


# Tests for _get_session_data()
def test_server_depmgr_get_session_data_empty(
    server_depmgr: ServerDepManager, suite: Suite
) -> None:
    # Act
    session_id, devices = server_depmgr._get_session_data(suite)

    # Assert
    assert session_id is None
    assert devices == set()


def test_server_depmgr_get_session_data_existing(
    server_depmgr: ServerDepManager, suite: Suite
) -> None:
    # Arrange
    server_depmgr.active_sessions[suite] = (SESSION_ID, {"dev1", "dev2"})

    # Act
    session_id, devices = server_depmgr._get_session_data(suite)

    # Assert
    assert session_id == SESSION_ID
    assert devices == {"dev1", "dev2"}


# Tests for _build_lock_payload()
@pytest.mark.parametrize(
    ("session_id", "expected_extra"),
    [
        pytest.param(None, {}, id="new_session"),
        pytest.param(
            SESSION_ID, {"session_id": SESSION_ID}, id="existing_session"
        ),
    ],
)
def test_server_depmgr_build_lock_payload(
    server_depmgr: ServerDepManager,
    suite: Suite,
    session_id: str | None,
    expected_extra: dict[str, str],
) -> None:
    # Act
    payload = server_depmgr._build_lock_payload(suite, session_id)

    # Assert
    assert payload == {
        "deps_static": ["dev1"],
        "deps_dynamic": {},
        **expected_extra,
    }


# Tests for _build_free_payload()
@pytest.mark.parametrize(
    ("devices", "close_session", "expected"),
    [
        pytest.param(
            {"dev1"},
            False,
            {"session_id": SESSION_ID, "devices": ["dev1"]},
            id="partial",
        ),
        pytest.param(
            {"dev1", "dev2"},
            True,
            {"session_id": SESSION_ID},
            id="close_session",
        ),
    ],
)
def test_server_depmgr_build_free_payload(
    server_depmgr: ServerDepManager,
    devices: set[str],
    close_session: bool,
    expected: dict[str, str],
) -> None:
    # Act
    payload = server_depmgr._build_free_payload(
        SESSION_ID, devices, close_session
    )

    # Assert
    assert payload == expected


# Tests for _get_devices_to_free()
@pytest.mark.parametrize(
    ("devices", "expected"),
    [
        pytest.param(None, {"dev1", "dev2"}, id="all"),
        pytest.param({"dev1"}, {"dev1"}, id="partial"),
        pytest.param({"dev3"}, None, id="not_owned"),
    ],
)
def test_server_depmgr_get_devices_to_free(
    server_depmgr: ServerDepManager,
    devices: set[str] | None,
    expected: set[str] | None,
) -> None:
    # Act
    result = server_depmgr._get_devices_to_free(
        SESSION_ID, {"dev1", "dev2"}, devices
    )

    # Assert
    assert result == expected


# Tests for _extract_session_id()
@pytest.mark.parametrize(
    "session_id",
    [
        pytest.param(None, id="new_session"),
        pytest.param(SESSION_ID, id="existing_session"),
    ],
)
def test_server_depmgr_extract_session_id(
    server_depmgr: ServerDepManager, session_id: str | None
) -> None:
    # Arrange
    response = FakeResponse(200, {"session_id": SESSION_ID})

    # Act
    result = server_depmgr._extract_session_id(
        cast(requests.Response, response), session_id
    )

    # Assert
    assert result == ({"session_id": SESSION_ID}, SESSION_ID)


@pytest.mark.parametrize(
    ("response", "session_id", "log"),
    [
        pytest.param(
            FakeResponse(200, {}),
            None,
            "Missing or invalid session_id",
            id="missing",
        ),
        pytest.param(
            FakeResponse(200, {"session_id": ""}),
            None,
            "Missing or invalid session_id",
            id="empty",
        ),
        pytest.param(
            FakeResponse(200, {"session_id": 123}),
            None,
            "Missing or invalid session_id",
            id="not_a_string",
        ),
        pytest.param(
            FakeResponse(200, {"session_id": "different-session"}),
            SESSION_ID,
            "Server returned a different session_id",
            id="mismatch",
        ),
        pytest.param(
            FakeResponse(200, []),
            None,
            "must be a JSON object",
            id="not_a_dict",
        ),
        pytest.param(
            FakeResponse(200, json_error=ValueError("Invalid JSON")),
            None,
            "Invalid JSON",
            id="invalid_json",
        ),
    ],
)
def test_server_depmgr_extract_session_id_invalid(
    server_depmgr: ServerDepManager,
    caplog: pytest.LogCaptureFixture,
    response: FakeResponse,
    session_id: str | None,
    log: str,
) -> None:
    # Act
    result = server_depmgr._extract_session_id(
        cast(requests.Response, response), session_id
    )

    # Assert
    assert result is None
    assert log in caplog.text


# Tests for _validate_dynamic_assignments()
def test_server_depmgr_validate_dynamic_assignments_valid(
    server_depmgr: ServerDepManager, suite: Suite
) -> None:
    # Arrange
    suite.deps_dynamic = {"$DUT": dyn_dep({"dev1", "dev2"})}

    # Act
    server_depmgr._validate_dynamic_assignments({"$DUT": "dev1"}, suite)

    # Assert must not raise


@pytest.mark.parametrize(
    ("dep", "assigned", "match"),
    [
        pytest.param(
            dyn_dep({"dev1"}),
            {},
            "Dynamic dependency assignments do not match",
            id="missing",
        ),
        pytest.param(
            dyn_dep({"dev1"}),
            {"$DUT": "dev2"},
            "Invalid assignment",
            id="invalid_device",
        ),
        pytest.param(
            dyn_dep({"dev1", "dev2"}, value="dev1"),
            {"$DUT": "dev2"},
            "but it was expected to be",
            id="value_mismatch",
        ),
        pytest.param(
            dyn_dep({"dev1"}),
            {"$DUT": "dev1", "$HOST": "dev2"},
            "Dynamic dependency assignments do not match",
            id="unexpected_extra",
        ),
        pytest.param(
            dyn_dep({"dev1"}),
            {"$DUT": 1},
            "Invalid assignment",
            id="not_a_string",
        ),
    ],
)
def test_server_depmgr_validate_dynamic_assignments_invalid(
    server_depmgr: ServerDepManager,
    suite: Suite,
    dep: DynDep,
    assigned: dict[str, str],
    match: str,
) -> None:
    # Arrange
    suite.deps_dynamic = {"$DUT": dep}

    # Act / Assert
    with pytest.raises(ValueError, match=match):
        server_depmgr._validate_dynamic_assignments(assigned, suite)


# Tests for _validate_lock_confirmation()
@pytest.mark.parametrize(
    ("existing_devices", "devices"),
    [
        pytest.param(set(), ["dev1"], id="new_session"),
        pytest.param({"dev2"}, ["dev1", "dev2"], id="existing_session"),
    ],
)
def test_server_depmgr_validate_lock_confirmation_valid(
    server_depmgr: ServerDepManager,
    suite: Suite,
    existing_devices: set[str],
    devices: list[str],
) -> None:
    # Arrange
    data = {
        "status": "locked",
        "deps_assigned": {},
        "devices": devices,
    }

    # Act
    assigned, concrete = server_depmgr._validate_lock_confirmation(
        data, suite, existing_devices
    )

    # Assert
    assert assigned == {}
    assert concrete == set(devices)


@pytest.mark.parametrize(
    ("deps_static", "data", "match"),
    [
        pytest.param(
            {"dev1"},
            {"status": "error"},
            "Unexpected lock response",
            id="invalid_status",
        ),
        pytest.param(
            {"dev1"},
            {"status": "locked", "deps_assigned": [], "devices": ["dev1"]},
            "Invalid lock confirmation fields",
            id="invalid_fields",
        ),
        pytest.param(
            {"dev1"},
            {"status": "locked", "deps_assigned": {}, "devices": ["dev2"]},
            "Server's device list does not match its assignments",
            id="device_mismatch",
        ),
        pytest.param(
            {"dev1", "unknown"},
            {
                "status": "locked",
                "deps_assigned": {},
                "devices": ["dev1", "unknown"],
            },
            "Server assigned a device outside this stage",
            id="outside_stage",
        ),
        pytest.param(
            {"dev1"},
            {"status": "locked", "deps_assigned": {}, "devices": "dev1"},
            "Invalid lock confirmation fields",
            id="devices_not_a_list",
        ),
        pytest.param(
            {"dev1"},
            {"status": "locked", "deps_assigned": {}, "devices": ["dev1", 1]},
            "Invalid lock confirmation fields",
            id="device_not_a_string",
        ),
    ],
)
def test_server_depmgr_validate_lock_confirmation_invalid(
    server_depmgr: ServerDepManager,
    suite: Suite,
    deps_static: set[str],
    data: dict,
    match: str,
) -> None:
    # Arrange
    suite.deps_static = frozenset(deps_static)

    # Act / Assert
    with pytest.raises(ValueError, match=match):
        server_depmgr._validate_lock_confirmation(data, suite, set())


# Tests for _update_local_session()
@pytest.mark.parametrize(
    ("session_devices", "close_session", "expected"),
    [
        pytest.param(
            {"dev1", "dev2"}, False, (SESSION_ID, {"dev2"}), id="partial"
        ),
        pytest.param({"dev1"}, True, None, id="close"),
    ],
)
def test_server_depmgr_update_local_session(
    server_depmgr: ServerDepManager,
    suite: Suite,
    session_devices: set[str],
    close_session: bool,
    expected: tuple | None,
) -> None:
    # Arrange
    server_depmgr.active_sessions[suite] = (SESSION_ID, session_devices)

    # Act
    server_depmgr._update_local_session(
        suite, SESSION_ID, session_devices, {"dev1"}, close_session
    )

    # Assert
    assert server_depmgr.active_sessions.get(suite) == expected


# Tests for _send_lock_request()
def test_server_depmgr_send_lock_request_success(
    server_depmgr: ServerDepManager, fake_post: Callable[..., list]
) -> None:
    # Arrange
    payload = {"deps_static": ["dev1"], "deps_dynamic": {}}
    calls = fake_post(FakeResponse(200))

    # Act
    response = server_depmgr._send_lock_request(payload, None)

    # Assert
    assert response is not None
    assert response.status_code == 200
    assert calls == [(f"{URL}/lock", payload, 5)]


@pytest.mark.parametrize(
    ("result", "session_id", "error"),
    [
        pytest.param(
            FakeResponse(409),
            None,
            None,
            id="dependencies_unavailable",
        ),
        pytest.param(
            FakeResponse(404),
            SESSION_ID,
            f"Session '{SESSION_ID}' no longer exists on the server.",
            id="session_not_found",
        ),
        pytest.param(
            requests.ConnectionError("Server unavailable"),
            None,
            "Lock request failed: Server unavailable",
            id="connection_error",
        ),
        pytest.param(
            FakeResponse(404, text="Not Found"),
            None,
            "Lock request failed: 404 Not Found",
            id="not_found_without_session",
        ),
        pytest.param(
            FakeResponse(500, text="Internal Server Error"),
            None,
            "Lock request failed: 500 Internal Server Error",
            id="http_error",
        ),
    ],
)
def test_server_depmgr_send_lock_request_failure(
    server_depmgr: ServerDepManager,
    fake_post: Callable[..., list],
    caplog: pytest.LogCaptureFixture,
    result,
    session_id,
    error,
) -> None:
    # Arrange
    fake_post(result)
    caplog.set_level("DEBUG")

    # Act & Assert
    if error is None:
        response = server_depmgr._send_lock_request({}, session_id)
        assert response is None
    else:
        with pytest.raises(DepManagerError) as exc_info:
            server_depmgr._send_lock_request({}, session_id)
        assert str(exc_info.value) == error


# Tests for _send_free_request()
@pytest.mark.parametrize(
    "status_code",
    [
        pytest.param(200, id="success"),
        pytest.param(404, id="session_not_found"),
    ],
)
def test_server_depmgr_send_free_request_success(
    server_depmgr: ServerDepManager,
    fake_post: Callable[..., list],
    status_code: Literal[200, 404],
) -> None:
    # Arrange
    payload = {"session_id": SESSION_ID}
    calls = fake_post(FakeResponse(status_code))

    # Act
    response = server_depmgr._send_free_request(payload)

    # Assert
    assert response is not None
    assert response.status_code == status_code
    assert calls == [(f"{URL}/free", payload, 5)]


@pytest.mark.parametrize(
    ("result", "log"),
    [
        pytest.param(
            FakeResponse(500, text="Internal Server Error"),
            "Server rejected free request: 500",
            id="http_error",
        ),
        pytest.param(
            requests.ConnectionError("Server unavailable"),
            "Failed to release session: Server unavailable",
            id="connection_error",
        ),
    ],
)
def test_server_depmgr_send_free_request_failure(
    server_depmgr: ServerDepManager,
    fake_post: Callable[..., list],
    caplog: pytest.LogCaptureFixture,
    result,
    log,
) -> None:
    # Arrange
    payload = {"session_id": SESSION_ID}
    fake_post(result)

    # Act
    response = server_depmgr._send_free_request(payload)

    # Assert
    assert response is None
    assert log in caplog.text


# Tests for _send_keepalive_request()
def test_server_depmgr_send_keepalive_request_success(
    server_depmgr: ServerDepManager, fake_post: Callable[..., list]
) -> None:
    # Arrange
    calls = fake_post(FakeResponse(200))

    # Act
    response = server_depmgr._send_keepalive_request(SESSION_ID)

    # Assert
    assert response is True
    assert calls == [(f"{URL}/alive", {"session_id": SESSION_ID}, 5)]


@pytest.mark.parametrize(
    ("result", "log"),
    [
        pytest.param(
            FakeResponse(500, text="Internal Server Error"),
            "Keepalive request failed: 500",
            id="http_error",
        ),
        pytest.param(
            requests.ConnectionError("Server unavailable"),
            f"Keepalive request failed for session {SESSION_ID}: "
            "Server unavailable",
            id="connection_error",
        ),
    ],
)
def test_server_depmgr_send_keepalive_request_failure(
    server_depmgr: ServerDepManager,
    fake_post: Callable[..., list],
    caplog: pytest.LogCaptureFixture,
    result,
    log,
) -> None:
    # Arrange
    fake_post(result)

    # Act
    response = server_depmgr._send_keepalive_request(SESSION_ID)

    # Assert
    assert response is False
    assert log in caplog.text


# Tests for try_lock()
def test_server_depmgr_try_lock_success(
    server_depmgr: ServerDepManager,
    suite: Suite,
    patch_lock_flow: Callable[..., list],
) -> None:
    # Arrange
    dep = dyn_dep({"dev1", "dev2"})
    suite.deps_dynamic = {"DUT": dep}
    devices = {"dev1", "dev2"}
    patch_lock_flow(confirmation=({"DUT": "dev2"}, devices))

    # Act
    response = server_depmgr.try_lock(suite)

    # Assert
    assert response is True
    assert dep.value == "dev2"
    assert server_depmgr.active_sessions[suite] == (SESSION_ID, devices)


@pytest.mark.parametrize(
    ("response", "extracted", "log"),
    [
        pytest.param(None, None, None, id="dependencies_unavailable"),
        pytest.param(
            FakeResponse(200),
            None,
            None,
            id="invalid_session_id",
        ),
    ],
)
def test_server_depmgr_try_lock_request_failure(
    server_depmgr: ServerDepManager,
    suite: Suite,
    patch_lock_flow: Callable[..., list],
    caplog: pytest.LogCaptureFixture,
    response,
    extracted,
    log,
) -> None:
    # Arrange
    patch_lock_flow(response=response, extracted=extracted)

    # Act
    response = server_depmgr.try_lock(suite)

    # Assert
    assert response is False
    assert server_depmgr.active_sessions == {}
    if log is not None:
        assert log in caplog.text
    else:
        assert caplog.text == ""


@pytest.mark.parametrize(
    ("session", "expected_released"),
    [
        pytest.param((None, set()), [SESSION_ID], id="new_session"),
        pytest.param((SESSION_ID, {"dev1"}), [], id="existing_session"),
    ],
)
def test_server_depmgr_try_lock_request_invalid_confirmation(
    server_depmgr: ServerDepManager,
    suite: Suite,
    patch_lock_flow: Callable[..., list],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    session: tuple | None,
    expected_released: list[str],
) -> None:
    # Arrange
    monkeypatch.setattr(
        server_depmgr,
        "_get_session_data",
        lambda suite: session,
    )
    released = patch_lock_flow(confirmation=ValueError("Invalid confirmation"))

    # Act
    result = server_depmgr.try_lock(suite)

    # Assert
    assert result is False
    assert server_depmgr.active_sessions == {}
    assert released == expected_released
    assert "Invalid lock confirmation" in caplog.text


def test_server_depmgr_try_lock_extends_session(
    server_depmgr: ServerDepManager,
    suite: Suite,
    patch_lock_flow: Callable[..., list],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    server_depmgr.active_sessions[suite] = (SESSION_ID, {"dev2"})
    patch_lock_flow(confirmation=({}, {"dev1", "dev2"}))
    sent = []

    def fake_send_lock_request(
        payload: dict,
        session_id: str | None,
    ) -> requests.Response:
        sent.append((payload, session_id))
        return cast(requests.Response, FakeResponse(200))

    monkeypatch.setattr(
        server_depmgr,
        "_send_lock_request",
        fake_send_lock_request,
    )

    # Act
    result = server_depmgr.try_lock(suite)

    # Assert
    assert result is True
    assert sent == [
        (
            {
                "deps_static": ["dev1"],
                "deps_dynamic": {},
                "session_id": SESSION_ID,
            },
            SESSION_ID,
        )
    ]
    assert server_depmgr.active_sessions[suite] == (
        SESSION_ID,
        {"dev1", "dev2"},
    )


# Tests for free()
@pytest.mark.parametrize(
    ("devices", "response", "expected_payloads", "expected_session"),
    [
        pytest.param(
            None,
            FakeResponse(200),
            [{"session_id": SESSION_ID}],
            None,
            id="all",
        ),
        pytest.param(
            {"dev1"},
            FakeResponse(200),
            [{"session_id": SESSION_ID, "devices": ["dev1"]}],
            (SESSION_ID, {"dev2"}),
            id="partial",
        ),
        pytest.param(
            {"dev1"},
            FakeResponse(404),
            [{"session_id": SESSION_ID, "devices": ["dev1"]}],
            None,
            id="session_not_found",
        ),
        pytest.param(
            {"dev1"},
            None,
            [{"session_id": SESSION_ID, "devices": ["dev1"]}],
            (SESSION_ID, {"dev1", "dev2"}),
            id="request_failed",
        ),
        pytest.param(
            {"dev1", "dev2"},
            FakeResponse(200),
            [{"session_id": SESSION_ID}],
            None,
            id="all_remaining_closes_session",
        ),
        pytest.param(
            {"dev3"},
            FakeResponse(200),
            [],
            (SESSION_ID, {"dev1", "dev2"}),
            id="not_owned_no_request",
        ),
        pytest.param(
            set(),
            FakeResponse(200),
            [],
            (SESSION_ID, {"dev1", "dev2"}),
            id="empty_no_request",
        ),
    ],
)
def test_server_depmgr_free(
    server_depmgr: ServerDepManager,
    suite: Suite,
    monkeypatch: pytest.MonkeyPatch,
    devices: set[str] | None,
    response: FakeResponse | None,
    expected_payloads: list[dict],
    expected_session: tuple | None,
) -> None:
    # Arrange
    server_depmgr.active_sessions[suite] = (SESSION_ID, {"dev1", "dev2"})
    sent_payloads = []

    def fake_send_free_request(payload: dict):
        sent_payloads.append(payload)
        return response

    monkeypatch.setattr(
        server_depmgr, "_send_free_request", fake_send_free_request
    )

    # Act
    server_depmgr.free(suite, devices)

    # Assert
    assert sent_payloads == expected_payloads
    assert server_depmgr.active_sessions.get(suite) == expected_session


def test_server_depmgr_free_without_session(
    server_depmgr: ServerDepManager,
    suite: Suite,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Arrange
    monkeypatch.setattr(
        server_depmgr,
        "_send_free_request",
        lambda payload: pytest.fail("No request expected"),
    )

    # Act
    server_depmgr.free(suite)

    # Assert
    assert server_depmgr.active_sessions == {}
    assert "No active sessions found" in caplog.text


# Tests for keepalive()
@pytest.mark.parametrize(
    "session_ids",
    [
        pytest.param([], id="no_sessions"),
        pytest.param([SESSION_ID, "4109-8765-4321"], id="multiple_sessions"),
    ],
)
def test_server_depmgr_keepalive(
    server_depmgr: ServerDepManager,
    monkeypatch: pytest.MonkeyPatch,
    session_ids: list[str],
) -> None:
    # Arrange
    for session_id in session_ids:
        server_depmgr.active_sessions[cast(Suite, FakeSuite())] = (
            session_id,
            {"dev1"},
        )

    sent_sessions = []

    def fake_send_keepalive_request(session_id):
        sent_sessions.append(session_id)
        return True

    monkeypatch.setattr(
        server_depmgr, "_send_keepalive_request", fake_send_keepalive_request
    )

    # Act
    server_depmgr.keepalive()

    # Assert
    assert sorted(sent_sessions) == sorted(session_ids)


# Tests for get_dep_manager()
@pytest.mark.parametrize(
    ("server_url", "expected_type"),
    [
        pytest.param(URL, ServerDepManager, id="with_server"),
        pytest.param(None, LocalDepManager, id="without_server"),
    ],
)
def test_get_dep_manager(
    stage: Stage, server_url: str | None, expected_type: type
) -> None:
    # Act
    settings = cast(Settings, SimpleNamespace(server_url=server_url))
    depmgr = get_dep_manager(stage, settings)

    # Assert
    assert type(depmgr) is expected_type
    assert getattr(depmgr, "server_url", None) == server_url
