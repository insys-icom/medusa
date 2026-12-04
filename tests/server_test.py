import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from aiohttp import web

from medusa.server import (
    DepLockManager,
    LockServer,
    Session,
    normalize_server_url,
    start_server,
)

SESSION_ID = "1234-5678-9014"


# Tests for Session
def test_create_session() -> None:
    # Arrange
    devices = {"dev1", "dev2"}

    # Act
    session = Session._create_session(devices)

    # Assert
    assert UUID(session.uuid)
    assert session.devices == devices
    assert session.since.tzinfo == UTC
    assert session.last_alive == session.since


# Tests for DepLockManager
# Tests for _resolve_and_assign_dependencies()
@pytest.mark.parametrize(
    "static_deps, dynamic_deps",
    [
        pytest.param({"dev1", "dev2"}, {}, id="static_only"),
        pytest.param(set(), {"$DUT": {"dev1", "dev2"}}, id="dynamic_only"),
        pytest.param({"dev1"}, {"$DUT": {"dev2", "dev3"}}, id="mixed"),
        pytest.param(
            {"dev1"}, {"$DUT": {"dev1", "dev2"}}, id="static_excluded"
        ),
    ],
)
def test_lock_dependencies(
    static_deps: set[str],
    dynamic_deps: dict[str, set[str]],
) -> None:
    # Arrange
    manager = DepLockManager()

    # Act
    result = manager._resolve_and_assign_dependencies(
        None,
        static_deps,
        dynamic_deps,
    )

    session = result["session"]
    assigned = result["assigned_dynamic"]

    # Assert
    assert result["status"] == "locked"
    assert set(assigned) == set(dynamic_deps)
    for name, device in assigned.items():
        assert device in dynamic_deps[name] - static_deps
    assert session.devices == static_deps | set(assigned.values())
    assert manager.active_locks == {
        device: session.uuid for device in session.devices
    }


def test_lock_unavailable_dynamic_dependencies() -> None:
    # Arrange
    manager = DepLockManager()

    # Act
    result = manager._resolve_and_assign_dependencies(
        None,
        set(),
        {"$DUT": {"dev1"}, "$HOST": {"dev1"}},
    )

    # Assert
    assert result["status"] == "unavailable"
    assert manager.sessions == {}
    assert manager.active_locks == {}


def test_lock_busy_static_dependencies() -> None:
    # Arrange
    manager = DepLockManager()

    # Act
    first = manager._resolve_and_assign_dependencies(
        None,
        {"dev1"},
        {},
    )
    result = manager._resolve_and_assign_dependencies(
        None,
        {"dev1"},
        {},
    )

    # Assert
    assert result["status"] == "unavailable"
    assert len(manager.sessions) == 1
    assert manager.active_locks == {"dev1": first["session"].uuid}


def test_lock_dynamic_skips_busy_device() -> None:
    # Arrange
    manager = DepLockManager()
    manager._resolve_and_assign_dependencies(None, {"dev1"}, {})

    # Act
    result = manager._resolve_and_assign_dependencies(
        None,
        set(),
        {"$DUT": {"dev1", "dev2"}},
    )

    # Assert
    assert result["status"] == "locked"
    assert result["assigned_dynamic"] == {"$DUT": "dev2"}


def test_extend_session_with_busy_device() -> None:
    manager = DepLockManager()
    own = manager._resolve_and_assign_dependencies(None, {"dev1"}, {})[
        "session"
    ]
    other = manager._resolve_and_assign_dependencies(None, {"dev2"}, {})[
        "session"
    ]

    result = manager._resolve_and_assign_dependencies(own.uuid, {"dev2"}, {})

    assert result["status"] == "unavailable"
    assert own.devices == {"dev1"}
    assert manager.active_locks == {"dev1": own.uuid, "dev2": other.uuid}


@pytest.mark.parametrize(
    ("second_static", "expected_devices"),
    [
        pytest.param({"dev2"}, {"dev1", "dev2"}, id="new_device"),
        pytest.param({"dev1"}, {"dev1"}, id="own_device"),
    ],
)
def test_extend_existing_session(
    second_static: set[str], expected_devices: set[str]
) -> None:
    # Arrange
    manager = DepLockManager()

    first = manager._resolve_and_assign_dependencies(
        None,
        {"dev1"},
        {},
    )
    session = first["session"].uuid

    # Act
    result = manager._resolve_and_assign_dependencies(
        session,
        second_static,
        {},
    )

    # Assert
    assert result["status"] == "locked"
    assert result["session"].devices == expected_devices
    assert len(manager.sessions) == 1
    assert manager.active_locks == {d: session for d in expected_devices}


def test_lock_unknown_session() -> None:
    # Arrange
    manager = DepLockManager()

    # Act
    result = manager._resolve_and_assign_dependencies(
        "unknown",
        {"dev1"},
        {},
    )

    # Assert
    assert result["status"] == "error"
    assert result["message"] == "Unknown session."
    assert manager.sessions == {}
    assert manager.active_locks == {}


# Tests for _release_session()
def test_release_selected_devices() -> None:
    # Arrange
    manager = DepLockManager()

    locked = manager._resolve_and_assign_dependencies(
        None,
        {"dev1", "dev2"},
        {},
    )
    session = locked["session"]
    session_id = session.uuid

    # Act
    result = manager._release_session(session_id, {"dev1"})

    # Assert
    assert result == {
        "status": "freed",
        "session_id": session_id,
        "devices": ["dev1"],
    }
    assert manager.sessions[session_id].devices == {"dev2"}
    assert manager.active_locks == {"dev2": session_id}


def test_release_session() -> None:
    # Arrange
    manager = DepLockManager()

    locked = manager._resolve_and_assign_dependencies(
        None,
        {"dev1", "dev2"},
        {},
    )
    session = locked["session"]
    session_id = session.uuid

    # Act
    result = manager._release_session(session_id)

    # Assert
    assert result == {
        "status": "closed",
        "session_id": session_id,
        "devices": ["dev1", "dev2"],
    }
    assert manager.sessions == {}
    assert manager.active_locks == {}


def test_release_unknown_session() -> None:
    # Arrange
    manager = DepLockManager()

    # Act
    result = manager._release_session("unknown")

    # Assert
    assert result == {
        "status": "error",
        "message": "Unknown session.",
    }


def test_release_device_not_owned_by_session() -> None:
    # Arrange
    manager = DepLockManager()

    locked = manager._resolve_and_assign_dependencies(
        None,
        {"dev1"},
        {},
    )
    session = locked["session"]
    session_id = session.uuid

    # Act
    result = manager._release_session(session_id, {"dev2"})

    # Assert
    assert result == {
        "status": "rejected",
        "message": "One or more devices do not belong to this session.",
    }
    assert manager.sessions[session_id].devices == {"dev1"}
    assert manager.active_locks == {"dev1": session_id}


# Test for _get_expired_sessions()
def test_get_expired_sessions() -> None:
    # Arrange
    manager = DepLockManager()

    expired = Session._create_session({"dev1"})
    expired.last_alive = datetime.now(UTC) - timedelta(seconds=60)
    active = Session._create_session({"dev2"})

    manager.sessions[expired.uuid] = expired
    manager.sessions[active.uuid] = active

    # Act
    result = manager._get_expired_sessions(timeout_seconds=30)

    # Assert
    assert result == [expired]


# Test for _reclaim_session()
def test_reclaim_session() -> None:
    # Arrange
    manager = DepLockManager()

    session = Session._create_session({"dev1", "dev2"})
    manager.sessions[session.uuid] = session
    manager.active_locks = {"dev1": session.uuid, "dev2": session.uuid}

    # Act
    manager._reclaim_session(session)

    # Assert
    assert session.uuid in manager.sessions
    assert session.devices == {"dev1", "dev2"}
    assert manager.active_locks == {}


# Tests for LockServer
class FakeRequest:
    def __init__(self, data=None, error=None) -> None:
        self.data = data
        self.error = error

    async def json(self):
        if self.error:
            raise self.error
        return self.data


# Tests for _parse_lock_request()
@pytest.mark.parametrize(
    "data",
    [
        {},
        {"deps_static": ["dev1"]},
        {"deps_dynamic": {"$DUT": ["dev2", "dev3"]}},
        {
            "session_id": "1234-5678-9014",
            "deps_static": ["dev1"],
            "deps_dynamic": {"$DUT": ["dev2", "dev3"]},
        },
    ],
)
def test_parse_lock_request_valid(data: dict) -> None:
    # Arrange
    server = LockServer()

    # Act
    result = asyncio.run(server._parse_lock_request(FakeRequest(data=data)))

    # Assert
    assert result == (
        data.get("session_id"),
        data.get("deps_static", []),
        data.get("deps_dynamic", {}),
    )


@pytest.mark.parametrize(
    "data, expected_message",
    [
        (None, "Invalid request body"),
        ([], "Invalid request body"),
        ({"session_id": ""}, "Invalid session_id"),
        ({"session_id": 123}, "Invalid session_id"),
        ({"deps_static": "dev1"}, "Missing / invalid request fields"),
        ({"deps_dynamic": []}, "Missing / invalid request fields"),
        ({"deps_static": [1]}, "Invalid dependency names or options"),
        ({"deps_static": [""]}, "Invalid dependency names or options"),
        (
            {"deps_dynamic": {"": ["dev1"]}},
            "Invalid dependency names or options",
        ),
        (
            {"deps_dynamic": {"$DUT": "dev1"}},
            "Invalid dependency names or options",
        ),
        (
            {"deps_dynamic": {"$DUT": [1]}},
            "Invalid dependency names or options",
        ),
        (
            {"deps_dynamic": {"$DUT": [""]}},
            "Invalid dependency names or options",
        ),
    ],
)
def test_parse_lock_request_invalid(
    data: dict | None, expected_message: str
) -> None:
    # Arrange
    server = LockServer()

    # Act
    result = asyncio.run(server._parse_lock_request(FakeRequest(data=data)))

    # Assert
    assert isinstance(result, web.Response)
    assert result.status == 400
    assert result.text is not None
    assert expected_message in result.text


@pytest.mark.parametrize(
    "parser",
    ["_parse_lock_request", "_parse_alive_request", "_parse_free_request"],
)
@pytest.mark.parametrize(
    ("request_", "message"),
    [
        pytest.param(
            FakeRequest(error=ValueError("bad")),
            "Malformed JSON payload",
            id="malformed_json",
        ),
        pytest.param(
            FakeRequest(data=[]), "Invalid request body", id="not_a_dict"
        ),
    ],
)
def test_parse_request_invalid_body(
    parser: str, request_: FakeRequest, message: str
) -> None:
    # Act
    result = asyncio.run(getattr(LockServer(), parser)(request_))

    # Assert
    assert result.status == 400
    assert result.text is not None
    assert message in result.text


# Tests for _prepare_lock_dependencies()
def test_prepare_lock_dependencies() -> None:
    # Arrange
    server = LockServer()

    # Act
    result = server._prepare_lock_dependencies(
        ["dev1", "dev2"],
        {"$DUT": ["dev2", "dev3"], "$PORT": ["dev4", "dev5"]},
    )

    # Assert
    assert result == (
        {"dev1", "dev2"},
        {
            "$DUT": {"dev3"},
            "$PORT": {"dev4", "dev5"},
        },
    )


@pytest.mark.parametrize(
    ("static", "dynamic", "message"),
    [
        pytest.param(
            ["dev1", "dev1"],
            {},
            "Duplicate static dependencies",
            id="duplicate_static",
        ),
        pytest.param([], {}, "No dependencies supplied", id="empty"),
    ],
)
def test_prepare_lock_dependencies_invalid(
    static: list[str], dynamic: dict[str, list[str]], message: str
) -> None:
    # Arrange
    server = LockServer()

    # Act
    result = server._prepare_lock_dependencies(static, dynamic)

    # Assert
    assert isinstance(result, web.Response)
    assert result.status == 400
    assert result.text is not None
    assert message in result.text


# Tests for _parse_alive_request()
def test_parse_alive_request_valid() -> None:
    # Arrange
    server = LockServer()
    request = FakeRequest({"session_id": "1234-5678-9014"})

    # Act
    result = asyncio.run(server._parse_alive_request(request))

    # Assert
    assert result == "1234-5678-9014"


@pytest.mark.parametrize(
    ("data", "expected_message"),
    [
        pytest.param({}, "Missing or invalid session_id", id="missing"),
        pytest.param(
            {"session_id": ""}, "Missing or invalid session_id", id="empty"
        ),
        pytest.param(
            {"session_id": None}, "Missing or invalid session_id", id="none"
        ),
        pytest.param(
            {"session_id": 1234},
            "Missing or invalid session_id",
            id="not_a_string",
        ),
    ],
)
def test_parse_alive_request_invalid_session_id(
    data: dict, expected_message: str
) -> None:
    # Arrange
    server = LockServer()
    request = FakeRequest(data)

    # Act
    result = asyncio.run(server._parse_alive_request(request))

    # Assert
    assert isinstance(result, web.Response)
    assert result.status == 400
    assert result.text is not None
    assert expected_message in result.text


# Tests for _parse_free_request()
@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(
            {"session_id": SESSION_ID},
            (SESSION_ID, None),
            id="without_devices",
        ),
        pytest.param(
            {"session_id": SESSION_ID, "devices": ["dev1", "dev2"]},
            (SESSION_ID, {"dev1", "dev2"}),
            id="with_devices",
        ),
    ],
)
def test_parse_free_request_valid(
    data: dict, expected: tuple[str, set[str] | None]
) -> None:
    result = asyncio.run(LockServer()._parse_free_request(FakeRequest(data)))
    assert result == expected


@pytest.mark.parametrize(
    ("data", "expected_message"),
    [
        pytest.param({}, "Missing or invalid session_id"),
        pytest.param({"session_id": ""}, "Missing or invalid session_id"),
        pytest.param({"session_id": 1234}, "Missing or invalid session_id"),
        pytest.param(
            {"session_id": "1234", "devices": "dev1"}, "Invalid devices"
        ),
        pytest.param(
            {"session_id": "1234", "devices": ["dev1", ""]}, "Invalid devices"
        ),
        pytest.param(
            {"session_id": "1234", "devices": ["dev1", 123]}, "Invalid devices"
        ),
        pytest.param(
            {"session_id": "1234", "devices": ["dev1", "dev1"]},
            "Duplicate devices",
        ),
    ],
)
def test_parse_free_request_invalid(data: dict, expected_message: str) -> None:
    # Arrange
    server = LockServer()
    request = FakeRequest(data)

    # Act
    result = asyncio.run(server._parse_free_request(request))

    # Assert
    assert isinstance(result, web.Response)
    assert result.status == 400
    assert result.text is not None
    assert expected_message in result.text


# Tests for handler functions with unknown session
@pytest.mark.parametrize(
    ("handler", "payload"),
    [
        pytest.param(
            "_handle_lock",
            {"session_id": "unknown", "deps_static": ["dev1"]},
            id="lock",
        ),
        pytest.param("_handle_alive", {"session_id": "unknown"}, id="alive"),
        pytest.param("_handle_free", {"session_id": "unknown"}, id="free"),
    ],
)
def test_handler_unknown_session(handler: str, payload: dict) -> None:
    # Arrange
    server = LockServer()
    request = FakeRequest(payload)

    # Act
    response = asyncio.run(getattr(server, handler)(request))

    # Assert
    assert response.status == 404
    assert '"status": "error"' in response.text


# Tests for _handle_lock()
def test_handle_lock_success() -> None:
    # Arrange
    server = LockServer()
    request = FakeRequest({"deps_static": ["dev1"], "deps_dynamic": {}})

    # Act
    response = asyncio.run(server._handle_lock(request))

    # Assert
    assert response.status == 200
    assert '"status": "locked"' in response.text
    assert '"dev1"' in response.text


def test_handle_lock_unavailable() -> None:
    # Arrange
    server = LockServer()

    server.pool._resolve_and_assign_dependencies(
        None,
        {"dev1"},
        {},
    )

    request = FakeRequest({"deps_static": ["dev1"], "deps_dynamic": {}})

    # Act
    response = asyncio.run(server._handle_lock(request))

    # Assert
    assert response.status == 409
    assert '"status": "unavailable"' in response.text


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"deps_dynamic": {"$DUT": []}}, id="empty_options"),
        pytest.param(
            {"deps_static": ["dev1"], "deps_dynamic": {"$DUT": ["dev1"]}},
            id="options_only_static",
        ),
    ],
)
def test_handle_lock_unresolvable_dynamic(payload: dict) -> None:
    # Act
    response = asyncio.run(LockServer()._handle_lock(FakeRequest(payload)))

    # Assert
    assert response.status == 409
    assert '"status": "unavailable"' in response.text


def test_handle_lock_extends_session() -> None:
    # Arrange
    server = LockServer()
    session = server.pool._resolve_and_assign_dependencies(None, {"dev1"}, {})[
        "session"
    ]
    request = FakeRequest(
        {"session_id": session.uuid, "deps_static": ["dev2"]}
    )

    # Act
    response = asyncio.run(server._handle_lock(request))

    # Assert
    assert response.status == 200
    assert f'"session_id": "{session.uuid}"' in response.text
    assert '"devices": ["dev1", "dev2"]' in response.text


# Tests for _handle_alive()
def test_handle_alive_success() -> None:
    # Arrange
    server = LockServer()
    lock_data = server.pool._resolve_and_assign_dependencies(
        None,
        {"dev1"},
        {},
    )
    session = lock_data["session"]
    previous_last_alive = session.last_alive

    request = FakeRequest({"session_id": session.uuid})

    # Act
    response = asyncio.run(server._handle_alive(request))

    # Assert
    assert response.status == 200
    assert '"status": "alive"' in response.text
    assert session.last_alive > previous_last_alive


# Tests for _handle_free()
@pytest.mark.parametrize(
    ("extra", "status_code", "status"),
    [
        pytest.param({}, 200, "closed", id="all"),
        pytest.param({"devices": ["dev1"]}, 200, "freed", id="partial"),
        pytest.param({"devices": ["dev3"]}, 409, "rejected", id="not_owned"),
    ],
)
def test_handle_free(extra: dict, status_code: int, status: str) -> None:
    # Arrange
    server = LockServer()
    session = server.pool._resolve_and_assign_dependencies(
        None, {"dev1", "dev2"}, {}
    )["session"]
    request = FakeRequest({"session_id": session.uuid, **extra})

    # Act
    response = asyncio.run(server._handle_free(request))

    # Assert
    assert response.status == status_code
    assert f'"status": "{status}"' in response.text


# Tests for _handle_status()
def test_handle_status_empty() -> None:
    # Arrange
    server = LockServer()

    # Act
    response = asyncio.run(server._handle_status(None))

    # Assert
    assert response.status == 200
    assert response.text == '{"sessions": []}'


def test_handle_status_active_session() -> None:
    # Arrange
    server = LockServer()
    lock_data = server.pool._resolve_and_assign_dependencies(
        None,
        {"dev1", "dev2"},
        {},
    )
    session = lock_data["session"]

    # Act
    response = asyncio.run(server._handle_status(None))

    # Assert
    assert response.status == 200
    assert session.uuid in response.text
    assert '"devices": ["dev1", "dev2"]' in response.text
    assert server._format_datetime(session.since) in response.text
    assert server._format_datetime(session.last_alive) in response.text


# Tests for server startup and cleanup
def test_server_startup_and_cleanup() -> None:
    # Arrange
    server = LockServer()
    app: dict[str, asyncio.Task] = {}

    async def run_lifecycle() -> None:
        # Act: Startup
        await server._on_startup(app)

        task = app["cleanup_task"]

        # Assert: Cleanup-Task wurde erstellt
        assert isinstance(task, asyncio.Task)

        # Act: Cleanup
        await server._on_cleanup(app)

        # Assert: Task wurde beendet
        assert task.cancelled()

    asyncio.run(run_lifecycle())


# Tests for start_server()
@pytest.mark.parametrize("port", ["1", "8082", "65535"])
def test_start_server(monkeypatch: pytest.MonkeyPatch, port: str) -> None:
    # Arrange
    captured = {}

    def fake_run(self) -> None:
        captured["host"] = self.host
        captured["port"] = self.port

    monkeypatch.setattr(LockServer, "run", fake_run)

    # Act
    start_server("0.0.0.0", port)

    # Assert
    assert captured == {
        "host": "0.0.0.0",
        "port": int(port),
    }


@pytest.mark.parametrize("port", ["abc", "0", "65536"])
def test_start_server_invalid_port(port: str) -> None:
    with pytest.raises(ValueError):
        start_server(port=port)


# Tests for normalize_server_url()
@pytest.mark.parametrize(
    "server, expected",
    [
        pytest.param("localhost", "http://localhost:8081"),
        pytest.param("127.0.0.1", "http://127.0.0.1:8081"),
        pytest.param("localhost:8082", "http://localhost:8082"),
        pytest.param("http://localhost:8082", "http://localhost:8082"),
        pytest.param("http://localhost:8081/", "http://localhost:8081"),
        pytest.param("[::1]", "http://[::1]:8081"),
        pytest.param("[::1]:8082", "http://[::1]:8082"),
    ],
)
def test_normalize_server_url(server: str, expected: str) -> None:
    # Act
    server_url = normalize_server_url(server)

    # Assert
    assert server_url == expected


@pytest.mark.parametrize("server", ["", "http://", "https://localhost:8081"])
def test_normalize_server_url_invalid(server: str) -> None:
    with pytest.raises(ValueError):
        normalize_server_url(server)
