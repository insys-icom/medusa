import pytest

from types import SimpleNamespace
from medusa.depmgr import LocalDepManager, ServerDepManager


# Mocks
@pytest.fixture
def stage():
    return SimpleNamespace(
        deps_static_cnt = {"dev1": 1, "dev2": 1},
        deps_dynamic_cnt = {}
    )

@pytest.fixture
def suite():
    return SimpleNamespace(
        full_name = "suite",
        deps_static = {"dev1"},
        deps_dynamic = {},
        deps = {"dev1"},
    )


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

def test_local_depmgr_try_lock_dynamic_failed(stage, suite, monkeypatch) -> None:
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
    [
        {"unknown"},
        {"dev1"}
    ],
)
def test_local_depmgr_free_invalid_devices(stage, suite, devices) -> None:
    # Arrange
    depmgr = LocalDepManager(stage)

    if devices == {"dev1"}:
        depmgr.in_use.add("dev2")

    # Act / Assert
    with pytest.raises(AssertionError):
        depmgr.free(suite, devices)


# Tests for ServerDepManager
