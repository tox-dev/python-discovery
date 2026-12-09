from __future__ import annotations

import sys
from threading import Event, Thread
from typing import TYPE_CHECKING

import pytest

if sys.platform == "win32":  # pragma: win32 cover
    from ctypes import WinDLL, set_last_error, wintypes

    from python_discovery._windows import stop_query_reader

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_mock import MockerFixture


@pytest.mark.skipif(sys.platform == "win32", reason="Windows provides native cancellation")
@pytest.mark.usefixtures("_mock_registry")
def test_cancel_io_imports_without_windows_api() -> None:  # pragma: win32 no cover
    from python_discovery._windows import _cancel_io

    assert not hasattr(_cancel_io, "WinDLL")


@pytest.fixture
def waiting_reader() -> Iterator[tuple[Thread, Event]]:  # pragma: win32 cover
    release = Event()
    reader = Thread(target=release.wait, daemon=True)
    reader.start()
    try:
        yield reader, release
    finally:
        release.set()
        reader.join()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows synchronous I/O")
def test_stop_query_reader_times_out_without_io(
    waiting_reader: tuple[Thread, Event],
) -> None:  # pragma: win32 cover
    reader, _ = waiting_reader

    with pytest.raises(TimeoutError, match="query output reader did not stop"):
        stop_query_reader(reader)

    assert reader.is_alive()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows synchronous I/O")
@pytest.mark.parametrize(
    "operation",
    [
        pytest.param("OpenThread", id="open"),
        pytest.param("CancelSynchronousIo", id="cancel"),
        pytest.param("CloseHandle", id="close"),
    ],
)
def test_stop_query_reader_reports_win32_error(  # pragma: win32 cover
    mocker: MockerFixture, waiting_reader: tuple[Thread, Event], operation: str
) -> None:
    kernel = WinDLL("kernel32", use_last_error=True)
    mocker.patch("python_discovery._windows._cancel_io.WinDLL", return_value=kernel, autospec=True)

    def fail(*args: int) -> int:
        if operation == "CloseHandle":
            close(*args)
        set_last_error(5)
        return 0

    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    mocker.patch.object(kernel, operation, side_effect=fail, autospec=True)
    reader, _ = waiting_reader

    with pytest.raises(PermissionError) as raised:
        stop_query_reader(reader)

    assert raised.value.winerror == 5


@pytest.mark.skipif(sys.platform != "win32", reason="Windows synchronous I/O")
def test_stop_query_reader_tolerates_reader_exit_during_open(  # pragma: win32 cover
    mocker: MockerFixture, waiting_reader: tuple[Thread, Event]
) -> None:
    reader, release = waiting_reader

    def exit_during_open(*_args: int) -> int:
        release.set()
        reader.join()
        set_last_error(87)
        return 0

    kernel = WinDLL("kernel32", use_last_error=True)
    mocker.patch("python_discovery._windows._cancel_io.WinDLL", return_value=kernel, autospec=True)
    mocker.patch.object(kernel, "OpenThread", side_effect=exit_during_open, autospec=True)

    stop_query_reader(reader)

    assert not reader.is_alive()
