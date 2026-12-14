"""Server module for managing device lock sessions."""

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from aiohttp import web

from .dependency_resolver import resolve_dynamic_dependencies
from .utils import LOGGER


@dataclass(eq=False)
class Session:
    """Represents a lock session for a set of devices.

    Attributes:
        uuid:       The unique identifier for the session.
        devices:    The set of locked devices.
        since:      The timestamp when the session was created.
        last_alive: The timestamp of the last keepalive.
    """

    uuid: str
    devices: set[str] = field(default_factory=set)
    since: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_alive: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def _create_session(cls, devices: set[str]) -> "Session":
        """Create a new session.

        Args:
            devices: The set of devices to lock in the session.

        Returns:
            A new Session instance locking the specified devices.
        """

        now = datetime.now(UTC)

        return cls(
            uuid=str(uuid.uuid4()),
            devices=set(devices),
            since=now,
            last_alive=now,
        )


class DepLockManager:
    """Manages lock sessions and device locks on the server.

    Attributes:
        server_mutex: An asyncio lock to protect concurrent access to session and lock state.
        sessions:     A dictionary mapping session IDs to active Session instances.
        active_locks: A dictionary mapping device IDs to their owning session IDs.
    """

    def __init__(self) -> None:
        """Initialize a dependency lock manager instance."""

        self.server_mutex = asyncio.Lock()
        self.sessions: dict[str, Session] = {}
        self.active_locks: dict[str, str] = {}

    def _get_expired_sessions(self, timeout_seconds: int) -> list[Session]:
        """Get sessions whose keepalive timeout has expired.

        Args:
            timeout_seconds: The keepalive timeout in seconds.

        Returns:
            A list of expired Session instances.
        """

        current_time = datetime.now(UTC)

        return [
            session
            for session in self.sessions.values()
            if current_time - session.last_alive
            > timedelta(seconds=timeout_seconds)
        ]

    def _reclaim_session(self, session: Session) -> None:
        """Release all devices of an expired session.

        Args:
            session: The session to be reclaimed.
        """

        released_devices = sorted(session.devices)

        for device in session.devices:
            self.active_locks.pop(device, None)

        LOGGER.debug(
            f"Released locks: {released_devices}. (Session: {session.uuid})"
        )

    def _check_and_reclaim_expired_locks(self, timeout_seconds=30):
        """Cleanup expired sessions and their locks.

        Args:
            timeout_seconds: The keepalive timeout in seconds.
        """

        expired_sessions = self._get_expired_sessions(timeout_seconds)

        for session in expired_sessions:
            self._reclaim_session(session)

    def _release_devices(
        self, session: Session, devices: set[str]
    ) -> list[str]:
        """Release selected devices from a session and the active locks.

        Args:
            session: The session from which devices will be released.
            devices: The set of devices to release.

        Returns:
            A sorted list of released devices.
        """

        released_devices = sorted(devices)

        for device in devices:
            session.devices.remove(device)
            self.active_locks.pop(device, None)

        return released_devices

    def _release_session(
        self,
        session_id: str,
        devices: set[str] | None = None,
    ) -> dict:
        """Find a session and release all or selected devices.

        Args:
            session_id: The ID of the session to release devices from.
            devices:    The set of devices to release, or None to release all.

        Returns:
            A dictionary with the status and details of the release operation.
        """

        # 1. Find session
        session = self.sessions.get(session_id)

        if session is None:
            return {
                "status": "error",
                "message": "Unknown session.",
            }

        # 2. Determine which devices should be released
        devices_to_release = (
            set(session.devices) if devices is None else devices
        )

        # 3. Ensure all requested devices belong to this session
        if not devices_to_release.issubset(session.devices):
            return {
                "status": "rejected",
                "message": "One or more devices do not belong to this session.",
            }

        # 4. Release devices
        released_devices = self._release_devices(session, devices_to_release)

        # Full release if no specific devices were provided
        close_session = devices is None

        if close_session:
            del self.sessions[session_id]

        LOGGER.info(
            f"Released devices {released_devices}. (Session: {session_id})"
        )

        return {
            "status": "closed" if close_session else "freed",
            "session_id": session_id,
            "devices": released_devices,
        }

    def _resolve_and_assign_dependencies(
        self,
        session_id: str | None,
        static_deps: set[str],
        dynamic_raw: dict[str, set[str]],
    ) -> dict:
        """Resolve dependencies and create a session if all devices are available.

        Args:
            session_id:  The ID of the session, or None to create a new session.
            static_deps: The set of static dependencies to acquire.
            dynamic_raw: A dictionary mapping dynamic dependency names to sets of
                         available devices.

        Returns:
            A dictionary with the status and details of the dependency resolution
            and session creation.
        """

        LOGGER.debug(
            f"Lock request received: session={session_id}, static={sorted(static_deps)}, dynamic={dynamic_raw}"
        )
        session = None

        # 1. Find existing session, if a UUID was provided
        if session_id is not None:
            session = self.sessions.get(session_id)

            if session is None:
                LOGGER.warning(f"Unknown session: {session_id}")
                return {"status": "error", "message": "Unknown session."}

        # 2. Determine devices already held by this session
        own_deps = session.devices if session else set()

        # 3. Determine devices held by other sessions
        busy_deps = set(self.active_locks) - own_deps

        # 4. Check if requested static dependencies are available
        busy_static = static_deps & busy_deps

        if busy_static:
            LOGGER.debug(
                f"Static dependencies are busy: {sorted(busy_static)}"
            )
            return {
                "status": "unavailable",
                "message": f"Static dependencies are busy: {sorted(busy_static)}",
            }

        # 5. Remove busy devices and static dependencies from options
        available_options = {
            name: options - busy_deps - static_deps
            for name, options in dynamic_raw.items()
        }

        # 6. Resolve dynamic dependencies
        assigned_dynamic = resolve_dynamic_dependencies(available_options)

        if assigned_dynamic is None:
            LOGGER.debug(
                "No distinct set of devices satisfies all dynamic dependencies."
            )
            return {
                "status": "unavailable",
                "message": "No distinct set of devices satisfies all dynamic dependencies.",
            }

        # 7. Combine static and assigned dynamic dependencies
        requested_deps = static_deps | set(assigned_dynamic.values())

        # 8. Determine which devices are actually new
        new_deps = requested_deps - own_deps

        # 9. Create a new session if no UUID was provided
        if session is None:
            session = Session._create_session(new_deps)
            self.sessions[session.uuid] = session
        else:
            # Extend existing session
            session.devices.update(new_deps)

        # 10. Register newly acquired devices
        for device in new_deps:
            self.active_locks[device] = session.uuid

        return {
            "status": "locked",
            "session": session,
            "assigned_dynamic": assigned_dynamic,
            "concrete_deps": session.devices.copy(),
        }


class LockServer:
    """Lock server that manages dependency locks and sessions.

    Attributes:
        pool: The dependency lock manager instance.
        host: The host address the lock server is bound to.
        port: The port number the lock server is bound to.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 8081):
        """Initialize the lock server with the specified host and port and prepare the dependency lock manager.

        Args:
            host: The host address to bind the lock server to.
            port: The port number to bind the lock server to.
        """

        self.pool = DepLockManager()
        self.host = host
        self.port = port

    def run(self):
        """Create and configure the web application and run the lock server.

        Returns:
            The result of running the web application.
        """

        app = web.Application()

        app.add_routes(
            [
                web.get("/status", self._handle_status),
                web.post("/lock", self._handle_lock),
                web.post("/free", self._handle_free),
                web.post("/alive", self._handle_alive),
            ]
        )

        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)

        # For the host :: we want to listen on IPv6 AND IPv4 but aiohttp
        # disables listening on IPv4 for this address. To work around this, we
        # use a socket and bind it manually, then pass it to aiohttp.
        if self.host == "::":
            import socket

            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            sock.bind((self.host, self.port))
            return web.run_app(app, sock=sock)
        else:
            return web.run_app(app, host=self.host, port=self.port)

    async def _handle_lock(self, request):
        """Function for locking dependencies according to "all or nothing"-principle.

        Args:
            request: The incoming web request containing lock information.

        Returns:
            A web response indicating the result of the lock attempt.
        """

        # 1. Payload parsing & validation
        parsed = await self._parse_lock_request(request)

        if isinstance(parsed, web.Response):
            return parsed

        session_id, static_raw, dynamic_raw = parsed

        # 2. Prepare dependencies
        prepared = self._prepare_lock_dependencies(static_raw, dynamic_raw)

        if isinstance(prepared, web.Response):
            return prepared

        static_deps, dynamic_options = prepared

        async with self.pool.server_mutex:
            # 3. Preventive Cleanup: Prevents orphaned locks from blocking the system
            self.pool._check_and_reclaim_expired_locks()

            # 4. Check availability & assign dependencies
            lock_data = self.pool._resolve_and_assign_dependencies(
                session_id,
                static_deps,
                dynamic_options,
            )

        # 5. Unavailable: Return immediately without acquiring any locks
        if lock_data["status"] == "unavailable":
            LOGGER.debug(
                "Some Dependencies from lock-request are unavailable."
            )
            return web.json_response(lock_data, status=409)

        if lock_data["status"] == "error":
            LOGGER.warning(
                "Error occurred while resolving and assigning dependencies."
            )
            return web.json_response(lock_data, status=404)

        # 6. Lock successfully acquired
        session = lock_data["session"]
        assigned_dynamic = lock_data["assigned_dynamic"]

        LOGGER.info(
            f"Lock granted for {sorted(session.devices)}. (Session: {session.uuid})"
        )

        # 7. Return lock confirmation
        return web.json_response(
            {
                "status": "locked",
                "session_id": session.uuid,
                "devices": sorted(session.devices),
                "deps_assigned": assigned_dynamic,
            }
        )

    async def _handle_alive(self, request):
        """Update the last_alive timestamp of an existing session.

        Args:
            request: The incoming web request containing the session ID.

        Returns:
            A web response indicating the result of the alive update.
        """

        # 1. Payload parsing & validation
        session_id = await self._parse_alive_request(request)

        if isinstance(session_id, web.Response):
            return session_id

        async with self.pool.server_mutex:
            # 2. Preventive Cleanup: Prevents orphaned locks from blocking the system
            self.pool._check_and_reclaim_expired_locks()

            # 3. Retrieve the session from the pool
            session = self.pool.sessions.get(session_id)

            if session is None:
                LOGGER.warning(f"Unknown session: {session_id}")
                return web.json_response(
                    {
                        "status": "error",
                        "message": "Unknown session",
                    },
                    status=404,
                )

            # 4. Update the last_alive timestamp of the session
            session.last_alive = datetime.now(UTC)
            last_alive = session.last_alive

        # 5. Format the last_alive timestamp for logging
        readable_time = self._format_datetime(last_alive)

        LOGGER.debug(
            f"Updated last_alive to {readable_time}. (Session: {session_id})"
        )

        # 6. Return the alive confirmation
        return web.json_response(
            {
                "status": "alive",
                "session_id": session_id,
            }
        )

    async def _handle_free(self, request):
        """Release all or selected devices belonging to a session.

        Args:
            request: The incoming web request containing the session ID
                     and devices to release.

        Returns:
            A web response indicating the result of the release attempt.
        """

        # 1. Payload parsing & validation
        parsed = await self._parse_free_request(request)

        if isinstance(parsed, web.Response):
            return parsed

        session_id, devices = parsed

        # 2. Clean up expired sessions and release requested devices
        async with self.pool.server_mutex:
            self.pool._check_and_reclaim_expired_locks()
            result = self.pool._release_session(session_id, devices)

        if result["status"] == "error":
            LOGGER.warning(
                f"Failed to release session '{session_id}': {result.get('message', '')}"
            )
            return web.json_response(result, status=404)

        if result["status"] == "rejected":
            LOGGER.warning(
                f"Release request rejected for session '{session_id}': {result.get('message', '')}"
            )
            return web.json_response(result, status=409)

        return web.json_response(result, status=200)

    async def _handle_status(self, request):
        """Shows all active sessions and their locked devices.

        Args:
            request: The incoming web request for the status dashboard.

        Returns:
            A web response containing the list of active sessions and their locked devices.
        """

        LOGGER.debug("Global status dashboard request received.")

        async with self.pool.server_mutex:
            self.pool._check_and_reclaim_expired_locks()

            sessions = [
                {
                    "session_id": session.uuid,
                    "devices": sorted(session.devices),
                    "since": self._format_datetime(session.since),
                    "last_alive": self._format_datetime(session.last_alive),
                }
                for session in self.pool.sessions.values()
            ]

        return web.json_response({"sessions": sessions})

    async def _parse_lock_request(self, request_data):
        """Parse and validate a lock request containing static and dynamic dependencies.

        Args:
            request_data: The incoming web request containing lock information.

        Returns:
            A web response indicating the result of the lock request parsing and validation.
        """

        try:
            body = await request_data.json()
        except Exception as exc:
            LOGGER.warning(f"Failed to parse JSON payload: {exc}")
            return web.json_response(
                {"status": "error", "message": "Malformed JSON payload"},
                status=400,
            )

        if not isinstance(body, dict):
            LOGGER.warning("Invalid request body: not a JSON object")
            return web.json_response(
                {"status": "error", "message": "Invalid request body"},
                status=400,
            )

        session_id = body.get("session_id")
        static_raw = body.get("deps_static", [])
        dynamic_raw = body.get("deps_dynamic", {})

        if session_id is not None and (
            not isinstance(session_id, str) or not session_id
        ):
            LOGGER.warning("Invalid session_id")
            return web.json_response(
                {"status": "error", "message": "Invalid session_id"},
                status=400,
            )

        if not isinstance(static_raw, list) or not isinstance(
            dynamic_raw, dict
        ):
            LOGGER.warning("Missing / invalid request fields")
            return web.json_response(
                {
                    "status": "error",
                    "message": "Missing / invalid request fields",
                },
                status=400,
            )

        if any(
            not isinstance(device, str) or not device for device in static_raw
        ) or any(
            not isinstance(name, str)
            or not name
            or not isinstance(options, list)
            or any(
                not isinstance(device, str) or not device for device in options
            )
            for name, options in dynamic_raw.items()
        ):
            LOGGER.warning("Invalid dependency names or options")
            return web.json_response(
                {
                    "status": "error",
                    "message": "Invalid dependency names or options",
                },
                status=400,
            )

        return session_id, static_raw, dynamic_raw

    def _prepare_lock_dependencies(
        self,
        static_raw: list[str],
        dynamic_raw: dict[str, list[str]],
    ) -> tuple[set[str], dict[str, set[str]]] | web.Response:
        """Prepare and validate static and dynamic dependencies.

        Args:
            static_raw:  A list of static dependencies.
            dynamic_raw: A dictionary mapping dynamic dependency names to their options.

        Returns:
            A tuple containing the set of static dependencies and a dictionary of
            dynamic options, or a web response indicating an error if validation fails.
        """

        static_deps = set(static_raw)

        if len(static_deps) != len(static_raw):
            LOGGER.warning("Duplicate static dependencies")
            return web.json_response(
                {
                    "status": "error",
                    "message": "Duplicate static dependencies",
                },
                status=400,
            )

        dynamic_options = {
            name: set(options) - static_deps
            for name, options in dynamic_raw.items()
        }

        if not static_deps and not dynamic_options:
            LOGGER.warning("No dependencies supplied")
            return web.json_response(
                {"status": "error", "message": "No dependencies supplied"},
                status=400,
            )

        return static_deps, dynamic_options

    async def _parse_alive_request(self, request):
        """Parse and validate a keepalive request.

        Args:
            request: The incoming web request for the keepalive.

        Returns:
            The session_id if valid,
            or a web response indicating an error if validation fails.
        """

        try:
            body = await request.json()
        except Exception as exc:
            LOGGER.warning(f"Failed to parse JSON payload: {exc}")
            return web.json_response(
                {"status": "error", "message": "Malformed JSON payload."},
                status=400,
            )

        if not isinstance(body, dict):
            LOGGER.warning("Invalid request body: not a JSON object")
            return web.json_response(
                {"status": "error", "message": "Invalid request body."},
                status=400,
            )

        session_id = body.get("session_id")

        if not isinstance(session_id, str) or not session_id:
            LOGGER.warning("Missing or invalid session_id")
            return web.json_response(
                {
                    "status": "error",
                    "message": "Missing or invalid session_id.",
                },
                status=400,
            )

        return session_id

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        """Format a datetime in the local timezone.

        Args:
            value: The datetime object to format.

        Returns:
            A string representation of the datetime in the local timezone,
            without microseconds.
        """
        return value.replace(microsecond=0).astimezone().isoformat()

    async def _parse_free_request(self, request):
        """Parse and validate a session_id and optional devices from a free request.

        Args:
            request: The incoming web request for freeing a session.

        Returns:
            A tuple containing the session_id and a set of devices if valid,
            or a web response indicating an error if validation fails.
        """

        try:
            body = await request.json()
        except Exception as exc:
            LOGGER.warning(f"Failed to parse JSON payload: {exc}")
            return web.json_response(
                {"status": "error", "message": "Malformed JSON payload"},
                status=400,
            )

        if not isinstance(body, dict):
            LOGGER.warning("Invalid request body: not a JSON object")
            return web.json_response(
                {"status": "error", "message": "Invalid request body"},
                status=400,
            )

        session_id = body.get("session_id")

        if not isinstance(session_id, str) or not session_id:
            LOGGER.warning("Missing or invalid session_id")
            return web.json_response(
                {
                    "status": "error",
                    "message": "Missing or invalid session_id",
                },
                status=400,
            )

        devices = body.get("devices")

        if devices is not None:
            if not isinstance(devices, list) or not all(
                isinstance(device, str) and device for device in devices
            ):
                LOGGER.warning("Invalid devices")
                return web.json_response(
                    {"status": "error", "message": "Invalid devices"},
                    status=400,
                )

            if len(devices) != len(set(devices)):
                LOGGER.warning("Duplicate devices")
                return web.json_response(
                    {"status": "error", "message": "Duplicate devices"},
                    status=400,
                )

            devices = set(devices)

        return session_id, devices

    async def _cleanup_loop(self):
        """This coroutine runs in a loop, periodically (every 5 seconds)
        checking for expired locks and reclaiming them.
        """

        while True:
            async with self.pool.server_mutex:
                self.pool._check_and_reclaim_expired_locks(timeout_seconds=30)

            await asyncio.sleep(5)

    async def _on_startup(self, app):
        """Create cleanup-task when the application was started.

        Args:
            app: The web application instance.
        """

        app["cleanup_task"] = asyncio.create_task(self._cleanup_loop())

    async def _on_cleanup(self, app):
        """Stop cleanup-task when application ends.

        Args:
            app: The web application instance.
        """

        app["cleanup_task"].cancel()

        try:
            await app["cleanup_task"]
        except asyncio.CancelledError:
            pass


def start_server(host: str = "127.0.0.1", port: str = "8081"):
    """Global entry point: Start the lock server.

    Args:
        host: The host address to bind the server to.
        port: The port number to bind the server to.
    """

    try:
        port_number = int(port)
    except ValueError:
        raise ValueError(f"Invalid port '{port}'. Port must be an integer.")

    if not 1 <= port_number <= 65535:
        raise ValueError(
            f"Invalid port '{port}'. Port must be between 1 and 65535."
        )
    LockServer(host, port_number).run()


from urllib.parse import urlsplit

from .constants import DEFAULT_SERVER_URL


def normalize_server_url(server: str) -> str:
    """Normalize a server address by adding the scheme and default port.

    Args:
        server: The server address to normalize.

    Returns:
        The normalized server URL.
    """

    if "://" not in server:
        server = f"http://{server}"

    parsed = urlsplit(server)

    if parsed.scheme != "http" or not parsed.hostname:
        raise ValueError(f"Invalid server address: {server}")

    if parsed.port is None:
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"

        server = (
            f"{parsed.scheme}://{host}:{DEFAULT_SERVER_URL.rsplit(':', 1)[-1]}"
        )

    return server.rstrip("/")
