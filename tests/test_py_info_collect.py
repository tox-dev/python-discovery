from __future__ import annotations

import ast
import json
import logging
import os
import shutil
import stat
import sys
import sysconfig
from itertools import takewhile
from pathlib import Path
from subprocess import run
from textwrap import dedent
from types import ModuleType
from typing import TYPE_CHECKING, Final, NamedTuple

import pytest
import vermin

import python_discovery
from python_discovery import PythonInfo
from python_discovery._py_info_collect import PythonInfoCollector, _decoded_as

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_mock import MockerFixture, MockType

_SCRIPT: Final[Path] = Path(python_discovery.__file__).parent / "_py_info_collect.py"


class _VersionInfo(NamedTuple):
    major: int
    minor: int
    micro: int
    releaselevel: str
    serial: int


def test_script_parses_down_to_python27() -> None:
    py2, py3 = vermin.detect(_SCRIPT.read_text(encoding="utf-8"))
    assert py2 is not None, "script no longer parses on Python 2.7, the version gate cannot run there"
    assert py2 <= (2, 7)
    assert py3 is not None
    assert py3 <= (3, 6), "script grew a requirement newer than the collection floor"


def test_script_version_gate_precedes_imports() -> None:
    body = ast.parse(_SCRIPT.read_text(encoding="utf-8")).body
    before_gate = takewhile(lambda node: not isinstance(node, ast.If), body)
    imported = [
        alias.name for node in before_gate if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names
    ]
    assert imported == ["sys"], "only sys may load before the version gate; Python 3.0/3.1 lack sysconfig"


def test_script_version_gate_reports_executable() -> None:
    result = run(
        [
            sys.executable,
            "-c",
            (
                "from runpy import run_path; import sys; sys.version_info = (3, 5, 10, 'final', 0); "
                "run_path(sys.argv[1], run_name='__main__')"
            ),
            str(_SCRIPT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stderr) == (79, f"unsupported Python version 3.5.10\n{sys.executable}")


@pytest.mark.parametrize(
    ("args", "start", "end"),
    [
        pytest.param((), "", "", id="no-cookies"),
        pytest.param(("startcookie",), "startcookie", "", id="start-only"),
        pytest.param(("startcookie", "endcookie"), "startcookie", "endcookie", id="both-cookies"),
    ],
)
def test_script_wraps_payload_in_reversed_cookies(args: tuple[str, ...], start: str, end: str) -> None:
    out = _run_script(*args)
    prefix, suffix = start[::-1], end[::-1]
    assert out.startswith(prefix)
    assert out.endswith(suffix)
    payload = json.loads(out[len(prefix) : len(out) - len(suffix)])
    assert payload["version_info"]["major"] == sys.version_info.major


def _run_script(*args: str) -> str:
    return run([sys.executable, str(_SCRIPT), *args], capture_output=True, text=True, check=True).stdout


def test_script_payload_matches_in_process_collection() -> None:
    assert set(json.loads(_run_script())) == set(PythonInfo().to_dict())


def test_script_payload_loads_as_python_info() -> None:
    info = PythonInfo.from_json(_run_script())
    assert tuple(info.version_info[:3]) == tuple(sys.version_info[:3])
    assert info.executable == sys.executable


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names are not bytes")
def test_script_names_files_as_host_does(tmp_path: Path) -> None:
    python = tmp_path / os.fsdecode(b"p\xc3\xa8re") / "python3"
    python.parent.mkdir()
    python.symlink_to(sys.executable)
    env = {**os.environ, "PYTHONUTF8": "1"}

    out = run([str(python), str(_SCRIPT), "", "", "iso8859-1"], capture_output=True, text=True, check=True, env=env)

    assert json.loads(out.stdout)["executable"] == os.fsencode(python).decode("iso8859-1")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names are not bytes")
def test_decoded_as_other_file_system_encoding() -> None:
    name, lone_surrogate = os.fsdecode(b"/opt/p\xc3\xa8re"), "\ud800"
    data = {"prefix": name, "path": [name, lone_surrogate], "sysconfig_vars": {"LIBDIR": name, "Py_DEBUG": 0}}
    host_name = b"/opt/p\xc3\xa8re".decode("iso8859-1")
    assert _decoded_as("iso8859-1", data) == {
        "prefix": host_name,
        "path": [host_name, lone_surrogate],
        "sysconfig_vars": {"LIBDIR": host_name, "Py_DEBUG": 0},
    }


def test_decoded_as_own_file_system_encoding() -> None:
    data = {"prefix": "/opt/python"}
    assert _decoded_as(sys.getfilesystemencoding(), data) is data


@pytest.fixture
def no_framework(mocker: MockerFixture) -> None:
    get_config_var = sysconfig.get_config_var
    mocker.patch.object(
        sysconfig,
        "get_config_var",
        # ty: ignore[deprecated] generic keys may include deprecated SO
        side_effect=lambda name: "" if name == "PYTHONFRAMEWORK" else get_config_var(name),
        autospec=True,
    )


@pytest.fixture
def not_a_venv(mocker: MockerFixture) -> None:
    mocker.patch.object(sys, "real_prefix", None, create=True)
    mocker.patch.object(sys, "base_prefix", sys.prefix)


def _layout_regular_file(tmp_path: Path) -> tuple[Path, Path]:
    exe = tmp_path / "python"
    exe.touch()
    return exe, exe


def _layout_broken_symlink(tmp_path: Path) -> tuple[Path, Path]:
    link = tmp_path / "python"
    link.symlink_to(tmp_path / "missing")
    return link, link


def _layout_absolute_symlink(tmp_path: Path) -> tuple[Path, Path]:
    exe = tmp_path / "install" / "bin" / "python3.12"
    exe.parent.mkdir(parents=True)
    exe.touch()
    link = tmp_path / "symdir" / "python3"
    link.parent.mkdir()
    link.symlink_to(exe)
    return link, exe


def _layout_relative_chain(tmp_path: Path) -> tuple[Path, Path]:
    exe = tmp_path / "python3.12"
    exe.touch()
    (tmp_path / "python3").symlink_to("python3.12")
    link = tmp_path / "python"
    link.symlink_to("python3")
    return link, exe


def _layout_tree_symlink(tmp_path: Path) -> tuple[Path, Path]:
    real_bin = tmp_path / "install" / "bin"
    real_bin.mkdir(parents=True)
    (real_bin / "python3").touch()
    tree_link = tmp_path / "tree"
    tree_link.symlink_to(tmp_path / "install")
    via_tree = tree_link / "bin" / "python3"
    return via_tree, via_tree


def _layout_normpath_mismatch(tmp_path: Path) -> tuple[Path, Path]:
    real_dir = tmp_path / "deep" / "real"
    real_dir.mkdir(parents=True)
    (tmp_path / "deep" / "exe").touch()
    (real_dir / "python").symlink_to("../exe")
    dir_link = tmp_path / "link"
    dir_link.symlink_to(real_dir)
    via_link = dir_link / "python"
    return via_link, via_link


def _layout_stdlib_landmark(tmp_path: Path) -> tuple[Path, Path]:
    exe = tmp_path / "install" / "bin" / "python3.12"
    exe.parent.mkdir(parents=True)
    exe.touch()
    alias_bin = tmp_path / "alias" / "bin"
    alias_bin.mkdir(parents=True)
    landmark = tmp_path / "alias" / "lib" / Path(os.__file__).parent.name / "os.py"
    landmark.parent.mkdir(parents=True)
    landmark.touch()
    link = alias_bin / "python3"
    link.symlink_to(exe)
    return link, link


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
@pytest.mark.usefixtures("no_framework", "not_a_venv")
@pytest.mark.parametrize(
    "layout",
    [
        pytest.param(_layout_regular_file, id="regular-file"),
        pytest.param(_layout_broken_symlink, id="broken-symlink"),
        pytest.param(_layout_absolute_symlink, id="absolute-symlink"),
        pytest.param(_layout_relative_chain, id="relative-chain"),
        pytest.param(_layout_tree_symlink, id="tree-preserved"),
        pytest.param(_layout_normpath_mismatch, id="normpath-mismatch"),
        pytest.param(_layout_stdlib_landmark, id="stdlib-landmark-kept"),
    ],
)
def test_system_executable_resolves_executable_symlink_only(
    tmp_path: Path,
    mocker: MockerFixture,
    layout: Callable[[Path], tuple[Path, Path]],
) -> None:
    path, expected = layout(tmp_path)
    mocker.patch.object(sys, "executable", str(path))
    assert PythonInfo().system_executable == str(expected)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
@pytest.mark.usefixtures("no_framework", "not_a_venv")
@pytest.mark.parametrize(
    "foreign",
    [
        pytest.param("lib", id="lib"),
        pytest.param("lib/{stdlib}", id="stdlib"),
        pytest.param("lib/{stdlib}/os.py", id="landmark"),
    ],
)
def test_system_executable_ignores_foreign_stdlib_landmark(tmp_path: Path, mocker: MockerFixture, foreign: str) -> None:
    link, _ = _layout_stdlib_landmark(tmp_path)
    foreign_path = str(tmp_path / "alias" / foreign.format(stdlib=Path(os.__file__).parent.name))
    real_lstat = os.lstat

    def lstat_with_foreign_owner(path: str) -> os.stat_result:
        status = list(real_lstat(path))
        if os.path.normpath(path) == foreign_path:
            status[stat.ST_UID] = os.geteuid() + 1
        return os.stat_result(status)

    mocker.patch.object(os, "lstat", side_effect=lstat_with_foreign_owner, autospec=True)
    mocker.patch.object(sys, "executable", str(link))
    assert PythonInfo().system_executable == str(tmp_path / "install" / "bin" / "python3.12")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
@pytest.mark.usefixtures("not_a_venv")
def test_system_executable_framework_symlink_kept(tmp_path: Path, mocker: MockerFixture) -> None:
    link, _exe = _layout_absolute_symlink(tmp_path)
    get_config_var = sysconfig.get_config_var
    mocker.patch.object(
        sysconfig,
        "get_config_var",
        # ty: ignore[deprecated] generic keys may include deprecated SO
        side_effect=lambda name: "Python" if name == "PYTHONFRAMEWORK" else get_config_var(name),
        autospec=True,
    )
    mocker.patch.object(sys, "executable", str(link))
    assert PythonInfo().system_executable == str(link)


def _old_style_virtualenv(mocker: MockerFixture, _tmp_path: Path) -> None:
    mocker.patch.object(sys, "real_prefix", "/some/real/prefix", create=True)


def _venv_without_base_executable(mocker: MockerFixture, tmp_path: Path) -> None:
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", None, create=True)


def _venv_base_executable_is_self(mocker: MockerFixture, tmp_path: Path) -> None:
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", sys.executable, create=True)


def _venv_missing_base_before_311(mocker: MockerFixture, tmp_path: Path) -> None:
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", str(tmp_path / "python"), create=True)
    mocker.patch.object(sys, "version_info", _VersionInfo(3, 9, 0, "final", 0))


def _venv_missing_base_no_candidates(mocker: MockerFixture, tmp_path: Path) -> None:
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", str(tmp_path / "python"), create=True)
    mocker.patch.object(sys, "version_info", _VersionInfo(3, 12, 0, "final", 0))


def _venv(mocker: MockerFixture, base_prefix: Path) -> None:
    mocker.patch.object(sys, "real_prefix", None, create=True)
    mocker.patch.object(sys, "base_prefix", str(base_prefix))
    mocker.patch.object(sys, "base_exec_prefix", str(base_prefix))


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(_old_style_virtualenv, id="old-style-virtualenv"),
        pytest.param(_venv_without_base_executable, id="no-base-executable"),
        pytest.param(_venv_base_executable_is_self, id="base-executable-is-self"),
        pytest.param(_venv_missing_base_before_311, id="missing-base-before-311"),
        pytest.param(_venv_missing_base_no_candidates, id="missing-base-no-candidates"),
    ],
)
def test_system_executable_undetermined(
    mocker: MockerFixture, tmp_path: Path, state: Callable[[MockerFixture, Path], None]
) -> None:
    state(mocker, tmp_path)
    assert PythonInfo().system_executable is None


def test_system_executable_from_existing_base(mocker: MockerFixture, tmp_path: Path) -> None:
    base = tmp_path / "python3.12"
    base.touch()
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", str(base), create=True)
    assert PythonInfo().system_executable == str(base)


@pytest.mark.usefixtures("no_framework")
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX versioned executable fallback")
def test_system_executable_prefers_exact_version_for_distinct_file(mocker: MockerFixture, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    versioned = bin_dir / "python3.13"
    versioned.touch()
    generic = bin_dir / "python3"
    generic.touch()
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", str(generic), create=True)
    mocker.patch.object(sys, "version_info", _VersionInfo(3, 13, 0, "final", 0))
    assert PythonInfo().system_executable == str(versioned)


@pytest.mark.usefixtures("no_framework")
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable symlink")
def test_system_executable_prefers_generic_alias_of_exact_version(mocker: MockerFixture, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    versioned = bin_dir / "python3.13"
    versioned.touch()
    generic = bin_dir / "python3"
    generic.symlink_to(versioned.name)
    landmark = tmp_path / "lib" / Path(os.__file__).parent.name / "os.py"
    landmark.parent.mkdir(parents=True)
    landmark.touch()
    _venv(mocker, tmp_path)
    mocker.patch.object(sys, "_base_executable", str(generic), create=True)
    mocker.patch.object(sys, "version_info", _VersionInfo(3, 13, 0, "final", 0))
    assert PythonInfo().system_executable == str(generic)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX versioned executable fallback")
def test_system_executable_versioned_fallback(mocker: MockerFixture, tmp_path: Path) -> None:
    _venv_missing_base_no_candidates(mocker, tmp_path)
    versioned = tmp_path / "python3.12"
    versioned.touch()
    (tmp_path / "python3").touch()
    assert PythonInfo().system_executable == str(versioned)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX versioned executable fallback")
def test_system_executable_pypy_fallback(mocker: MockerFixture, tmp_path: Path) -> None:
    _venv_missing_base_no_candidates(mocker, tmp_path)
    mocker.patch("platform.python_implementation", return_value="PyPy", autospec=True)
    mocker.patch.object(sys, "pypy_version_info", (7, 3, 11, "final", 0), create=True)
    pypy = tmp_path / "pypy3"
    pypy.touch()
    assert PythonInfo().system_executable == str(pypy)


@pytest.mark.parametrize(
    "base_name",
    [
        pytest.param("python3.12", id="existing-base"),
        pytest.param(
            "python",
            id="versioned-fallback",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX versioned executable fallback"),
        ),
    ],
)
def test_system_executable_outside_base_install(mocker: MockerFixture, tmp_path: Path, base_name: str) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "python3.12").touch()
    _venv(mocker, tmp_path / "install")
    mocker.patch.object(sys, "_base_executable", str(checkout / base_name), create=True)
    mocker.patch.object(sys, "version_info", _VersionInfo(3, 12, 0, "final", 0))
    assert PythonInfo().system_executable is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory symlink")
def test_system_executable_inside_symlinked_base_install(mocker: MockerFixture, tmp_path: Path) -> None:
    base = tmp_path / "Cellar" / "bin" / "python3.12"
    base.parent.mkdir(parents=True)
    base.touch()
    (tmp_path / "opt").symlink_to(tmp_path / "Cellar")
    _venv(mocker, tmp_path / "opt")
    mocker.patch.object(sys, "_base_executable", str(base), create=True)
    assert PythonInfo().system_executable == str(base)


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows venv launcher starts the home interpreter itself")
def test_planted_base_executable_never_runs(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    planted = tmp_path / "home" / "python3"
    planted.parent.mkdir()
    planted.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    planted.chmod(0o755)
    (tmp_path / "pyvenv.cfg").write_text(f"home = {planted.parent}\n", encoding="utf-8")
    interpreter = tmp_path / "python3"
    shutil.copy(os.path.realpath(sys.executable), interpreter)
    # A copied interpreter finds no standard library when its build prefix is missing, as with uv's builds.
    stdlib = Path(sysconfig.get_path("stdlib"))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(stdlib), str(stdlib / "lib-dynload")])}
    with pytest.raises(RuntimeError, match="failed to detect"):
        PythonInfo.from_exe(str(interpreter), env=env)
    assert not marker.exists()


def test_tcl_tk_libs_none_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TCL_LIBRARY", raising=False)
    info = PythonInfo()
    assert (info.tcl_lib, info.tk_lib) == (None, None)


def test_tcl_tk_libs_queried_with_env(tmp_path: Path, mocker: MockerFixture) -> None:
    tk_dir = tmp_path / "tk8.6"
    tk_dir.mkdir()
    _fake_tkinter(mocker, {"info library": "/tcl-lib", "set tk_library": str(tk_dir)}.__getitem__)
    assert PythonInfoCollector._get_tcl_tk_libs() == ("/tcl-lib", str(tk_dir))


def _fake_tkinter(mocker: MockerFixture, eval_side_effect: Callable[[str], str] | Exception) -> MockType:
    evaluate = mocker.create_autospec(lambda *_: None, side_effect=eval_side_effect)
    profile = mocker.create_autospec(lambda *_: None, return_value=None)
    interpreter = type(
        "Tk",
        (),
        {
            "__init__": lambda self, **_: self.readprofile("Tk", "Tk"),
            "readprofile": staticmethod(profile),
            "eval": staticmethod(evaluate),
        },
    )
    module = mocker.create_autospec(
        ModuleType,
        instance=True,
        TclError=_TclError,
        TkVersion=8.6,
        Tk=interpreter,
        Tcl=mocker.create_autospec(lambda: None, side_effect=lambda: interpreter(useTk=False)),
    )
    mocker.patch.dict(sys.modules, {"tkinter": module})
    return profile


class _TclError(Exception):
    # Stands in for tkinter.TclError; an except clause needs a real exception type.
    ...


@pytest.mark.parametrize(
    ("folder", "tk_version"),
    [
        pytest.param("tk8.6", "8.6", id="minor"),
        pytest.param("tk8", "8.6", id="major"),
        pytest.param("tk8.10", "8.10", id="two-digit-minor"),
    ],
)
def test_tk_lib_resolved_without_loading_tk(
    tmp_path: Path, mocker: MockerFixture, folder: str, tk_version: str
) -> None:
    tcl_dir, tk_dir = tmp_path / "tcl8.6", tmp_path / folder
    tk_dir.mkdir()
    (tk_dir / "tk.tcl").touch()

    def evaluate(script: str) -> str:
        if script == "info library":
            return str(tcl_dir)
        if script == "set tk_library":
            raise _TclError(script)
        raise AssertionError

    _fake_tkinter(mocker, evaluate)
    mocker.patch.dict(
        sys.modules, {"_tkinter": mocker.create_autospec(ModuleType, instance=True, TK_VERSION=tk_version)}
    )

    assert PythonInfoCollector._get_tcl_tk_libs() == (str(tcl_dir), str(tk_dir))


def test_tcl_tk_libs_none_without_tkinter(mocker: MockerFixture) -> None:
    mocker.patch.dict(sys.modules, {"tkinter": None})
    assert PythonInfoCollector._get_tcl_tk_libs() == (None, None)


def test_tcl_tk_libs_none_on_tcl_error(mocker: MockerFixture) -> None:
    _fake_tkinter(mocker, _TclError("fail"))
    assert PythonInfoCollector._get_tcl_tk_libs() == (None, None)


def test_tcl_tk_libs_skip_tk_profile(mocker: MockerFixture) -> None:
    profile = _fake_tkinter(mocker, {"info library": "/tcl-lib"}.__getitem__)
    profile.side_effect = AssertionError("Tk profile loaded")
    mocker.patch(
        "python_discovery._py_info_collect.PythonInfoCollector._resolve_tk_lib", return_value=None, autospec=True
    )

    assert PythonInfoCollector._get_tcl_tk_libs() == ("/tcl-lib", None)
    profile.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no fork, so it probes Tcl in process")
def test_tcl_tk_libs_come_from_a_child(tmp_path: Path, mocker: MockerFixture) -> None:
    # Tcl's fork handler would start a notifier thread in every later fork child of this process.
    (tmp_path / "tkinter.py").write_text(
        dedent(
            """
            import os


            class TclError(Exception):
                pass


            class Tk:
                def __init__(self, useTk=True):
                    pass

                def eval(self, script):
                    if script == "info library":
                        return os.environ["TCL_LIBRARY"]
                    if script == "set tk_library":
                        return os.path.join(os.path.dirname(os.environ["TCL_LIBRARY"]), "tk8.6")
                    raise TclError(script)
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / "_tkinter.py").write_text('TK_VERSION = "8.6"\n', encoding="utf-8")
    library, tk_library = str(tmp_path / "tcl8.6"), tmp_path / "tk8.6"
    tk_library.mkdir()
    mocker.patch.dict(os.environ, {"PYTHONPATH": str(tmp_path), "TCL_LIBRARY": library})
    mocker.patch.dict(sys.modules)
    sys.modules.pop("_tkinter", None)
    _fake_tkinter(mocker, AssertionError("Tcl ran in this process"))

    info = PythonInfo()

    assert (info.tcl_lib, info.tk_lib, "_tkinter" in sys.modules) == (library, str(tk_library), False)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no fork, so it probes Tcl in process")
def test_tcl_tk_libs_from_a_child_on_first_import(tmp_path: Path) -> None:
    # The cache seed runs at import, so it must not need a part of the module defined after it.
    code = "from python_discovery import PythonInfo; PythonInfo.current()"
    result = run(
        [sys.executable, "-c", code],
        env={**os.environ, "TCL_LIBRARY": str(tmp_path)},
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert (result.returncode, result.stderr) == (0, "")


def test_tcl_tk_libs_probed_in_process_on_windows(
    tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    tk_dir = tmp_path / "tk8.6"
    tk_dir.mkdir()
    _fake_tkinter(mocker, {"info library": "/tcl-lib", "set tk_library": str(tk_dir)}.__getitem__)
    child = mocker.patch("python_discovery._cached_py_info.run_subprocess", autospec=True)
    mocker.patch.dict(os.environ, {"TCL_LIBRARY": "/tcl-lib"})
    monkeypatch.setattr(sys, "platform", "win32")

    info = PythonInfo()

    assert (info.tcl_lib, info.tk_lib, child.call_count) == ("/tcl-lib", str(tk_dir), 0)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no fork, so it probes Tcl in process")
@pytest.mark.parametrize(
    "probe",
    [
        pytest.param([(RuntimeError("probe failed"), None)], id="failed-probe"),
        pytest.param(FileNotFoundError("probe failed"), id="missing-script"),
    ],
)
def test_tcl_tk_libs_none_when_the_child_fails(
    tmp_path: Path,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    probe: list[tuple[RuntimeError, None]] | FileNotFoundError,
) -> None:
    mocker.patch("python_discovery._cached_py_info.run_subprocess", autospec=True, side_effect=probe)
    mocker.patch.dict(os.environ, {"TCL_LIBRARY": str(tmp_path)})
    caplog.set_level(logging.DEBUG, logger="python_discovery._py_info")

    info = PythonInfo()

    assert ((info.tcl_lib, info.tk_lib), caplog.messages) == (
        (None, None),
        [f"no Tcl and Tk libraries for {sys.executable}: probe failed"],
    )


def test_system_stdlib_empty_when_scheme_lacks_path(mocker: MockerFixture) -> None:
    names = tuple(name for name in sysconfig.get_path_names() if name not in {"stdlib", "platstdlib"})
    mocker.patch.object(sysconfig, "get_path_names", return_value=names, autospec=True)
    info = PythonInfo()
    assert (info.system_stdlib, info.system_stdlib_platform) == ("", "")
