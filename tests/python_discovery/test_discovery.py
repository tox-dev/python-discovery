from __future__ import annotations

import contextlib
import logging
import os
import platform
import shutil
import stat
import sys
import threading
from copy import deepcopy
from pathlib import Path
from subprocess import check_call, check_output
from typing import TYPE_CHECKING, Final, Protocol
from uuid import uuid4

import pytest

from python_discovery import DiskCache, PythonInfo, PythonSpec, SimpleSpecifierSet, get_interpreter, iter_interpreters
from python_discovery._discovery import (
    IS_WIN,
    LazyPathDump,
    _active_versions,
    _read_python_version_file,
    _resolve_shim,
    _versions_in_file,
    get_paths,
    path_exe_finder,
    propose_interpreters,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from pytest_mock import MockerFixture

_EXE_SUFFIX: Final[str] = ".exe" if IS_WIN else ""
_SCRIPTS_DIR: Final[str] = "Scripts" if IS_WIN else "bin"
_PYTHON_NAME: Final[str] = "python.exe" if IS_WIN else "python"
_PYTHON27_NAME: Final[str] = "python2.7.exe" if IS_WIN else "python2.7"
_VENV_PYTHON: Final[str] = "Scripts/python.exe" if IS_WIN else "bin/python"
_UV_DATA_DIR: Final[str] = "AppData/Roaming/uv/data" if IS_WIN else ".local/share/uv"


@pytest.mark.graalpy
@pytest.mark.skipif(not Path(sys.executable).is_symlink() and not Path(sys.executable).is_file(), reason="no symlink")
@pytest.mark.parametrize("case", ["mixed", "lower", "upper"])
@pytest.mark.parametrize("specificity", ["more", "less", "none"])
def test_discovery_via_path(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    specificity: str,
    *,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    session_cache: DiskCache,
) -> None:
    caplog.set_level(logging.DEBUG)
    current = PythonInfo.current_system(session_cache)
    name = {"mixed": "somethingVeryCryptic", "lower": "somethingverycryptic", "upper": "SOMETHINGVERYCRYPTIC"}[case]
    threaded = "t" * current.free_threaded
    minor_version = ".".join(str(i) for i in current.version_info[0:2])
    full_version = ".".join(str(i) for i in current.version_info[0:3])
    core_ver, exe_ver = {
        "more": (current.version_info.major, minor_version + threaded),
        "less": (full_version, current.version_info.major),
        "none": (full_version, ""),
    }[specificity]
    core = f"{name}{core_ver}{threaded}" * (specificity != "none")
    exe_name = f"{name}{exe_ver}{_EXE_SUFFIX}"
    target = tmp_path / current.install_path("scripts")
    target.mkdir(parents=True)
    _link_current_interpreter(target / exe_name)
    monkeypatch.setenv("PATH", os.pathsep.join([str(target), *os.environ.get("PATH", "").split(os.pathsep)]))
    interpreter = get_interpreter(core, [])

    assert interpreter is not None


def _link_current_interpreter(link: Path) -> None:
    link.symlink_to(sys.executable)
    if IS_WIN:  # pragma: win32 cover
        pyvenv_cfg = Path(sys.executable).parents[1] / "pyvenv.cfg"
        with contextlib.suppress(FileNotFoundError):
            (link.parent / pyvenv_cfg.name).write_bytes(pyvenv_cfg.read_bytes())


def test_discovery_via_path_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    interpreter = get_interpreter(uuid4().hex, [])
    assert interpreter is None


def test_unknown_implementation_rejects_python_on_path(tmp_path: Path, session_cache: DiskCache) -> None:
    env = {"PATH": str(Path(sys.executable).parent), "UV_PYTHON_INSTALL_DIR": str(tmp_path / "missing")}

    assert get_interpreter("missing", [], cache=session_cache, env=env) is None
    assert list(iter_interpreters("missing", cache=session_cache, env=env)) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink names")
def test_discovery_via_path_literal_symlink(tmp_path: Path) -> None:  # pragma: posix cover
    link = tmp_path / "python_custom"
    link.symlink_to(sys.executable)

    interpreter = get_interpreter("python_custom", [], env={"PATH": str(tmp_path)})

    assert interpreter is not None
    assert interpreter.executable == str(link)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows executable alias")
def test_discovery_via_windows_path_literal_symlink(tmp_path: Path) -> None:  # pragma: win32 cover
    link = tmp_path / "python_custom.exe"
    link.symlink_to(Path(sys.base_prefix) / "python.exe")

    # CPython 3.9 and 3.10 look for the standard library beside the symlink.
    env = {
        "PATH": f"{tmp_path};{sys.base_prefix}",
        "PYTHONHOME": sys.base_prefix,
        "SYSTEMROOT": os.environ["SYSTEMROOT"],
    }
    interpreter = get_interpreter("python_custom", [], env=env)

    assert interpreter is not None
    assert interpreter.executable == str(link)


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="requires CPython")
@pytest.mark.parametrize("name", [pytest.param("pypy", id="pypy"), pytest.param("Python", id="mixed-case-python")])
def test_pypy_spec_rejects_cpython_alias(name: str, tmp_path: Path, session_cache: DiskCache) -> None:
    threaded = "t" * PythonInfo.current_system(session_cache).free_threaded
    version = f"{sys.version_info.major}.{sys.version_info.minor}{threaded}"
    _link_current_interpreter(tmp_path / f"{name}{version}{_EXE_SUFFIX}")
    env = {"PATH": str(tmp_path), "UV_PYTHON_INSTALL_DIR": str(tmp_path / "missing")}

    selected = get_interpreter(f"pypy{version}", [], cache=session_cache, env=env)
    assert selected is None or selected.implementation == "PyPy"
    assert all(
        info.implementation == "PyPy" for info in iter_interpreters(f"pypy{version}", cache=session_cache, env=env)
    )


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="requires CPython")
def test_generic_python_spec_accepts_mixed_case_alias(session_cache: DiskCache) -> None:
    threaded = "t" * PythonInfo.current_system(session_cache).free_threaded
    version = f"{sys.version_info.major}.{sys.version_info.minor}{threaded}"
    selected = get_interpreter(f"Python{version}", [], cache=session_cache)

    assert selected is not None
    assert selected.implementation == "CPython"


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="requires CPython")
def test_mixed_case_generic_spec_finds_lowercase_executable(tmp_path: Path, session_cache: DiskCache) -> None:
    threaded = "t" * PythonInfo.current_system(session_cache).free_threaded
    version = f"{sys.version_info.major}.{sys.version_info.minor}{threaded}"
    exe = tmp_path / f"python{version}{_EXE_SUFFIX}"
    exe.touch()
    spec = PythonSpec.from_string_spec(f"Py{version}")

    assert list(path_exe_finder(spec)(tmp_path)) == [(exe, True)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script")
@pytest.mark.parametrize(
    "output",
    [
        pytest.param("{}", id="empty-object"),
        pytest.param(
            '{"version_info": {"major": 3, "minor": 11, "micro": 0, "releaselevel": "final", "serial": 0}}',
            id="version-only",
        ),
        pytest.param("[]", id="array"),
    ],
)
def test_discovery_skips_candidate_with_wrong_shape_json(tmp_path: Path, output: str) -> None:  # pragma: posix cover
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    name = "python_custom"
    fake = first / name
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\n", encoding="utf-8")
    fake.chmod(0o755)
    real = second / name
    real.symlink_to(sys.executable)

    interpreter = get_interpreter(
        name,
        cache=DiskCache(tmp_path / "cache"),
        env={"PATH": os.pathsep.join([str(first), str(second)]), "HOME": "/nonexistent"},
    )

    assert interpreter is not None
    assert interpreter.executable == str(real)


def test_discovery_via_path_in_nonbrowseable_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_perm = tmp_path / "bad_perm"
    bad_perm.mkdir(mode=0o000)
    monkeypatch.setenv("PATH", str(bad_perm))
    interpreter = get_interpreter(uuid4().hex, [])
    assert interpreter is None
    monkeypatch.setenv("PATH", str(bad_perm / "bin"))
    interpreter = get_interpreter(uuid4().hex, [])
    assert interpreter is None


def test_relative_path(session_cache: DiskCache, monkeypatch: pytest.MonkeyPatch) -> None:
    sys_executable = Path(PythonInfo.current_system(session_cache).system_executable)
    cwd = sys_executable.parents[1]
    monkeypatch.chdir(str(cwd))
    result = get_interpreter(str(sys_executable.relative_to(cwd)), [], session_cache)
    assert result is not None


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("3.14.0rc1", id="prerelease"),
        pytest.param("python3.13-arm64-64", id="swapped-platform"),
        pytest.param("python_d", id="executable-name"),
    ],
)
def test_bare_name_spec_does_not_probe_cwd(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    (tmp_path / name).touch(mode=0o755)
    monkeypatch.chdir(tmp_path)
    from_exe = mocker.patch("python_discovery._discovery.PythonInfo.from_exe", return_value=None, autospec=True)

    assert get_interpreter(name, [], env={"PATH": "", "UV_PYTHON_INSTALL_DIR": str(tmp_path / "uv")}) is None
    from_exe.assert_not_called()


@pytest.mark.parametrize(
    "sep",
    [
        pytest.param("/", id="slash"),
        pytest.param("\\", id="backslash", marks=pytest.mark.skipif(not IS_WIN, reason="Windows separator")),
    ],
)
def test_relative_path_with_parent_reference(
    session_cache: DiskCache, monkeypatch: pytest.MonkeyPatch, sep: str
) -> None:
    sys_executable = Path(PythonInfo.current_system(session_cache).system_executable)
    monkeypatch.chdir(str(sys_executable.parent))
    result = get_interpreter(sep.join((os.pardir, sys_executable.parent.name, sys_executable.name)), [], session_cache)
    assert result is not None
    assert os.pardir not in Path(result.executable).parts
    assert Path(result.executable).samefile(sys_executable)


@pytest.mark.parametrize(
    ("planted", "expected"),
    [
        pytest.param([], set(), id="missing"),
        pytest.param([Path("repo", "venv", _VENV_PYTHON)], {Path("repo", "venv", _VENV_PYTHON)}, id="present"),
    ],
)
def test_relative_path_searches_only_working_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    planted: list[Path],
    expected: set[Path],
) -> None:
    for relative in (
        *planted,
        Path("tools", "venv", _VENV_PYTHON),
        Path("tools", _SCRIPTS_DIR, _PYTHON_NAME),
        Path("uv", "some-py-impl", _SCRIPTS_DIR, _PYTHON_NAME),
    ):
        (exe := tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        exe.touch(mode=0o755)
    (tmp_path / "repo" / "package").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "repo" / "package")
    from_exe = mocker.patch("python_discovery._discovery.PythonInfo.from_exe", return_value=None, autospec=True)
    env = {"PATH": str(tmp_path / "tools" / _SCRIPTS_DIR), "UV_PYTHON_INSTALL_DIR": str(tmp_path / "uv")}
    spec = str(Path(os.pardir, "venv", _VENV_PYTHON))

    assert (get_interpreter(spec, [], env=env), list(iter_interpreters(spec, [], env=env))) == (None, [])
    assert {Path(call.args[0]).relative_to(tmp_path) for call in from_exe.call_args_list} == expected


def test_discovery_fallback_fail(session_cache: DiskCache, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = get_interpreter(["magic-one", "magic-two"], cache=session_cache)
    assert result is None
    assert "accepted" not in caplog.text


@pytest.mark.parametrize("missing", ["magic-one", "python."])
def test_discovery_fallback_ok(missing: str, session_cache: DiskCache, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result = get_interpreter([missing, sys.executable], cache=session_cache)
    assert result is not None, caplog.text
    assert result.executable == sys.executable, caplog.text
    assert "accepted" in caplog.text


def test_discovery_invalid_specifier_raises(session_cache: DiskCache) -> None:
    with pytest.raises(ValueError, match=r"^invalid version specifier '>=3\.12 <4'$"):
        get_interpreter([">=3.12 <4", sys.executable], cache=session_cache)


@pytest.mark.parametrize(
    "wrap",
    [pytest.param(list, id="list"), pytest.param(iter, id="iterator")],
)
def test_discovery_fallback_reuses_preferred_paths(
    tmp_path: Path, session_cache: DiskCache, mocker: MockerFixture, *, wrap: Callable[[list[str]], Iterable[str]]
) -> None:
    executable = tmp_path / "preferred" / _VENV_PYTHON
    executable.parent.mkdir(parents=True)
    executable.touch()
    preferred_info = deepcopy(PythonInfo.current_system(session_cache))
    preferred_info.executable = str(executable)
    mocker.patch.object(PythonInfo, "from_exe", return_value=preferred_info, autospec=True)
    paths = [str(executable)]
    result = get_interpreter(
        ["missing-interpreter", ">=3"],
        try_first_with=wrap(paths),
        cache=session_cache,
        env={**os.environ, "PATH": str(tmp_path), "UV_PYTHON_INSTALL_DIR": str(tmp_path / "missing")},
        predicate=lambda info: Path(info.executable) == executable,
    )
    assert result is not None
    assert Path(result.executable) == executable


def test_discovery_stops_reading_preferred_paths_after_match(session_cache: DiskCache) -> None:
    preferred_paths = iter([sys.executable, "unneeded"])
    result = get_interpreter(">=3", try_first_with=preferred_paths, cache=session_cache)
    assert result is not None
    assert next(preferred_paths) == "unneeded"


@pytest.fixture
def mock_find_interpreter(mocker: MockerFixture) -> None:
    mocker.patch(
        "python_discovery._discovery._find_interpreter",
        lambda key, *_args, **_kwargs: getattr(mocker.sentinel, key),
    )


@pytest.mark.usefixtures("mock_find_interpreter")
def test_returns_first_python_specified(mocker: MockerFixture) -> None:
    result = get_interpreter(["python_from_cli"])
    assert result == mocker.sentinel.python_from_cli


def test_discovery_absolute_path_with_try_first(
    tmp_path: Path,
    session_cache: DiskCache,
) -> None:
    good_env = tmp_path / "good"
    bad_env = tmp_path / "bad"

    check_call([sys.executable, "-m", "venv", str(good_env)])
    check_call([sys.executable, "-m", "venv", str(bad_env)])

    scripts_dir = _SCRIPTS_DIR
    exe_name = _PYTHON_NAME
    good_exe = good_env / scripts_dir / exe_name
    bad_exe = bad_env / scripts_dir / exe_name

    interpreter = get_interpreter(
        str(good_exe),
        try_first_with=[str(bad_exe)],
        cache=session_cache,
    )

    assert interpreter is not None
    assert Path(interpreter.executable) == good_exe


@pytest.mark.parametrize(
    "hint",
    [
        pytest.param("sibling", id="sibling-venv"),
        pytest.param("base", id="base-interpreter"),
        pytest.param("case", id="other-case", marks=pytest.mark.skipif(not IS_WIN, reason="case-insensitive paths")),
    ],
)
def test_discovery_relative_path_with_try_first(
    tmp_path: Path, session_cache: DiskCache, monkeypatch: pytest.MonkeyPatch, hint: str
) -> None:
    for name in ("good", "bad"):
        check_call([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / name)])
    monkeypatch.chdir(tmp_path)
    spec = str(Path("good", _SCRIPTS_DIR, _PYTHON_NAME))
    good_exe = tmp_path / spec
    first = {
        "sibling": tmp_path / "bad" / _VENV_PYTHON,
        "base": PythonInfo.current_system(session_cache).system_executable,
        "case": str(good_exe).upper(),
    }[hint]
    env = {**os.environ, "PATH": "", "UV_PYTHON_INSTALL_DIR": str(tmp_path / "missing")}

    found = get_interpreter(spec, try_first_with=[str(first)], cache=session_cache, env=env)
    listed = iter_interpreters(spec, try_first_with=[str(first)], cache=session_cache, env=env)

    assert found is not None
    assert (Path(found.executable), [Path(info.executable) for info in listed]) == (good_exe, [good_exe])


def test_discovery_venvs_on_one_base_keep_their_executable(tmp_path: Path, session_cache: DiskCache) -> None:
    scripts_dir = _SCRIPTS_DIR
    exe_name = _PYTHON_NAME
    exes = [tmp_path / name / scripts_dir / exe_name for name in ("a", "b")]
    for exe in exes:
        check_call([sys.executable, "-m", "venv", "--without-pip", str(exe.parents[1])])

    found = [get_interpreter(str(exe), cache=session_cache) for exe in exes]

    assert [Path(info.executable) for info in found if info is not None] == exes


def test_discovery_try_first_with_keeps_venv(tmp_path: Path, session_cache: DiskCache) -> None:
    venv = tmp_path / "preferred"
    check_call([sys.executable, "-m", "venv", "--without-pip", str(venv)])
    exe = venv / _VENV_PYTHON

    info = get_interpreter(
        ">=3",
        try_first_with=[str(exe)],
        cache=session_cache,
        env={**os.environ, "PATH": "", "UV_PYTHON_INSTALL_DIR": str(tmp_path / "missing")},
    )

    assert info is not None
    assert (
        info.executable,
        check_output([info.executable, "-c", "import sys; print(sys.prefix)"], text=True).strip(),
    ) == (str(exe), str(venv))


def test_discovery_try_first_with_skips_broken_symlink(tmp_path: Path, session_cache: DiskCache) -> None:
    broken = tmp_path / "missing-python"
    broken.symlink_to(tmp_path / "missing")

    info = get_interpreter(
        ">=3",
        try_first_with=[str(broken)],
        cache=session_cache,
        env={**os.environ, "PATH": "", "UV_PYTHON_INSTALL_DIR": str(tmp_path / "missing")},
    )

    assert info is not None
    assert info.executable == PythonInfo.current_system(session_cache).executable


def test_discovery_via_path_with_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a_file = tmp_path / "a_file"
    a_file.touch()
    monkeypatch.setenv("PATH", str(a_file))
    interpreter = get_interpreter(uuid4().hex, [])
    assert interpreter is None


def test_get_paths_no_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PATH", raising=False)
    assert all(path.is_absolute() for path in get_paths({}))


def test_get_paths_reads_only_first_directory_entry(tmp_path: Path, mocker: MockerFixture) -> None:
    (tmp_path / "first").touch()
    (tmp_path / "second").touch()
    with os.scandir(tmp_path) as entries:
        scan = mocker.patch("python_discovery._discovery.os.scandir", autospec=True)
        scan.return_value.__enter__.return_value = entries

        paths = get_paths({"PATH": str(tmp_path)})
        assert next(paths) == tmp_path
        scan.return_value.__exit__.assert_called_once_with(None, None, None)
        assert len(list(entries)) == 1


@pytest.mark.parametrize("relative", [".", "bin", "~/.local/bin"])
def test_get_paths_skips_relative_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str) -> None:
    monkeypatch.chdir(tmp_path)
    relative_dir = tmp_path / relative
    relative_dir.mkdir(parents=True, exist_ok=True)
    (relative_dir / "python3").touch()
    absolute_dir = tmp_path / "absolute"
    absolute_dir.mkdir()
    (absolute_dir / "python3").touch()

    assert list(get_paths({"PATH": f"{relative}{os.pathsep}{absolute_dir}"})) == [absolute_dir]


def test_get_paths_skips_relative_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "python3").touch()
    absolute_dir = tmp_path / "absolute"
    absolute_dir.mkdir()
    (absolute_dir / "python3").touch()

    monkeypatch.delattr(os, "confstr", raising=False)
    mocker.patch("python_discovery._discovery.os.defpath", f".{os.pathsep}{absolute_dir}")
    assert list(get_paths({})) == [absolute_dir]


@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        pytest.param("{first}{sep}", ["first"], id="trailing"),
        pytest.param("{sep}{first}", ["first"], id="leading"),
        pytest.param("{first}{sep}{sep}{second}", ["first", "second"], id="doubled"),
    ],
)
def test_get_paths_skips_empty_entries(tmp_path: Path, raw_path: str, expected: list[str]) -> None:
    # An empty PATH entry means "current directory" - it must never be searched for interpreters.
    dirs = {}
    for name in ("first", "second"):
        dirs[name] = tmp_path / name
        dirs[name].mkdir()
        (dirs[name] / "dummy").touch()

    paths = list(get_paths({"PATH": raw_path.format(first=dirs["first"], second=dirs["second"], sep=os.pathsep)}))

    assert paths == [dirs[name] for name in expected]


def test_get_paths_empty_entry_does_not_yield_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Reproduces the exploit: an empty PATH entry used to resolve to the caller's CWD.
    (tmp_path / "python3.11").touch(mode=0o755)
    monkeypatch.chdir(tmp_path)

    paths = list(get_paths({"PATH": f"{os.pathsep}"}))

    assert not any(path.resolve() == tmp_path.resolve() for path in paths)


def test_lazy_path_dump_debug(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    executable = f"tool{_EXE_SUFFIX}"
    (tmp_path / executable).touch(mode=0o700)
    (tmp_path / "data").touch(mode=0o600)
    get_interpreter("missing", [], env={"PATH": str(tmp_path), "_VIRTUALENV_DEBUG": "1"})
    assert f"discover PATH[0]={tmp_path} with => {executable}" in caplog.messages


@pytest.mark.parametrize(
    ("pathext", "expected"),
    [
        pytest.param(".exe;.bat", " with => tool.exe", id="lowercase"),
        pytest.param(".EXE;", " with => tool.exe", id="trailing-semicolon"),
        pytest.param("", " with =>", id="empty"),
    ],
)
def test_lazy_path_dump_windows_pathext(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pathext: str,
    expected: str,
) -> None:
    monkeypatch.setattr("python_discovery._discovery.IS_WIN", True)
    (tmp_path / "tool.exe").touch()
    (tmp_path / "data.txt").touch()
    output = repr(LazyPathDump(0, tmp_path, {"_VIRTUALENV_DEBUG": "1", "PATHEXT": pathext}))
    assert output == f"discover PATH[0]={tmp_path}{expected}"


def test_discovery_via_version_specifier(session_cache: DiskCache) -> None:
    current = PythonInfo.current_system(session_cache)
    major, minor = current.version_info.major, current.version_info.minor

    spec = f">={major}.{minor}"
    interpreter = get_interpreter(spec, [], session_cache)
    assert interpreter is not None
    assert interpreter.version_info.major == major
    assert interpreter.version_info.minor >= minor

    spec = f">={major}.{minor},<{major}.{minor + 10}"
    interpreter = get_interpreter(spec, [], session_cache)
    assert interpreter is not None
    assert interpreter.version_info.major == major
    assert minor <= interpreter.version_info.minor < minor + 10


@pytest.mark.skipif(platform.python_implementation() != "CPython", reason="the spec asserts a CPython host")
def test_discovery_via_cpython_specifier(session_cache: DiskCache) -> None:
    current = PythonInfo.current_system(session_cache)

    interpreter = get_interpreter(
        f"cpython>={current.version_info.major}.{current.version_info.minor}", [], session_cache
    )
    assert interpreter is not None
    assert interpreter.implementation == "CPython"


_POSIX_PERMISSIONS: Final[pytest.MarkDecorator] = pytest.mark.skipif(
    IS_WIN or os.geteuid() == 0, reason="POSIX file permissions, which root bypasses"
)


@pytest.mark.parametrize(
    ("env_var", "versions_path"),
    [
        pytest.param("PYENV_ROOT", ("versions",), id="pyenv"),
        pytest.param("MISE_DATA_DIR", ("installs", "python"), id="mise"),
        pytest.param("ASDF_DATA_DIR", ("installs", "python"), id="asdf"),
    ],
)
def test_shim_resolved_to_real_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    versions_path: tuple[str, ...],
    mocker: MockerFixture,
) -> None:
    root = _create_version_manager(tmp_path, env_var)
    real_binary = _create_versioned_binary(root, versions_path, "2.7.18", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv(env_var, str(root))
    monkeypatch.setenv("PYENV_VERSION", "2.7.18")
    for name in {"MISE_DATA_DIR", "ASDF_DATA_DIR", "PYENV_ROOT"} - {env_var}:
        monkeypatch.delenv(name, raising=False)

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(real_binary)


def _create_version_manager(tmp_path: Path, env_var: str) -> Path:
    root = tmp_path / env_var.lower()
    root.mkdir()
    (root / "shims").mkdir()
    return root


def _create_versioned_binary(root: Path, versions_path: tuple[str, ...], version: str, exe_name: str) -> Path:
    bin_dir = root.joinpath(*versions_path, version, "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / f"{exe_name}{_EXE_SUFFIX}"
    exe.touch()
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe


def test_shim_not_resolved_without_version_manager_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    shims_dir = tmp_path / "shims"
    shims_dir.mkdir()
    shim = shims_dir / _PYTHON27_NAME
    shim.touch(mode=0o755)

    monkeypatch.setenv("PATH", str(shims_dir))
    monkeypatch.delenv("PYENV_ROOT", raising=False)
    monkeypatch.delenv("MISE_DATA_DIR", raising=False)
    monkeypatch.delenv("ASDF_DATA_DIR", raising=False)

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(shim)


def test_shim_falls_through_when_binary_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    shim = root / "shims" / _PYTHON27_NAME
    shim.touch(mode=0o755)

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.setenv("PYENV_VERSION", "2.7.18")

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(shim)


def test_shim_uses_python_version_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    real_binary = _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)
    (tmp_path / ".python-version").write_text(encoding="utf-8", data="2.7.18\n")

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    monkeypatch.chdir(tmp_path)

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(real_binary)


@pytest.mark.parametrize(
    ("version", "target"),
    [
        pytest.param("{outside}", "outside", id="absolute"),
        pytest.param("../../outside", "outside", id="traversal"),
        pytest.param("..", "root", id="parent"),
        pytest.param(".", "versions", id="current"),
        pytest.param("2.7.18/subdir", "nested", id="nested"),
    ],
)
def test_shim_skips_path_like_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    target: str,
    mocker: MockerFixture,
) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    real_binary = _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    outside = tmp_path / "outside"
    attack_root = {
        "outside": outside,
        "root": root,
        "versions": root / "versions",
        "nested": root / "versions" / "2.7.18" / "subdir",
    }[target]
    _create_versioned_binary(attack_root, (), "", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)
    (tmp_path / ".python-version").write_text(f"{version.format(outside=outside)}\n2.7.18\n", encoding="utf-8")

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    monkeypatch.chdir(tmp_path)

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(real_binary)


def test_shim_skips_empty_environment_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    real_binary = _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    _create_versioned_binary(root / "versions", (), "", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.setenv("PYENV_VERSION", ":2.7.18")

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(real_binary)


@pytest.mark.parametrize(
    ("length", "version"),
    [pytest.param(4096, "2.7.18", id="at-limit"), pytest.param(4097, "2.7.15", id="over-limit")],
)
def test_shim_oversized_python_version_file_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pyenv_probed: Callable[[], tuple[str, ...]],
    length: int,
    version: str,
) -> None:
    root = Path(os.environ["PYENV_ROOT"])
    _create_versioned_binary(root, ("versions",), "2.7.15", "python2.7")
    (root / "version").write_text("2.7.15\n", encoding="utf-8")
    (tmp_path / ".python-version").write_text(f"2.7.18\n#{'x' * (length - 8)}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert pyenv_probed() == ("versions", version)


def test_shim_python_version_file_keeps_unicode_separator_in_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyenv_probed: Callable[[], tuple[str, ...]]
) -> None:
    (tmp_path / ".python-version").write_text("2.7.18\u2028ignored\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert pyenv_probed() == ("shims", _PYTHON27_NAME)


def test_shim_python_version_file_not_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyenv_probed: Callable[[], tuple[str, ...]]
) -> None:
    (tmp_path / ".python-version").write_bytes(b"# pinned by M\xfcller\n2.7.18\n")
    monkeypatch.chdir(tmp_path)

    assert pyenv_probed() == ("versions", "2.7.18")


@_POSIX_PERMISSIONS
def test_shim_unreadable_python_version_file_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyenv_probed: Callable[[], tuple[str, ...]]
) -> None:  # pragma: posix cover
    (tmp_path / ".python-version").write_text("2.7.18\n", encoding="utf-8")
    (unreadable := tmp_path / "child" / ".python-version").parent.mkdir()
    unreadable.write_text("3.12.0\n", encoding="utf-8")
    unreadable.chmod(0)
    monkeypatch.chdir(unreadable.parent)

    assert pyenv_probed() == ("versions", "2.7.18")


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_shim_unnameable_working_directory_reads_pwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    pyenv_probed: Callable[[], tuple[str, ...]],
    error: type[OSError],
) -> None:
    root = Path(os.environ["PYENV_ROOT"])
    _create_versioned_binary(root, ("versions",), "2.7.15", "python2.7")
    (root / "version").write_text("2.7.15\n", encoding="utf-8")
    (tmp_path / ".python-version").write_text("2.7.18\n", encoding="utf-8")
    monkeypatch.setenv("PWD", str(tmp_path / "removed"))
    mocker.patch.object(Path, "cwd", autospec=True, side_effect=error)

    assert pyenv_probed() == ("versions", "2.7.18")


def test_shim_unnameable_working_directory_without_pwd_reads_global_version(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, pyenv_probed: Callable[[], tuple[str, ...]]
) -> None:
    root = Path(os.environ["PYENV_ROOT"])
    _create_versioned_binary(root, ("versions",), "2.7.15", "python2.7")
    (root / "version").write_text("2.7.15\n", encoding="utf-8")
    monkeypatch.delenv("PWD", raising=False)
    mocker.patch.object(Path, "cwd", autospec=True, side_effect=FileNotFoundError)

    assert pyenv_probed() == ("versions", "2.7.15")


@_POSIX_PERMISSIONS
def test_shim_unsearchable_directory_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyenv_probed: Callable[[], tuple[str, ...]]
) -> None:  # pragma: posix cover
    (tmp_path / ".python-version").write_text("2.7.18\n", encoding="utf-8")
    (work := tmp_path / "locked" / "work").mkdir(parents=True)
    monkeypatch.chdir(work)
    monkeypatch.setenv("PWD", str(work))
    work.parent.chmod(0o600)
    try:
        assert pyenv_probed() == ("versions", "2.7.18")
    finally:
        work.parent.chmod(0o700)


@_POSIX_PERMISSIONS
def test_shim_unsearchable_version_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
    pyenv_probed: Callable[[], tuple[str, ...]],
    make_unsearchable: Callable[[Path], None],
) -> None:  # pragma: posix cover
    monkeypatch.setenv("PYENV_VERSION", "2.7.18")
    make_unsearchable(Path(os.environ["PYENV_ROOT"]) / "versions" / "2.7.18" / "bin")

    assert pyenv_probed() == ("shims", _PYTHON27_NAME)


@pytest.fixture
def make_unsearchable() -> Generator[Callable[[Path], None]]:  # pragma: posix cover
    locked: list[Path] = []

    def _lock(directory: Path) -> None:
        directory.chmod(0o600)
        locked.append(directory)

    yield _lock
    for directory in locked:  # restore access so pytest can remove the temporary directory
        directory.chmod(0o700)


@pytest.fixture
def pyenv_probed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> Callable[[], tuple[str, ...]]:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)
    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", return_value=None, autospec=True)

    def _probed() -> tuple[str, ...]:
        get_interpreter("python2.7", [])
        return Path(from_exe.call_args_list[0].args[0]).relative_to(root).parts[:2]

    return _probed


def test_shim_pyenv_version_env_takes_priority_over_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    env_binary = _create_versioned_binary(root, ("versions",), "2.7.15", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)
    (tmp_path / ".python-version").write_text(encoding="utf-8", data="2.7.18\n")

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.setenv("PYENV_VERSION", "2.7.15")
    monkeypatch.chdir(tmp_path)

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(env_binary)


def test_shim_uses_global_version_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    real_binary = _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)
    (root / "version").write_text(encoding="utf-8", data="2.7.18\n")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    monkeypatch.chdir(workdir)

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(real_binary)


def test_shim_colon_separated_pyenv_version_picks_first_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    root = _create_version_manager(tmp_path, "PYENV_ROOT")
    _create_versioned_binary(root, ("versions",), "2.7.18", "python2.7")
    second_binary = _create_versioned_binary(root, ("versions",), "2.7.15", "python2.7")
    (root / "shims" / _PYTHON27_NAME).touch(mode=0o755)

    monkeypatch.setenv("PATH", str(root / "shims"))
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.setenv("PYENV_VERSION", "3.9.1:2.7.15")

    mock_from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", autospec=True)
    mock_from_exe.return_value = None
    get_interpreter("python2.7", [])
    assert mock_from_exe.call_args_list[0][0][0] == str(second_binary)


def test_predicate_filters_interpreters(session_cache: DiskCache) -> None:
    result = get_interpreter(sys.executable, [], session_cache, predicate=lambda _: False)
    assert result is None


def test_predicate_accepts_interpreter(session_cache: DiskCache) -> None:
    result = get_interpreter(sys.executable, [], session_cache, predicate=lambda _: True)
    assert result is not None
    assert result.executable == sys.executable


def test_predicate_none_is_noop(session_cache: DiskCache) -> None:
    result = get_interpreter(sys.executable, [], session_cache, predicate=None)
    assert result is not None
    assert result.executable == sys.executable


def test_predicate_with_fallback_specs(session_cache: DiskCache) -> None:
    current = PythonInfo.current_system(session_cache)
    major, minor = current.version_info.major, current.version_info.minor
    proposed: list[str] = []

    def reject_first(info: PythonInfo) -> bool:
        proposed.append(str(info.executable))
        return len(proposed) > 1

    threaded = "t" * current.free_threaded
    result = get_interpreter([f"{major}.{minor}{threaded}", sys.executable], [], session_cache, predicate=reject_first)
    # rejecting the first proposal must not abort discovery; a later proposal (same or fallback spec) is accepted -
    # on hosts where every alias resolves to one interpreter the fallback re-proposes it, so executables may match
    assert result is not None
    assert len(proposed) > 1
    assert str(result.executable) == proposed[-1]


# no interpreter answers to this, so discovery walks every source instead of stopping at the running one
_NO_UV_MATCH: Final[str] = "3.99"


@pytest.fixture
def uv_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # A throwaway home, with every directory variable uv consults pointed into it or unset.
    for var in ("UV_PYTHON_INSTALL_DIR", "XDG_DATA_HOME", "APPDATA"):
        monkeypatch.delenv(var, raising=False)
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.setenv("PATH", "")
    return tmp_path


@pytest.fixture
def uv_plant() -> Callable[[Path], str]:
    # Create a uv install under a store root and return the executable discovery should reach for.
    def _plant(root: Path) -> str:
        (bin_dir := root / "some-py-impl" / "bin").mkdir(parents=True)
        (executable := bin_dir / "python").touch()
        return str(executable)

    return _plant


class UvProbe(Protocol):
    def __call__(self, **kwargs: object) -> list[str]: ...


@pytest.fixture
def uv_probed(mocker: MockerFixture) -> UvProbe:
    # Run a discovery with the interrogation subprocess stubbed out, reporting the executables it reached for.
    from_exe = mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", return_value=None, autospec=True)

    def _probed(**kwargs: object) -> list[str]:
        get_interpreter(_NO_UV_MATCH, [], **kwargs)
        return [call.args[0] for call in from_exe.call_args_list]

    return _probed


@pytest.mark.parametrize("expand_user", [pytest.param(True, id="expands-user"), pytest.param(False, id="absolute")])
def test_discovery_uv_store_install_dir_overrides_the_platform_default(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    expand_user: bool,
) -> None:
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", ("~/store", str(uv_home / "store"))[not expand_user])
    uv_plant(uv_home / ".local" / "share" / "uv" / "python")
    executable = uv_plant(uv_home / "store")

    assert uv_probed() == [executable]


def test_discovery_uv_store_relative_install_dir_returns_absolute_path(
    uv_home: Path, monkeypatch: pytest.MonkeyPatch, uv_plant: Callable[[Path], str], uv_probed: UvProbe
) -> None:
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "store")
    monkeypatch.chdir(uv_home)
    executable = uv_plant(uv_home / "store")

    assert uv_probed() == [executable]


@pytest.mark.parametrize(
    ("platform", "extra_env", "expected"),
    [
        pytest.param("win32", {"APPDATA": "~/roaming"}, ["~/roaming/uv/data", "~/roaming/uv"], id="windows"),
        pytest.param("win32", {}, ["~/AppData/Roaming/uv/data", "~/AppData/Roaming/uv"], id="windows-without-appdata"),
        pytest.param("darwin", {}, ["~/Library/Application Support/uv", "~/.local/share/uv"], id="macos"),
        pytest.param(
            "darwin",
            {"XDG_DATA_HOME": "~/xdg"},
            ["~/Library/Application Support/uv", "~/xdg/uv"],
            id="macos-with-xdg",
        ),
        pytest.param("linux", {}, ["~/.local/share/uv"], id="linux"),
        pytest.param("linux", {"XDG_DATA_HOME": "~/xdg"}, ["~/xdg/uv"], id="linux-with-xdg"),
        pytest.param("linux", {"XDG_DATA_HOME": "relative"}, ["~/.local/share/uv"], id="linux-ignores-relative-xdg"),
    ],
)
@pytest.mark.usefixtures("uv_home")
def test_discovery_uv_store_roots_per_platform(
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    platform: str,
    extra_env: dict[str, str],
    expected: list[str],
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    for name, value in extra_env.items():
        monkeypatch.setenv(name, str(Path(value).expanduser()))
    executables = [uv_plant(Path(state_dir).expanduser() / "python") for state_dir in expected]

    assert uv_probed() == executables


@pytest.mark.parametrize(
    ("appdata", "store"),
    [
        pytest.param("", "uv/data", id="empty"),
        pytest.param("relative", "relative/uv/data", id="relative"),
    ],
)
def test_discovery_uv_store_invalid_appdata_uses_profile_default(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    appdata: str,
    store: str,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", appdata)
    (checkout := uv_home / "checkout").mkdir()
    monkeypatch.chdir(checkout)
    uv_plant(checkout / store / "python")
    profile_executable = uv_plant(uv_home / "AppData" / "Roaming" / "uv" / "data" / "python")

    assert uv_probed() == [profile_executable]


@pytest.mark.parametrize(
    ("platform", "profile_var", "store"),
    [
        pytest.param("win32", "USERPROFILE", "relative/AppData/Roaming/uv/data", id="windows"),
        pytest.param("linux", "HOME", "relative/.local/share/uv", id="linux"),
        pytest.param("darwin", "HOME", "relative/Library/Application Support/uv", id="macos"),
    ],
)
def test_discovery_uv_store_skips_relative_profile(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    platform: str,
    profile_var: str,
    store: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv(profile_var, "relative")
    (checkout := uv_home / "checkout").mkdir()
    monkeypatch.chdir(checkout)
    uv_plant(checkout / store / "python")

    assert uv_probed() == []


def test_discovery_uv_store_windows_ignores_xdg_data_home(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("XDG_DATA_HOME", str(uv_home / "xdg"))
    uv_plant(uv_home / "xdg" / "uv" / "python")
    executable = uv_plant(uv_home / "AppData" / "Roaming" / "uv" / "python")

    assert uv_probed() == [executable]


def test_discovery_uv_store_reads_the_env_argument(
    uv_home: Path, uv_plant: Callable[[Path], str], uv_probed: UvProbe
) -> None:
    executable = uv_plant(uv_home / "store")

    assert uv_probed(env={"PATH": "", "UV_PYTHON_INSTALL_DIR": str(uv_home / "store")}) == [executable]


@pytest.mark.parametrize(
    ("platform", "store"),
    [
        pytest.param("win32", "AppData/Roaming/uv/data", id="windows"),
        pytest.param("darwin", "Library/Application Support/uv", id="macos"),
        pytest.param("linux", ".local/share/uv", id="linux"),
    ],
)
def test_discovery_uv_store_ignores_process_home_without_mapped_home(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    platform: str,
    store: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    uv_plant(uv_home / store / "python")

    assert uv_probed(env={"PATH": ""}) == []


@pytest.mark.parametrize(
    ("platform", "variable", "store"),
    [
        pytest.param("win32", "APPDATA", "uv/data", id="windows-appdata"),
        pytest.param("darwin", "XDG_DATA_HOME", "uv", id="macos-xdg"),
        pytest.param("linux", "XDG_DATA_HOME", "uv", id="linux-xdg"),
    ],
)
def test_discovery_uv_store_uses_mapped_directory_without_home(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    platform: str,
    variable: str,
    store: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    mapped = uv_home / "mapped"
    executable = uv_plant(mapped / store / "python")

    assert uv_probed(env={"PATH": "", variable: str(mapped)}) == [executable]


@pytest.mark.usefixtures("uv_home")
def test_discovery_uv_store_missing_root_is_not_an_error(uv_probed: UvProbe) -> None:
    assert uv_probed() == []


def test_discovery_uv_store_is_searched_after_path(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
) -> None:
    store_executable = uv_plant(uv_home / _UV_DATA_DIR / "python")
    (path_dir := uv_home / "path-bin").mkdir()
    (path_executable := path_dir / f"python{_NO_UV_MATCH}{_EXE_SUFFIX}").touch()
    monkeypatch.setenv("PATH", str(path_dir))

    assert uv_probed() == [str(path_executable), store_executable]


@_POSIX_PERMISSIONS
def test_discovery_uv_store_skips_unsearchable_install(
    uv_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    uv_plant: Callable[[Path], str],
    uv_probed: UvProbe,
    make_unsearchable: Callable[[Path], None],
) -> None:  # pragma: posix cover
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(store := uv_home / "store"))
    executable = uv_plant(store)
    (locked := store / "locked").mkdir()
    (store / "linked").symlink_to(locked / "install")
    make_unsearchable(locked)

    assert uv_probed() == [executable]


@pytest.mark.parametrize(
    ("spec", "install_version", "releaselevel", "expected"),
    [
        pytest.param("==3.99", "3.99.2", "final", True, id="minor-equality"),
        pytest.param(">=3.99,<3.100", "3.99.2", "final", True, id="minor-range"),
        pytest.param("==3.98", "3.99.2", "final", False, id="different-minor"),
        pytest.param(">=3.99a1", "3.99a2", "alpha", True, id="alpha"),
        pytest.param(">=3.99", "3.99a2", "alpha", True, id="alpha-minor-bound"),
        pytest.param(">=3.99b1", "3.99b2", "beta", True, id="beta"),
        pytest.param(">=3.99rc1", "3.99rc2", "candidate", True, id="candidate"),
    ],
)
def test_discovery_uv_patch_release_matches_minor_spec(
    tmp_path: Path, mocker: MockerFixture, spec: str, install_version: str, releaselevel: str, expected: bool
) -> None:
    store = tmp_path / "uv"
    executable = store / f"cpython-{install_version}-linux-x86_64-gnu" / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.touch()
    info = deepcopy(PythonInfo.current_system())
    info.executable = str(executable)
    info.system_executable = str(executable)
    info.version_info = info.version_info._replace(
        major=3, minor=99, micro={"final": 2}.get(releaselevel, 0), releaselevel=releaselevel, serial=2
    )
    mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", return_value=info, autospec=True)

    found = get_interpreter(spec, [], env={"PATH": "", "UV_PYTHON_INSTALL_DIR": str(store)})

    assert (found is info) is expected


def test_discovery_uv_invalid_hand_built_spec_skips_install(tmp_path: Path, mocker: MockerFixture) -> None:
    store = tmp_path / "uv"
    executable = store / "cpython-3.99.2-linux-x86_64-gnu" / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.touch()
    spec = PythonSpec.from_string_spec("==3.99")
    spec.version_specifier = SimpleSpecifierSet.from_string("==invalid")
    info = deepcopy(PythonInfo.current_system())
    info.executable = str(executable)
    mocker.patch("python_discovery._discovery.PathPythonInfo.from_exe", return_value=info, autospec=True)

    candidates = list(propose_interpreters(spec, [], env={"PATH": "", "UV_PYTHON_INSTALL_DIR": str(store)}))

    assert all(candidate is not info for candidate, _ in candidates)


def test_propose_interpreters_abs_path_oserror(tmp_path: Path) -> None:
    results = list(propose_interpreters(PythonSpec.from_string_spec(str(tmp_path / "nonexistent")), []))
    assert results == []


def test_propose_interpreters_try_first_with_valid(session_cache: DiskCache) -> None:
    results = list(propose_interpreters(PythonSpec.from_string_spec("python"), [sys.executable], session_cache))
    assert len(results) >= 1


def test_propose_interpreters_try_first_with_missing(tmp_path: Path) -> None:
    gen = propose_interpreters(PythonSpec.from_string_spec("python"), [str(tmp_path / "nonexistent")])
    results = []
    for result in gen:  # pragma: no branch, the loop runs zero or more times depending on the host
        results.append(result)
        break
    assert len(results) >= 0


@_POSIX_PERMISSIONS
def test_propose_interpreters_try_first_with_unsearchable(
    tmp_path: Path, session_cache: DiskCache, make_unsearchable: Callable[[Path], None]
) -> None:  # pragma: posix cover
    (locked := tmp_path / "locked").mkdir()
    (exe := locked / _PYTHON_NAME).touch()
    make_unsearchable(locked)

    candidate, _ = next(propose_interpreters(PythonSpec.from_string_spec("python"), [str(exe)], session_cache))

    assert candidate is not None
    assert candidate.executable == PythonInfo.current_system(session_cache).executable


def test_propose_interpreters_try_first_with_duplicate(tmp_path: Path, session_cache: DiskCache) -> None:
    link = tmp_path / _PYTHON_NAME
    _link_current_interpreter(link)
    results = list(propose_interpreters(PythonSpec.from_string_spec("python"), [str(link), str(link)], session_cache))
    assert [info.executable for info, _ in results if info is not None].count(str(link)) == 1


def test_propose_interpreters_relative_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_cache: DiskCache,
) -> None:
    link = tmp_path / _PYTHON_NAME
    _link_current_interpreter(link)
    spec = PythonSpec.from_string_spec(link.name)
    spec.path = link.name
    monkeypatch.setenv("PATH", str(tmp_path))
    results = list(propose_interpreters(spec, [], session_cache))
    assert any(info is not None and info.executable == str(link) for info, _ in results)


def test_lazy_path_dump_basic(tmp_path: Path) -> None:
    result = repr(LazyPathDump(0, tmp_path, {}))
    assert "PATH[0]" in result
    assert "with =>" not in result


def test_lazy_path_dump_debug_with_dir(tmp_path: Path) -> None:
    (tmp_path / "subdir").mkdir()
    result = repr(LazyPathDump(0, tmp_path, {"_VIRTUALENV_DEBUG": "1"}))
    assert "subdir" not in result


def test_lazy_path_dump_debug_non_executable(tmp_path: Path) -> None:
    (tmp_path / "not_executable").touch(mode=0o644)
    result = repr(LazyPathDump(0, tmp_path, {"_VIRTUALENV_DEBUG": "1"}))
    assert "not_executable" not in result


def test_lazy_path_dump_debug_oserror(tmp_path: Path, mocker: MockerFixture) -> None:
    (tmp_path / "bad_file").touch()
    mocker.patch.object(LazyPathDump, "_is_executable", side_effect=OSError("permission denied"), autospec=True)
    assert "bad_file" in repr(LazyPathDump(0, tmp_path, {"_VIRTUALENV_DEBUG": "1"}))


def test_active_versions_pyenv_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYENV_VERSION", "3.12.0:3.11.0")
    versions = list(_active_versions(dict(os.environ)))
    assert versions == ["3.12.0", "3.11.0"]


def test_active_versions_python_version_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    (tmp_path / ".python-version").write_text("3.12.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    versions = list(_active_versions(dict(os.environ)))
    assert versions == ["3.12.0"]


def test_active_versions_global_version_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    (tmp_path / "version").write_text("3.11.0\n", encoding="utf-8")
    versions = list(_active_versions(dict(os.environ)))
    assert versions == ["3.11.0"]


def test_active_versions_no_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYENV_VERSION", raising=False)
    monkeypatch.delenv("PYENV_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    versions = list(_active_versions(dict(os.environ)))
    assert versions == []


def test_read_python_version_file_found(tmp_path: Path) -> None:
    (tmp_path / ".python-version").write_text("3.12.0\n# comment\n", encoding="utf-8")
    result = _read_python_version_file(str(tmp_path))
    assert result == ["3.12.0"]


def test_read_python_version_file_not_found(tmp_path: Path) -> None:
    result = _read_python_version_file(str(tmp_path), search_parents=False)
    assert result is None


def test_read_python_version_file_search_parents(tmp_path: Path) -> None:
    (tmp_path / ".python-version").write_text("3.11.0\n", encoding="utf-8")
    child = tmp_path / "child"
    child.mkdir()
    result = _read_python_version_file(str(child))
    assert result == ["3.11.0"]


def test_read_python_version_file_direct_path(tmp_path: Path) -> None:
    version_file = tmp_path / "version"
    version_file.write_text("3.12.0\n", encoding="utf-8")
    result = _read_python_version_file(str(version_file), search_parents=False)
    assert result == ["3.12.0"]


def test_resolve_shim_no_match() -> None:
    result = _resolve_shim("/some/random/path", dict(os.environ))
    assert result is None


def test_path_exe_finder_returns_callable(tmp_path: Path) -> None:
    finder = path_exe_finder(PythonSpec.from_string_spec("python3.12"))
    assert callable(finder)
    results = list(finder(tmp_path))
    assert results == []


@_POSIX_PERMISSIONS
@pytest.mark.parametrize("spec", ["python3.12", "3.12"])
def test_path_exe_finder_skips_link_into_unsearchable_directory(
    tmp_path: Path, spec: str, make_unsearchable: Callable[[Path], None]
) -> None:  # pragma: posix cover
    (locked := tmp_path / "locked").mkdir()
    (locked / "python").touch()
    (path_dir := tmp_path / "bin").mkdir()
    (path_dir / "python3.12").symlink_to(locked / "python")
    (reachable := path_dir / "python3").touch()
    make_unsearchable(locked)

    assert [exe for exe, _ in path_exe_finder(PythonSpec.from_string_spec(spec))(path_dir)] == [reachable]


@pytest.mark.parametrize(
    ("spec", "name"),
    [
        pytest.param("python_custom", "python_custom.exe", id="bare-name"),
        pytest.param("pythonw.exe", "pythonw.exe", id="exe-suffix"),
        pytest.param("python3.13t.Exe", "python3.13t.Exe", id="mixed-case-exe-suffix"),
    ],
)
def test_path_exe_finder_win32_direct_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: str, name: str
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    (tmp_path / name).touch()

    finder = path_exe_finder(PythonSpec.from_string_spec(spec))

    assert list(finder(tmp_path)) == [(tmp_path / name, False)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows executable names")
@pytest.mark.parametrize("name", ["python3.exe", "PYTHON3.EXE", "pythonw.exe"])
def test_discovery_via_path_exe_suffixed_name(tmp_path: Path, name: str) -> None:  # pragma: win32 cover
    venv = tmp_path / "venv"
    check_call([sys.executable, "-m", "venv", "--without-pip", str(venv)])
    scripts = venv / "Scripts"
    shutil.copyfile(scripts / "python.exe", scripts / "python3.exe")

    interpreter = get_interpreter(name, [], env={"PATH": str(scripts), "SYSTEMROOT": os.environ["SYSTEMROOT"]})

    assert interpreter is not None
    assert interpreter.executable == str(scripts / name)


def test_propose_interpreters_abs_path_exists(session_cache: DiskCache) -> None:
    results = list(propose_interpreters(PythonSpec.from_string_spec(sys.executable), [], session_cache))
    assert len(results) >= 1


def test_propose_interpreters_relative_spec_is_abs(tmp_path: Path, session_cache: DiskCache) -> None:
    link = tmp_path / _PYTHON_NAME
    _link_current_interpreter(link)
    spec = PythonSpec.from_string_spec(str(link))
    spec.path = str(link)
    results = list(propose_interpreters(spec, [], session_cache))
    assert len(results) >= 1


def test_resolve_shim_match_no_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shims = tmp_path / "shims"
    shims.mkdir()
    (tmp_path / "versions").mkdir()
    monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
    result = _resolve_shim(str(shims / "python3"), dict(os.environ))
    assert result is None


def test_resolve_shim_dir_no_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
    result = _resolve_shim("/other/dir/python3", dict(os.environ))
    assert result is None


def test_read_python_version_file_reaches_root() -> None:
    result = _read_python_version_file("/nonexistent/deep/path/that/does/not/exist")
    assert result is None


def test_read_python_version_file_empty_versions(tmp_path: Path) -> None:
    (tmp_path / ".python-version").write_text("# only comments\n\n", encoding="utf-8")
    result = _read_python_version_file(str(tmp_path), search_parents=False)
    assert result is None


def test_read_python_version_file_skips_unreadable_file(tmp_path: Path, mocker: MockerFixture) -> None:
    version_file = tmp_path / ".python-version"
    version_file.write_text("3.12\n", encoding="utf-8")
    mocker.patch.object(os, "open", side_effect=PermissionError, autospec=True)

    assert _read_python_version_file(str(version_file), search_parents=False) is None


def test_read_python_version_file_skips_device(tmp_path: Path, mocker: MockerFixture) -> None:
    version_file = tmp_path / ".python-version"
    version_file.write_text("3.12\n", encoding="utf-8")
    status = list(version_file.stat())
    status[stat.ST_MODE] = stat.S_IFCHR
    mocker.patch.object(os, "fstat", return_value=os.stat_result(status), autospec=True)

    assert _read_python_version_file(str(version_file), search_parents=False) is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFOs")
def test_versions_in_file_skips_fifo(tmp_path: Path) -> None:  # pragma: posix cover
    # a writer that never closes makes an unfixed read wait forever, so the call runs in a thread with a deadline
    os.mkfifo(version_file := tmp_path / ".python-version")
    reader = os.open(version_file, os.O_RDONLY | os.O_NONBLOCK)
    writer = os.open(version_file, os.O_WRONLY | os.O_NONBLOCK)
    os.write(writer, b"3.12\n")
    results: list[list[str]] = []
    worker = threading.Thread(target=lambda: results.append(_versions_in_file(version_file)))
    try:
        worker.start()
        worker.join(timeout=10)
        assert results == [[]]
    finally:
        os.close(writer)
        os.close(reader)
        worker.join()


def test_get_interpreter_multi_spec_all_fail(session_cache: DiskCache) -> None:
    result = get_interpreter(["magic-one", "magic-two"], cache=session_cache)
    assert result is None


def test_get_interpreter_multi_spec_fallback(session_cache: DiskCache) -> None:
    result = get_interpreter(["magic-one", sys.executable], cache=session_cache)
    assert result is not None
    assert result.executable == sys.executable
