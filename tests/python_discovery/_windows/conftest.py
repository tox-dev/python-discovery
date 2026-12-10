from __future__ import annotations

import importlib
import runpy
import sys
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import ModuleType, TracebackType
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_mock import MockerFixture
    from typing_extensions import Self

    from python_discovery import PyInfoCache, PythonInfo


@pytest.fixture
def _mock_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":  # pragma: win32 cover
        winreg = importlib.import_module("winreg")
    else:  # pragma: win32 no cover
        winreg = _create_winreg_mock()
    monkeypatch.setitem(sys.modules, "winreg", winreg)

    values = runpy.run_path(str(Path(__file__).parent / "winreg_mock_values.py"), init_globals={"winreg": winreg})
    enum_collect: dict[int, list[str | OSError]] = values["_ENUM_COLLECT"]
    value_collect: dict[int, dict[str | None, tuple[str | int, int] | OSError]] = values["_VALUE_COLLECT"]
    key_open: dict[int, dict[str, int | OSError]] = values["_KEY_OPEN"]
    hive_open: dict[tuple[int, str, int, int], int | OSError] = values["_HIVE_OPEN"]

    def _enum_key(key: _Key, at: int) -> str:
        result = enum_collect[key.value][at]
        if isinstance(result, OSError):
            raise result
        return result

    @contextmanager
    def _open_key_ex(key: _Key | int, sub_key: str, reserved: int = 0, access: int = 0) -> Generator[_Key]:
        result = key_open[key.value][sub_key] if isinstance(key, _Key) else hive_open[key, sub_key, reserved, access]
        if isinstance(result, OSError):
            raise result
        yield _Key(result)

    def _query_value_ex(key: _Key, value_name: str | None) -> tuple[str | int, int]:
        result = value_collect[key.value][value_name]
        if isinstance(result, OSError):
            raise result
        return result

    monkeypatch.setattr(winreg, "EnumKey", _enum_key)
    monkeypatch.setattr(winreg, "QueryValueEx", _query_value_ex)
    monkeypatch.setattr(winreg, "OpenKeyEx", _open_key_ex)
    real_exists = Path.exists

    def _mock_exists(path: Path) -> bool:
        raw = str(path)
        return ("\\" in raw or raw.startswith(("C:", "Z:"))) or real_exists(path)

    monkeypatch.setattr(Path, "exists", _mock_exists)


# _pep514 binds winreg at import, so every test must patch the same fake module.
@cache
def _create_winreg_mock() -> ModuleType:  # pragma: win32 no cover
    winreg = ModuleType("winreg")
    winreg.HKEY_CURRENT_USER = 0x80000001  # ty: ignore[unresolved-attribute] Windows-only
    winreg.HKEY_LOCAL_MACHINE = 0x80000002  # ty: ignore[unresolved-attribute] Windows-only
    winreg.KEY_READ = 0x20019  # ty: ignore[unresolved-attribute] Windows-only
    winreg.KEY_WOW64_64KEY = 0x0100  # ty: ignore[unresolved-attribute] Windows-only
    winreg.KEY_WOW64_32KEY = 0x0200  # ty: ignore[unresolved-attribute] Windows-only
    # the fixture swaps these for registry lookups; the attributes must exist for mocker to patch them
    winreg.EnumKey = None  # ty: ignore[unresolved-attribute] Windows-only
    winreg.QueryValueEx = None  # ty: ignore[unresolved-attribute] Windows-only
    winreg.OpenKeyEx = None  # ty: ignore[unresolved-attribute] Windows-only
    return winreg


class _Key:
    def __init__(self, value: int) -> None:
        self.value = value

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None
    ) -> None:
        return None


@pytest.fixture
def _mock_interpreter_query(mocker: MockerFixture) -> None:
    from python_discovery import PythonInfo

    python_core_path = r"C:\Users\user\AppData\Local\Programs\Python"
    interpreters = {
        r"C:\Users\user\Miniconda3\python.exe": (3, 10, 32, False),
        r"C:\Users\user\Miniconda3-64\python.exe": (3, 10, 64, False),
        rf"{python_core_path}\Python39\python.exe": (3, 9, 64, False),
        rf"{python_core_path}\Python38\python.exe": (3, 8, 64, False),
        rf"{python_core_path}\Python310-32\python.exe": (3, 10, 32, False),
        rf"{python_core_path}\Python312\python.exe": (3, 12, 64, False),
        rf"{python_core_path}\Python313\python3.13t.exe": (3, 13, 64, True),
        r"C:\Python27\python.exe": (2, 7, 64, False),
        r"Z:\CompanyA\Python\3.6\python.exe": (3, 6, 64, False),
    }
    entries: dict[str, PythonInfo | None] = {
        exe: _make_pyinfo(exe, major, minor, arch, threaded)
        for exe, (major, minor, arch, threaded) in interpreters.items()
    }
    entries[r"C:\Python37\python.exe"] = None

    def query(
        exe: str,
        _cache: PyInfoCache | None,
        **_kwargs: str | bool | Mapping[str, str] | None,
    ) -> PythonInfo | None:
        return entries[exe]

    mocker.patch.object(PythonInfo, "_from_exe_with_args", autospec=True, side_effect=query)


def _make_pyinfo(exe: str, major: int, minor: int, arch: int, threaded: bool) -> PythonInfo:
    from python_discovery import PythonInfo
    from python_discovery._py_info import VersionInfo

    info = PythonInfo()
    info.executable = exe
    info.implementation = "CPython"
    info.version_info = VersionInfo(major, minor, 0, "final", 0)
    info.architecture = arch
    info.free_threaded = threaded
    return info
