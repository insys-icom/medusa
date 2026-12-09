"""CLI module for interacting with the Medusa lock server."""

import time
from datetime import datetime
from typing import Any

import requests

from .utils import LOGGER


def show_status(server_url: str) -> None:
    """Send status-request and print current server status.

    Args:
        server_url: The URL of the server to query.

    Returns:
        None. The function prints the server status to the console.
    """

    try:
        response = requests.get(f"{server_url}/status", timeout=5)
    except requests.RequestException as exc:
        LOGGER.error(f"Status request failed: {exc}")
        return

    if response.status_code != 200:
        LOGGER.error(
            f"Status rejected: {response.status_code} {response.text}"
        )
        return

    try:
        data = response.json()
    except ValueError:
        LOGGER.error("Status request returned invalid JSON.")
        return

    _print_status(data)


def _print_status(data: dict) -> None:
    """Print active sessions and their locked devices.

    Args:
        data: A dictionary containing the server status, including active sessions.

    Returns:
        None. The function creates the status output.
    """

    sessions = data.get("sessions", [])

    if not sessions:
        print("No active locks.")
        return

    print(
        "====================================== ACTIVE LOCKS ======================================="
    )
    print(f"{'SESSION':<38} {'DEVICES':<30} {'SINCE':<10} {'LAST ALIVE'}")
    print("=" * 91)

    for session in sessions:
        session_id = session["session_id"]
        since = _format_datetime(session["since"])
        last_alive = _format_datetime(session["last_alive"])
        devices = session["devices"]

        for index, device in enumerate(devices):
            if index == 0:
                print(
                    f"{session_id:<38} {device:<30} {since:<10} {last_alive}"
                )
            else:
                print(f"{'':<38} {device:<30} {'':<10} {'':<10}")

        print("-" * 91)


def _format_datetime(value: str) -> str:
    """Format an ISO-8601 datetime as local time.

    Args:
        value: The ISO-8601 datetime string to format.

    Returns:
        The formatted local time as a string in HH:MM:SS format.
    """
    return datetime.fromisoformat(value).astimezone().strftime("%H:%M:%S")


def lock_dependencies(dependencies: list[str], server_url: str) -> None:
    """Lock the specified dependencies and maintain the session alive until interrupted.

    Args:
        dependencies: A list of dependencies to lock.
        server_url:   The URL of the lock server.

    Returns:
        None. The function maintains the lock session until interrupted.
    """

    static_deps, dynamic_deps = _parse_dependencies(dependencies)
    session_id = _send_lock(static_deps, dynamic_deps, server_url)

    if not session_id:
        return

    print(f"Session ID: {session_id}")

    try:
        _keepalive(session_id, server_url)
    except KeyboardInterrupt:
        LOGGER.info("Lock session interrupted.")

        if free(session_id, server_url):
            LOGGER.info(f"Session '{session_id}' released.")
        else:
            LOGGER.warning(
                f"Could not release session '{session_id}'. The server will reclaim it after timeout."
            )


def _parse_dependencies(
    dependencies: list[str],
) -> tuple[list[str], dict[str, list[str]]]:
    """Parse dependency-arguments into static & dynamic dependencies.

    Args:
        dependencies: A list of dependency arguments to parse. Static dependencies
                      are plain strings, while dynamic dependencies are prefixed with "dynamic:".

    Returns:
        A tuple containing a list of static dependencies and
        a dictionary of dynamic dependencies.
    """

    static_deps = []
    dynamic_deps = {}

    for dep in dependencies:
        if dep.startswith("dynamic:"):
            dynamic = dep[len("dynamic:") :]
            name, values = dynamic.split("=", 1)
            dynamic_deps[name] = values.split(",")
        else:
            static_deps.append(dep)

    return static_deps, dynamic_deps


def _send_lock(
    static_deps: list[str], dynamic_deps: dict[str, list[str]], server_url: str
) -> str | None:
    """Send lock-request to server.

    Args:
        static_deps:  A list of static dependencies to lock.
        dynamic_deps: A dictionary of dynamic dependencies to lock.
        server_url:   The URL of the lock server.

    Returns:
        The session ID as a string if the lock request is successful.
        None if the request fails or the server does not provide a session ID.
    """

    payload: dict[str, Any] = {
        "deps_static": static_deps,
        "deps_dynamic": {
            name: sorted(options) for name, options in dynamic_deps.items()
        },
    }

    try:
        response = requests.post(f"{server_url}/lock", json=payload, timeout=5)
    except requests.RequestException as exc:
        LOGGER.error(f"Failed to contact lock server: {exc}")
        return None

    if response.status_code != 200:
        LOGGER.error(
            f"Lock request failed: {response.status_code} {response.text}"
        )
        return None

    data = response.json()
    session_id = data.get("session_id")
    devices_locked = data.get("devices", [])
    dynamic_locked = data.get("deps_assigned", [])

    if not isinstance(session_id, str) or not session_id:
        LOGGER.error(
            "Lock request failed: Server did not return a session ID."
        )
        return None

    print("Locked dependencies:")
    print(f"- devices: {devices_locked}")
    print(f"- dynamic: {dynamic_locked}")

    return session_id


def _keepalive(session_id: str, server_url: str) -> None:
    """Keep the session alive on the server by sending a keepalive-request every 10 seconds.

    Args:
        session_id: The ID of the session to keep alive.
        server_url: The URL of the lock server.

    Returns:
        None when the session is no longer active or a request fails.
    """

    payload = {"session_id": session_id}

    while True:
        time.sleep(10)

        try:
            response = requests.post(
                f"{server_url}/alive",
                json=payload,
                timeout=5,
            )
        except requests.RequestException as exc:
            LOGGER.error(f"Keepalive failed: {exc}")
            return

        if response.status_code == 404:
            LOGGER.warning(
                f"Session {session_id} no longer exists on the server."
            )
            return

        if response.status_code != 200:
            LOGGER.error(
                f"Keepalive rejected: {response.status_code} {response.text}"
            )
            return


def free(session_id: str, server_url: str) -> bool:
    """Free the devices of a session by sending a release request to the server.

    Args:
        session_id: The ID of the session to free.
        server_url: The URL of the lock server.

    Returns:
        True if the session was successfully released,
        False otherwise.
    """

    payload = {"session_id": session_id}

    try:
        response = requests.post(f"{server_url}/free", json=payload, timeout=5)
    except requests.RequestException as exc:
        LOGGER.error(f"Failed to contact server: {exc}")
        return False

    if response.status_code != 200:
        LOGGER.error(
            f"Free request failed: {response.status_code} {response.text}"
        )
        return False

    result = response.json()
    LOGGER.info(f"Freed dependencies: {result.get('devices', [])}")
    return True
