from __future__ import annotations

import json
import logging
import os
import shlex
import sys
import tempfile
from io import StringIO
from os import read
from pathlib import Path
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired, check_call, list2cmdline
from threading import Event, Thread
from threading import enumerate as active_threads
from time import monotonic
from typing import TYPE_CHECKING, Final

import pytest

from python_discovery import ContentStore, DiskCache, PythonInfo
from python_discovery._cached_py_info import (
    _MAX_QUERY_OUTPUT,
    _PY_INFO_SCRIPT,
    LogCmd,
    _collect_query_output,
    _get_from_cache,
    _get_via_file_cache,
    _load_cached_py_info,
    _resolve_py_info_script,
    _script_hash,
    gen_cookie,
    run_subprocess,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import IO

    from pytest_mock import MockerFixture, MockType


def test_gen_cookie_length() -> None:
    cookie = gen_cookie()
    assert len(cookie) == 32


def test_log_cmd_repr() -> None:
    cmd = LogCmd(["python", "-c", "print('hello')"])
    assert "python" in repr(cmd)
    assert cmd.env is None


def test_log_cmd_repr_with_env() -> None:
    result = repr(LogCmd(["python", "-c", "print('hello')"], env={"FOO": "bar"}))
    assert "python" in result
    assert "env of" in result
    assert "FOO" in result


def test_resolve_py_info_script_file_exists() -> None:
    with _resolve_py_info_script() as script:
        assert script.exists()
        assert script.name == "_py_info_collect.py"


def test_resolve_py_info_script_fallback_to_pkgutil(mocker: MockerFixture) -> None:
    mocker.patch("python_discovery._cached_py_info.Path.is_file", return_value=False, autospec=True)
    mocker.patch("pkgutil.get_data", return_value=b"# mock script", autospec=True)
    with _resolve_py_info_script() as script:
        assert script.exists()
        content = script.read_text(encoding="utf-8")
        assert content == "# mock script"
        assert script.parent != Path(tempfile.gettempdir())
        assert list(script.parent.iterdir()) == [script]
    assert not script.parent.exists()


def test_resolve_py_info_script_pkgutil_returns_none(mocker: MockerFixture) -> None:
    mocker.patch("python_discovery._cached_py_info.Path.is_file", return_value=False, autospec=True)
    mocker.patch("pkgutil.get_data", return_value=None, autospec=True)
    with pytest.raises(FileNotFoundError, match="cannot locate"), _resolve_py_info_script():
        pass  # pragma: no cover, the cache file is absent on this path


def test_run_subprocess_success() -> None:
    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))
    assert failure is None
    assert result is not None
    assert isinstance(result, PythonInfo)


def test_run_subprocess_skips_child_fd_close_loop(mocker: MockerFixture) -> None:
    popen: Final[MockType] = mocker.patch("python_discovery._cached_py_info.Popen", autospec=True, side_effect=Popen)
    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))
    assert (failure, isinstance(result, PythonInfo), popen.call_args.kwargs["close_fds"]) == (None, True, False)


def test_run_subprocess_bad_exe() -> None:
    failure, result = run_subprocess(PythonInfo, "/nonexistent/python", dict(os.environ))
    assert failure is not None
    assert result is None
    assert isinstance(failure, RuntimeError)


def test_run_subprocess_invalid_json(mocker: MockerFixture) -> None:
    mocker.patch(
        "python_discovery._cached_py_info.Popen", return_value=_mock_process(mocker, "not json", "", 0), autospec=True
    )
    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))
    assert failure is not None
    assert result is None


def _mock_process(mocker: MockerFixture, out: str, err: str, code: int) -> MockType:
    streams: list[IO[str]] = []
    for value in (out, err):
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(value.encode())
        streams.append(os.fdopen(read_fd, "r", encoding="utf-8"))
    return mocker.MagicMock(
        spec=Popen, stdout=streams[0], stderr=streams[1], returncode=code, **{"wait.return_value": code}
    )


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
def test_from_exe_rejects_wrong_shape_json(tmp_path: Path, mocker: MockerFixture, output: str) -> None:
    start_cookie, end_cookie = "a" * 32, "b" * 32
    wrapped = f"{start_cookie}{output}{end_cookie}"
    mocker.patch(
        "python_discovery._cached_py_info.Popen",
        side_effect=[_mock_process(mocker, wrapped, "", 0), _mock_process(mocker, wrapped, "", 0)],
        autospec=True,
    )
    mocker.patch(
        "python_discovery._cached_py_info.gen_cookie", side_effect=[start_cookie, end_cookie] * 2, autospec=True
    )
    assert PythonInfo.from_exe(str(tmp_path / "python"), raise_on_error=False, ignore_cache=True) is None


def test_from_exe_rejects_json_without_cookies(tmp_path: Path, mocker: MockerFixture) -> None:
    output = PythonInfo().to_json()
    mocker.patch(
        "python_discovery._cached_py_info.Popen",
        side_effect=[_mock_process(mocker, output, "", 0), _mock_process(mocker, output, "", 0)],
        autospec=True,
    )
    assert PythonInfo.from_exe(str(tmp_path / "python"), raise_on_error=False, ignore_cache=True) is None


def test_run_subprocess_with_cookies(mocker: MockerFixture) -> None:
    start_cookie = "a" * 32
    end_cookie = "b" * 32
    out = f"pre{start_cookie[::-1]}{json.dumps(PythonInfo().to_dict())}{end_cookie[::-1]}post"

    mocker.patch(
        "python_discovery._cached_py_info.Popen", return_value=_mock_process(mocker, out, "", 0), autospec=True
    )
    mocker.patch("python_discovery._cached_py_info.gen_cookie", side_effect=[start_cookie, end_cookie], autospec=True)

    mock_stdout = mocker.patch("sys.stdout", autospec=True)
    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))

    assert failure is None
    assert result is not None
    assert mock_stdout.write.call_count == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell launcher, and Windows file names are not bytes")
def test_run_subprocess_names_files_as_host_does(tmp_path: Path) -> None:  # pragma: posix cover
    directory = tmp_path / os.fsdecode(b"p\xc3\xa8re")
    directory.mkdir()
    # Stands in for Python 3.6, which ignores PYTHONUTF8 and decodes file names as its locale says, here as ASCII.
    launcher = directory / "python"
    launcher.write_text(
        "#!/bin/sh\n"
        'PYTHONUTF8=0 PYTHONCOERCECLOCALE=0 LC_ALL=C PYTHONPATH="$(dirname "$0")" '
        f'exec {shlex.quote(sys.executable)} "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    failure, result = run_subprocess(PythonInfo, str(launcher), dict(os.environ))

    assert failure is None
    assert result is not None
    assert str(directory) in result.path


def test_run_subprocess_timeout(mocker: MockerFixture) -> None:
    mocker.patch(
        "python_discovery._cached_py_info._collect_query_output", return_value=("", "timed out", -1), autospec=True
    )
    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))
    assert failure is not None
    assert "timed out" in str(failure)
    assert result is None


def test_run_subprocess_nonzero_exit(mocker: MockerFixture) -> None:
    mocker.patch(
        "python_discovery._cached_py_info.Popen",
        return_value=_mock_process(mocker, "some output", "some error", 1),
        autospec=True,
    )
    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))
    assert failure is not None
    assert "failed to query" in str(failure)
    assert result is None


@pytest.mark.parametrize("stream", [pytest.param("stdout", id="stdout"), pytest.param("stderr", id="stderr")])
def test_run_subprocess_rejects_large_output(probe: Path, stream: str) -> None:
    probe.write_text(f"import sys\nsys.{stream}.write('x' * {_MAX_QUERY_OUTPUT + 1})\n", encoding="utf-8")

    failure, result = run_subprocess(PythonInfo, sys.executable, dict(os.environ))
    assert result is None
    assert failure is not None
    assert "produced more than" in str(failure)


@pytest.mark.parametrize("stream", [pytest.param("stdout", id="stdout"), pytest.param("stderr", id="stderr")])
@pytest.mark.parametrize("timeout", [pytest.param(15, id="finite-timeout"), pytest.param(None, id="no-timeout")])
def test_collect_query_output_limit(stream: str, timeout: float | None) -> None:
    code = f"import sys; sys.{stream}.write('x' * {_MAX_QUERY_OUTPUT + 1})"
    process = Popen([sys.executable, "-c", code], stdin=DEVNULL, stdout=PIPE, stderr=PIPE, text=True)
    assert _collect_query_output(process, timeout) == (
        "",
        f"produced more than {_MAX_QUERY_OUTPUT} characters of output",
        -1,
    )


def test_collect_query_output_normalizes_trailing_newline(mocker: MockerFixture) -> None:
    assert _collect_query_output(_mock_process(mocker, "\r", "", 0), 1) == ("\n", "", 0)


def test_collect_query_output_decodes_split_utf8(mocker: MockerFixture) -> None:
    mocker.patch("python_discovery._cached_py_info.os.read", side_effect=lambda fd, _: read(fd, 1), autospec=True)
    assert _collect_query_output(_mock_process(mocker, "é", "", 0), 1) == ("é", "", 0)


@pytest.mark.parametrize(
    "code",
    [
        pytest.param("import time; time.sleep(2)", id="pipes-open"),
        pytest.param("import sys,time; sys.stdout.close(); sys.stderr.close(); time.sleep(2)", id="pipes-closed"),
    ],
)
def test_collect_query_output_timeout(code: str) -> None:
    process = Popen([sys.executable, "-c", code], stdin=DEVNULL, stdout=PIPE, stderr=PIPE, text=True)
    assert _collect_query_output(process, 0.1) == ("", "timed out", -1)


_INHERIT_QUERY_PIPES: Final[str] = (
    "import subprocess, sys\n"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], "
    "stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)\n"
)


def test_collect_query_output_timeout_reaps_readers() -> None:
    process = Popen([sys.executable, "-c", _INHERIT_QUERY_PIPES], stdin=DEVNULL, stdout=PIPE, stderr=PIPE, text=True)
    process.wait(timeout=5)
    before = set(active_threads())
    started = monotonic()

    assert _collect_query_output(process, 0.1) == ("", "timed out", -1)
    assert monotonic() - started < 2.5
    assert not set(active_threads()) - before


def test_collect_query_output_timeout_before_reading(mocker: MockerFixture) -> None:
    process = Popen([sys.executable, "-c", ""], stdin=DEVNULL, stdout=PIPE, stderr=PIPE, text=True)
    process.wait(timeout=5)
    release = Event()
    run = Thread.run

    def delayed_run(reader: Thread) -> None:
        release.wait(timeout=5)
        run(reader)

    mocker.patch.object(Thread, "run", side_effect=delayed_run, autospec=True)
    mocker.patch.object(process, "kill", side_effect=release.set, autospec=True)
    read_pipe = mocker.patch("python_discovery._cached_py_info.os.read", side_effect=read, autospec=True)

    assert _collect_query_output(process, 0.01) == ("", "timed out", -1)
    read_pipe.assert_not_called()


def test_collect_query_output_timeout_after_eof(mocker: MockerFixture) -> None:
    process = Popen([sys.executable, "-c", ""], stdin=DEVNULL, stdout=PIPE, stderr=PIPE, text=True)
    process.wait(timeout=5)
    mocker.patch.object(process, "wait", side_effect=[TimeoutExpired("python", 0), 0], autospec=True)
    mocker.patch.object(process, "kill", autospec=True)

    assert _collect_query_output(process, 1) == ("", "timed out", -1)
    process.kill.assert_called_once()


def test_collect_query_output_read_error(mocker: MockerFixture) -> None:
    process = Popen([sys.executable, "-c", ""], stdin=DEVNULL, stdout=PIPE, stderr=PIPE, text=True)
    process.wait(timeout=5)
    mocker.patch("python_discovery._cached_py_info.os.read", side_effect=OSError("broken pipe"), autospec=True)
    mocker.patch.object(process, "kill", autospec=True)

    with pytest.raises(OSError, match="broken pipe"):
        _collect_query_output(process, 1)
    process.kill.assert_called()


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        pytest.param(None, StringIO(""), id="stdout"),
        pytest.param(StringIO(""), None, id="stderr"),
    ],
)
def test_collect_query_output_requires_pipes(
    mocker: MockerFixture, stdout: StringIO | None, stderr: StringIO | None
) -> None:
    process = mocker.create_autospec(Popen, instance=True, stdout=stdout, stderr=stderr)

    with pytest.raises(ValueError, match="query output pipes are required"):
        _collect_query_output(process, 1)


def test_load_cached_py_info_valid(mocker: MockerFixture) -> None:
    result = _load_cached_py_info(
        PythonInfo, mocker.create_autospec(ContentStore, instance=True), PythonInfo().to_dict()
    )
    assert result is not None
    assert isinstance(result, PythonInfo)


def test_load_cached_py_info_bad_data(mocker: MockerFixture) -> None:
    store = mocker.create_autospec(ContentStore, instance=True)
    result = _load_cached_py_info(PythonInfo, store, {"bad": "data"})
    assert result is None
    store.remove.assert_called_once()


def test_load_cached_py_info_system_exe_missing(mocker: MockerFixture) -> None:
    store = mocker.create_autospec(ContentStore, instance=True)
    content = PythonInfo().to_dict()
    content["system_executable"] = "/nonexistent/python"
    mocker.patch("os.path.exists", return_value=False, autospec=True)
    result = _load_cached_py_info(PythonInfo, store, content)
    assert result is None
    store.remove.assert_called_once()


def test_get_via_file_cache_uses_cached(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    path = Path(sys.executable)
    env = dict(os.environ)

    result1 = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)
    assert isinstance(result1, PythonInfo)

    result2 = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)
    assert isinstance(result2, PythonInfo)


def test_get_via_file_cache_stale_hash(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    path = Path(sys.executable)
    env = dict(os.environ)

    result1 = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)
    assert isinstance(result1, PythonInfo)

    store = cache.py_info(path)
    data = store.read()
    assert data is not None
    data["hash"] = "stale_hash"
    store.write(data)

    result2 = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)
    assert isinstance(result2, PythonInfo)


@pytest.mark.parametrize(
    ("caller_machine", "expected"),
    [pytest.param("arm64", "arm64", id="reuse-native"), pytest.param("x86_64", "x86_64", id="switch-to-rosetta")],
)
def test_universal2_disk_cache_tracks_caller_machine(
    tmp_path: Path, mocker: MockerFixture, caller_machine: str, expected: str
) -> None:
    mocker.patch("platform.system", return_value="Darwin", autospec=True)
    mocker.patch("platform.machine", side_effect=["arm64", caller_machine], autospec=True)
    (tmp_path / "sitecustomize.py").write_text(
        "import os, platform, sysconfig\n"
        'sysconfig.get_platform = lambda: "macosx-11.0-universal2"\n'
        'platform.machine = lambda: os.environ["TARGET_MACHINE"]\n',
        encoding="utf-8",
    )
    cache = DiskCache(tmp_path / "cache")
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "TARGET_MACHINE": "arm64"}
    first = PythonInfo.from_exe(sys.executable, cache, resolve_to_host=False, env=env)
    assert first is not None
    assert first.machine == "arm64"

    env["TARGET_MACHINE"] = "x86_64"
    second = PythonInfo.from_exe(sys.executable, cache, ignore_cache=True, resolve_to_host=False, env=env)
    assert second is not None
    assert second.marker_environment["platform_machine"] == expected


@pytest.mark.skipif(sys.platform == "win32", reason="the interpreters are shell scripts")
def test_disk_cache_tracks_link_target(tmp_path: Path) -> None:  # pragma: posix cover
    (tmp_path / "sitecustomize.py").write_text(
        'import os, sys\nsys.executable, sys.prefix = os.environ["EXECUTABLE"], os.environ["PREFIX"]\n',
        encoding="utf-8",
    )
    old = _interpreter_with_prefix(tmp_path / "old", "/opt/3.13")
    new = _interpreter_with_prefix(tmp_path / "new", "/opt/3.14")
    cache, link = DiskCache(tmp_path / "cache"), tmp_path / "python"
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}

    link.symlink_to(old)
    before = PythonInfo.from_exe(str(link), cache, ignore_cache=True, resolve_to_host=False, env=env)
    link.unlink()
    link.symlink_to(new)
    after = PythonInfo.from_exe(str(link), cache, ignore_cache=True, resolve_to_host=False, env=env)

    assert before is not None
    assert after is not None
    assert (before.prefix, after.prefix) == ("/opt/3.13", "/opt/3.14")


def _interpreter_with_prefix(path: Path, prefix: str) -> Path:  # pragma: posix cover
    path.write_text(
        f'#!/bin/sh\nEXECUTABLE="$0" PREFIX={prefix} exec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8"
    )
    path.chmod(0o755)
    os.utime(path, (0, 0))
    return path


def test_get_via_file_cache_other_file_system_encoding(tmp_path: Path, mocker: MockerFixture) -> None:
    cache = DiskCache(tmp_path)
    path = Path(sys.executable)
    env = dict(os.environ)
    assert isinstance(_get_via_file_cache(PythonInfo, cache, path, sys.executable, env), PythonInfo)
    store = cache.py_info(path)
    data = store.read()
    assert data is not None
    store.write({**data, "file_system_encoding": "another-encoding"})
    query = mocker.patch(
        "python_discovery._cached_py_info.run_subprocess", return_value=(None, PythonInfo()), autospec=True
    )

    assert isinstance(_get_via_file_cache(PythonInfo, cache, path, sys.executable, env), PythonInfo)

    query.assert_called_once()
    assert (store.read() or {}).get("file_system_encoding") == sys.getfilesystemencoding()


def test_get_via_file_cache_nonexistent_path(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    path = Path(tmp_path / "nonexistent")
    result = _get_via_file_cache(PythonInfo, cache, path, str(path), dict(os.environ))
    assert isinstance(result, (PythonInfo, Exception))


def test_from_exe_retry_on_first_failure(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    cache = DiskCache(tmp_path)
    error = RuntimeError("fail")
    mocker.patch(
        "python_discovery._cached_py_info.run_subprocess",
        side_effect=[(error, None), (None, PythonInfo())],
        autospec=True,
    )
    result = _get_via_file_cache(PythonInfo, cache, Path("/fake"), "/fake", dict(os.environ))
    assert isinstance(result, PythonInfo)
    assert any("retrying" in r.message for r in caplog.records)


def test_get_via_file_cache_hash_oserror(tmp_path: Path, mocker: MockerFixture) -> None:
    cache = DiskCache(tmp_path)
    _script_hash.cache_clear()
    mocker.patch(
        "python_discovery._cached_py_info.Path.read_bytes", side_effect=OSError("permission denied"), autospec=True
    )
    result = _get_via_file_cache(PythonInfo, cache, Path(sys.executable), sys.executable, dict(os.environ))
    assert isinstance(result, PythonInfo)


def test_get_via_file_cache_py_info_none(tmp_path: Path, mocker: MockerFixture) -> None:
    cache = DiskCache(tmp_path)
    mocker.patch(
        "python_discovery._cached_py_info.run_subprocess",
        return_value=(None, None),
        autospec=True,
    )
    result = _get_via_file_cache(PythonInfo, cache, Path("/fake"), "/fake", dict(os.environ))
    assert isinstance(result, RuntimeError)


def test_from_exe_too_old_python_warns(probe: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    _write_failing_probe(probe, stderr="unsupported Python version 3.5.10")
    assert PythonInfo.from_exe(sys.executable, raise_on_error=False, ignore_cache=True) is None
    record = next(iter(caplog.records))
    assert (record.levelno, record.getMessage()) == (
        logging.WARNING,
        f"{sys.executable} is Python 3.5.10, older than the minimum 3.6 python-discovery can query",
    )


def _write_failing_probe(probe: Path, stderr: str, code: int = 79) -> None:
    probe.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"with Path({str(probe.with_suffix('.log'))!r}).open('a', encoding='utf-8') as log:\n"
        "    print(sys.argv, file=log)\n"
        f"print({stderr!r}, file=sys.stderr)\n"
        f"sys.exit({code})\n",
        encoding="utf-8",
    )


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> Iterator[Path]:
    script = tmp_path / "probe.py"
    monkeypatch.setattr("python_discovery._cached_py_info._PY_INFO_SCRIPT", script)
    mocker.patch.dict("python_discovery._cached_py_info._CACHE", clear=True)
    _script_hash.cache_clear()
    try:
        yield script
    finally:
        _script_hash.cache_clear()


def test_from_exe_too_old_python_skips_retry(probe: Path) -> None:
    _write_failing_probe(probe, stderr="unsupported Python version 3.5.10")
    assert PythonInfo.from_exe(sys.executable, raise_on_error=False, ignore_cache=True) is None
    assert len(_interrogations(probe)) == 1


def _interrogations(probe: Path) -> list[str]:
    return probe.with_suffix(".log").read_text(encoding="utf-8").splitlines()


def test_from_exe_too_old_python_raises_by_default(probe: Path) -> None:
    _write_failing_probe(probe, stderr="unsupported Python version 3.5.10")
    with pytest.raises(RuntimeError, match=r"older than the minimum 3\.6 python-discovery can query"):
        PythonInfo.from_exe(sys.executable, ignore_cache=True)


def test_from_exe_too_old_python_verdict_cached(probe: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    cache = DiskCache(tmp_path / "cache")
    _write_failing_probe(probe, stderr=f"unsupported Python version 3.5.10\n{sys.executable}")
    assert PythonInfo.from_exe(sys.executable, cache, raise_on_error=False, ignore_cache=True) is None
    assert PythonInfo.from_exe(sys.executable, cache, raise_on_error=False, ignore_cache=True) is None
    assert len(_interrogations(probe)) == 1
    assert len([record for record in caplog.records if record.levelno == logging.WARNING]) == 1


def test_from_exe_too_old_python_shim_verdict_not_cached(probe: Path, tmp_path: Path) -> None:
    cache = DiskCache(tmp_path / "cache")
    _write_failing_probe(probe, stderr=f"unsupported Python version 3.5.10\n{tmp_path / 'missing-python'}")

    assert PythonInfo.from_exe(sys.executable, cache, raise_on_error=False, ignore_cache=True) is None
    assert PythonInfo.from_exe(sys.executable, cache, raise_on_error=False, ignore_cache=True) is None
    assert len(_interrogations(probe)) == 2


@pytest.mark.parametrize("ignore_cache", [pytest.param(False, id="memory"), pytest.param(True, id="disk")])
def test_from_exe_shim_result_changes_with_directory(
    probe: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignore_cache: bool
) -> None:
    probe.write_text(
        "from runpy import run_path\nimport sys\nfrom pathlib import Path\n"
        "sys.executable = str(Path.cwd() / 'python')\n"
        "sys.prefix = (Path.cwd() / '.python-version').read_text(encoding='utf-8').strip()\n"
        f"run_path({str(_PY_INFO_SCRIPT)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / ".python-version").write_text(str(first), encoding="utf-8")
    (second / ".python-version").write_text(str(second), encoding="utf-8")
    cache = DiskCache(tmp_path / "cache")

    monkeypatch.chdir(first)
    earlier = PythonInfo.from_exe(sys.executable, cache, ignore_cache=ignore_cache, resolve_to_host=False)
    monkeypatch.chdir(second)
    later = PythonInfo.from_exe(sys.executable, cache, ignore_cache=ignore_cache, resolve_to_host=False)

    assert earlier is not None
    assert later is not None
    assert (earlier.prefix, later.prefix) == (str(first), str(second))


def test_from_exe_marker_without_version(probe: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    _write_failing_probe(probe, stderr="unsupported Python version ")
    assert PythonInfo.from_exe(sys.executable, raise_on_error=False, ignore_cache=True) is None
    record = next(iter(caplog.records))
    assert record.getMessage() == (
        f"{sys.executable} is Python unknown, older than the minimum 3.6 python-discovery can query"
    )


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        pytest.param("SyntaxError: invalid syntax", 1, id="syntax-error"),
        pytest.param("unsupported Python version 3.5.10", 1, id="marker-wrong-exit-code"),
        pytest.param("something crashed", 79, id="exit-code-without-marker"),
    ],
)
def test_from_exe_query_failure_retries(probe: Path, caplog: pytest.LogCaptureFixture, stderr: str, code: int) -> None:
    caplog.set_level(logging.INFO)
    _write_failing_probe(probe, stderr=stderr, code=code)
    assert PythonInfo.from_exe(sys.executable, raise_on_error=False, ignore_cache=True) is None
    assert not [record for record in caplog.records if record.levelno == logging.WARNING]
    assert any("failed to query" in record.getMessage() for record in caplog.records)
    assert len(_interrogations(probe)) == 2


def test_from_exe_cache_entry_with_bad_content(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    path = Path(sys.executable)
    env = dict(os.environ)
    result = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)
    assert isinstance(result, PythonInfo)

    store = cache.py_info(path)
    data = store.read()
    assert data is not None
    data["content"] = "garbage"
    store.write(data)

    required = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)
    assert isinstance(required, PythonInfo)
    assert isinstance(store.read(), dict)


@pytest.mark.parametrize(
    ("folder", "suffix"),
    [
        pytest.param(".", ".json", id="entry"),
        pytest.param("locks-v2" if os.name == "posix" else ".", ".lock", id="lock"),
    ],
)
def test_from_exe_recovers_unusable_cache_path(tmp_path: Path, folder: str, suffix: str) -> None:
    cache = DiskCache(tmp_path)
    expected = PythonInfo.from_exe(sys.executable, cache, ignore_cache=True, resolve_to_host=False)
    assert expected is not None
    entry = next(tmp_path.rglob("*.json"))
    blocked = entry.parent / folder / f"{entry.stem}{suffix}"
    blocked.unlink(missing_ok=True)
    blocked.mkdir()

    result = PythonInfo.from_exe(sys.executable, cache, ignore_cache=True, resolve_to_host=False)
    assert result is not None
    assert result.version_info == expected.version_info


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_from_exe_does_not_lock_through_linked_folder(tmp_path: Path) -> None:  # pragma: posix cover
    (target := tmp_path / "target").mkdir()
    (folder := tmp_path / "cache" / "py_info" / "4").mkdir(parents=True)
    (folder / "locks-v2").symlink_to(target, target_is_directory=True)

    result = PythonInfo.from_exe(
        sys.executable, DiskCache(tmp_path / "cache"), ignore_cache=True, resolve_to_host=False
    )

    assert result is not None
    assert not list(target.iterdir())


_LAUNCHER: Final[str] = r"C:\Program Files\Python Launcher\py.exe"
_ARGS: Final[str] = '-3.11 --config "settings folder\\python.json"'
_SELECTED: Final[str] = r"C:\Python311\python.exe"


@pytest.fixture
def popen(mocker: MockerFixture) -> MockType:
    start, end = "a" * 32, "b" * 32
    mocker.patch("python_discovery._cached_py_info.gen_cookie", side_effect=[start, end], autospec=True)
    info = PythonInfo()
    info.executable = _SELECTED
    process = _mock_process(mocker, f"{start[::-1]}{info.to_json()}{end[::-1]}", "", 0)
    return mocker.patch("python_discovery._cached_py_info.Popen", return_value=process, autospec=True)


def test_executable_args_precede_query_script(popen: MockType) -> None:
    run_subprocess(PythonInfo, _LAUNCHER, dict(os.environ), _ARGS)

    cmd = popen.call_args.args[0]
    assert cmd.startswith(f"{list2cmdline([_LAUNCHER])} {_ARGS} ")
    assert cmd.endswith(f" {'a' * 32} {'b' * 32} {sys.getfilesystemencoding()}")


@pytest.mark.usefixtures("popen")
def test_executable_args_report_the_selected_interpreter() -> None:
    failure, result = run_subprocess(PythonInfo, _LAUNCHER, dict(os.environ), _ARGS)

    assert failure is None
    assert result is not None
    assert result.executable == _SELECTED


def test_executable_args_disk_entry_not_reused_without_args(tmp_path: Path, mocker: MockerFixture) -> None:
    with_args, without_args = PythonInfo(), PythonInfo()
    with_args.executable = "selected"
    query = mocker.patch(
        "python_discovery._cached_py_info.run_subprocess",
        side_effect=[(None, with_args), (None, without_args)],
        autospec=True,
    )
    cache, path, env = DiskCache(tmp_path), Path(sys.executable), dict(os.environ)
    _get_via_file_cache(PythonInfo, cache, path, sys.executable, env, executable_args=_ARGS)

    result = _get_via_file_cache(PythonInfo, cache, path, sys.executable, env)

    assert result is without_args
    assert query.call_count == 2


def test_executable_args_memory_cache_keyed_by_args(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch.dict("python_discovery._cached_py_info._CACHE", clear=True)
    first, second = PythonInfo(), PythonInfo()
    query = mocker.patch(
        "python_discovery._cached_py_info._get_via_file_cache", side_effect=[first, second], autospec=True
    )
    cache, env = DiskCache(tmp_path), dict(os.environ)

    results = [
        _get_from_cache(PythonInfo, cache, sys.executable, env, ignore_cache=False, executable_args=args)
        for args in ("-3.11", "-3.12", "-3.11")
    ]

    assert results == [first, second, first]
    assert query.call_count == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, 15.0, id="default"),
        pytest.param("30", 30.0, id="seconds"),
        pytest.param(" 0.5 ", 0.5, id="padded-fraction"),
        pytest.param("inf", None, id="inf"),
        pytest.param("1e30", None, id="beyond-platform-wait"),
        pytest.param("2147483.647", 2147483.647, id="wait-limit"),
        pytest.param("2147483.648", None, id="above-wait-limit"),
    ],
)
def test_from_exe_query_timeout(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture, raw: str | None, expected: float | None
) -> None:
    collect = mocker.patch(
        "python_discovery._cached_py_info._collect_query_output", side_effect=_collect_query_output, autospec=True
    )
    env = {key: value for key, value in {**os.environ, "PY_DISCOVERY_TIMEOUT": raw}.items() if value is not None}
    result = PythonInfo.from_exe(sys.executable, env=env, ignore_cache=True, resolve_to_host=False)
    assert result is not None
    assert result.version_info == sys.version_info
    assert collect.call_args_list[0].args[1] == expected
    assert not caplog.records


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("", id="empty"),
        pytest.param("abc", id="words"),
        pytest.param("0x10", id="hex"),
        pytest.param("nan", id="nan"),
        pytest.param("0", id="zero"),
        pytest.param("-1", id="negative"),
        pytest.param("-inf", id="negative-inf"),
        pytest.param("1e-999", id="underflow"),
    ],
)
def test_from_exe_invalid_timeout_warns_once(mocker: MockerFixture, caplog: pytest.LogCaptureFixture, raw: str) -> None:
    collect = mocker.patch(
        "python_discovery._cached_py_info._collect_query_output", side_effect=_collect_query_output, autospec=True
    )
    env = {**os.environ, "PY_DISCOVERY_TIMEOUT": raw}
    for _ in range(2):
        result = PythonInfo.from_exe(sys.executable, env=env, ignore_cache=True, resolve_to_host=False)
        assert result is not None
        assert result.version_info == sys.version_info
    assert [call.args[1] for call in collect.call_args_list] == [15.0] * 2
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.WARNING, f"ignoring PY_DISCOVERY_TIMEOUT={raw!r}, not a positive number of seconds; using 15.0")
    ]


def test_from_exe_timeout_warning_cache_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    for index in range(129):
        result = PythonInfo.from_exe(
            sys.executable,
            env={**os.environ, "PY_DISCOVERY_TIMEOUT": f"invalid-timeout-{index}"},
            ignore_cache=True,
            resolve_to_host=False,
        )
        assert result is not None
        assert result.version_info == sys.version_info
    caplog.clear()
    result = PythonInfo.from_exe(
        sys.executable,
        env={**os.environ, "PY_DISCOVERY_TIMEOUT": "invalid-timeout-128"},
        ignore_cache=True,
        resolve_to_host=False,
    )
    assert result is not None
    assert result.version_info == sys.version_info
    result = PythonInfo.from_exe(
        sys.executable,
        env={**os.environ, "PY_DISCOVERY_TIMEOUT": "invalid-timeout-0"},
        ignore_cache=True,
        resolve_to_host=False,
    )
    assert result is not None
    assert result.version_info == sys.version_info
    assert [record.getMessage() for record in caplog.records] == [
        "ignoring PY_DISCOVERY_TIMEOUT='invalid-timeout-0', not a positive number of seconds; using 15.0"
    ]


def test_from_exe_timeout_with_inherited_pipes(probe: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    probe.write_text(_INHERIT_QUERY_PIPES, encoding="utf-8")

    started = monotonic()
    result = PythonInfo.from_exe(
        sys.executable,
        env={**os.environ, "PY_DISCOVERY_TIMEOUT": "0.1"},
        ignore_cache=True,
        raise_on_error=False,
        resolve_to_host=False,
    )

    assert result is None
    assert monotonic() - started < 2.5
    assert [record.getMessage() for record in caplog.records] == [
        f"failed to query {sys.executable} with code -1 err: 'timed out'"
    ]


@pytest.mark.parametrize("ignore_cache", [pytest.param(False, id="memory"), pytest.param(True, id="disk")])
def test_from_exe_relative_path_follows_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignore_cache: bool
) -> None:
    rel_exe = Path("venv/Scripts/python.exe" if sys.platform == "win32" else "venv/bin/python")
    first, second = tmp_path / "first", tmp_path / "second"
    check_call([sys.executable, "-m", "venv", "--without-pip", str(first / "venv"), str(second / "venv")])
    if sys.platform == "win32":  # pragma: win32 cover
        mtime = (first / rel_exe).stat().st_mtime
        os.utime(second / rel_exe, (mtime, mtime))
    cache = DiskCache(tmp_path / "cache")

    monkeypatch.chdir(first)
    earlier = PythonInfo.from_exe(str(rel_exe), cache, ignore_cache=ignore_cache, resolve_to_host=False)
    monkeypatch.chdir(second)
    later = PythonInfo.from_exe(str(rel_exe), cache, ignore_cache=ignore_cache, resolve_to_host=False)

    assert earlier is not None
    assert later is not None
    assert (earlier.prefix, earlier.executable, later.prefix, later.executable) == (
        str(first / "venv"),
        str(rel_exe),
        str(second / "venv"),
        str(rel_exe),
    )


def test_from_exe_leaves_cached_executable_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PythonInfo, "_current", None)
    current = PythonInfo.current()
    exe_path = Path(sys.executable)
    dotted = f"{exe_path.parent}{os.sep}.{os.sep}{exe_path.name}"

    via_dot = PythonInfo.from_exe(dotted, resolve_to_host=False)
    monkeypatch.chdir(exe_path.parent)
    via_rel = PythonInfo.from_exe(exe_path.name, resolve_to_host=False)

    assert via_dot is not None
    assert via_rel is not None
    assert (current.executable, via_dot.executable, via_rel.executable) == (sys.executable, dotted, exe_path.name)
