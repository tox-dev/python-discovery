from __future__ import annotations

import json
import os
import stat
import sys
from os import fsdecode
from pathlib import Path
from threading import Event, Thread
from typing import TYPE_CHECKING, Final

import pytest
from filelock import FileLock, Timeout

from python_discovery import get_interpreter
from python_discovery._cache import DiskCache, DiskContentStore, NoOpCache, NoOpContentStore

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def test_disk_content_store_read_valid_json(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    data = {"key": "value"}
    store.write(data)
    assert store.read() == data


def test_disk_content_store_read_invalid_json(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "test.json").write_text("not json", encoding="utf-8")
    assert store.read() is None
    assert not (tmp_path / "test.json").exists()


def test_disk_content_store_read_missing_file(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    assert store.read() is None


def test_disk_content_store_reads_near_limit_escaped_json(tmp_path: Path) -> None:
    content = {"padding": "😀" * ((1 << 20) - 4_096)}
    store = DiskContentStore(tmp_path, "test")
    store.write(content)
    assert store.read() == content


def test_disk_content_store_discards_oversized_entry(tmp_path: Path) -> None:
    entry = tmp_path / "test.json"
    entry.write_text(json.dumps({"padding": "x" * (16 << 20)}), encoding="utf-8")
    store = DiskContentStore(tmp_path, "test")
    assert store.read() is None
    assert not entry.exists()


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(json.dumps("x" * 398), id="flat"),
        pytest.param("[" * 200 + "]" * 200, id="nested"),
    ],
)
def test_disk_content_store_write_size_tracks_input(tmp_path: Path, source: str) -> None:
    content = {"padding": json.loads(source)}
    DiskContentStore(tmp_path, "test").write(content)
    assert (tmp_path / "test.json").stat().st_size < 2 * len(json.dumps(content))


_DEEP_JSON_DEPTH: Final[int] = 2_000 if sys.version_info >= (3, 15) else 900


def test_disk_content_store_write_deep_json(tmp_path: Path) -> None:
    DiskContentStore(tmp_path, "test").write({"padding": json.loads("[" * _DEEP_JSON_DEPTH + "]" * _DEEP_JSON_DEPTH)})
    assert (tmp_path / "test.json").stat().st_size < 10_000


def test_disk_content_store_remove(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    store.write({"key": "value"})
    assert store.exists()
    store.remove()
    assert not store.exists()


def test_disk_content_store_remove_missing_file(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    store.remove()
    assert not store.exists()


def test_disk_content_store_locked(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    with store.locked():
        store.write({"key": "value"})
    assert store.read() == {"key": "value"}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX lock permissions")
@pytest.mark.parametrize(
    ("folder_mode", "umask", "lock_folder_mode", "lock_mode"),
    [
        pytest.param(0o755, 0o022, 0o700, 0o600, id="private"),
        pytest.param(0o770, 0o002, 0o770, 0o660, id="group-shared"),
    ],
)
def test_disk_content_store_lock_permissions(
    tmp_path: Path, folder_mode: int, umask: int, lock_folder_mode: int, lock_mode: int
) -> None:  # pragma: posix cover
    tmp_path.chmod(folder_mode)
    previous = os.umask(umask)
    try:
        with DiskContentStore(tmp_path, "test").locked():
            pass
    finally:
        os.umask(previous)
    assert (
        stat.S_IMODE((tmp_path / "locks-v2").stat().st_mode),
        stat.S_IMODE((tmp_path / "locks-v2" / "test.lock").stat().st_mode),
    ) == (lock_folder_mode, lock_mode)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
@pytest.mark.parametrize(
    ("owner_offset", "mode"),
    [pytest.param(1, 0o700, id="foreign-owner"), pytest.param(0, 0o770, id="group-writable")],
)
def test_disk_content_store_rejects_untrusted_lock_folder(
    tmp_path: Path, mocker: MockerFixture, owner_offset: int, mode: int
) -> None:  # pragma: posix cover
    (lock_folder := tmp_path / "locks-v2").mkdir()
    lock_folder.chmod(mode)
    status = list(lock_folder.stat())
    status[4] = os.geteuid() + owner_offset
    mocker.patch.object(Path, "lstat", return_value=os.stat_result(status), autospec=True)
    with pytest.raises(PermissionError, match="untrusted lock directory"), DiskContentStore(tmp_path, "test").locked():
        pass  # pragma: no cover, the lock folder is rejected first
    assert not list(lock_folder.iterdir())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
@pytest.mark.parametrize("folder_mode", [pytest.param(0o755, id="private"), pytest.param(0o770, id="group-shared")])
def test_disk_content_store_does_not_follow_lock_folder_link(
    tmp_path: Path, folder_mode: int
) -> None:  # pragma: posix cover
    (folder := tmp_path / "cache").mkdir()
    folder.chmod(folder_mode)
    (target := tmp_path / "target").mkdir()
    (folder / "locks-v2").symlink_to(target, target_is_directory=True)
    with pytest.raises(PermissionError, match="untrusted lock directory"), DiskContentStore(folder, "test").locked():
        pass  # pragma: no cover, the lock folder is rejected first
    assert not list(target.iterdir())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX lock migration")
def test_disk_content_store_ignores_legacy_lock(tmp_path: Path) -> None:  # pragma: posix cover
    entered = Event()
    store = DiskContentStore(tmp_path, "test")

    def acquire() -> None:
        with store.locked():
            entered.set()

    thread = Thread(target=acquire)
    with FileLock(str(tmp_path / "test.lock")):
        thread.start()
        acquired = entered.wait(3)
    thread.join(timeout=3)
    assert acquired


def test_disk_content_store_locks_legacy_path_without_posix(tmp_path: Path, mocker: MockerFixture) -> None:
    mocker.patch("python_discovery._cache.os", autospec=True).name = "nt"
    with DiskContentStore(tmp_path, "test").locked(), pytest.raises(Timeout):
        FileLock(str(tmp_path / "test.lock")).acquire(timeout=0)
    assert not (tmp_path / "locks-v2").exists()


def test_disk_content_store_exists(tmp_path: Path) -> None:
    store = DiskContentStore(tmp_path, "test")
    assert store.exists() is False
    store.write({"key": "value"})
    assert store.exists() is True


def test_disk_cache_py_info(tmp_path: Path) -> None:
    store = DiskCache(tmp_path).py_info(Path("/some/path"))
    assert isinstance(store, DiskContentStore)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable symlink")
@pytest.mark.parametrize(
    "directory_name",
    [
        pytest.param(b"interpreter-\xc3\xbf", id="utf8"),
        pytest.param(
            b"interpreter-\xff",
            id="undecodable",
            marks=pytest.mark.skipif(sys.platform == "darwin", reason="APFS requires UTF-8 filenames"),
        ),
    ],
)
def test_disk_cache_interpreter_path_encoding(tmp_path: Path, directory_name: bytes) -> None:  # pragma: posix cover
    directory = tmp_path / fsdecode(directory_name)
    directory.mkdir()
    executable = directory / "python3"
    executable.symlink_to(sys.executable)

    info = get_interpreter(str(executable), cache=DiskCache(tmp_path / "cache"))

    assert info is not None
    assert info.executable == str(executable)


def test_disk_cache_py_info_clear(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    store = cache.py_info(Path("/some/path"))
    store.write({"key": "value"})
    assert store.exists()
    cache.py_info_clear()
    assert not store.exists()


def test_disk_cache_py_info_clear_empty(tmp_path: Path) -> None:
    DiskCache(tmp_path).py_info_clear()
    assert list(tmp_path.rglob("*.json")) == []


def test_disk_cache_py_info_clear_skips_non_json(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    py_info_dir = tmp_path / "py_info" / "4"
    py_info_dir.mkdir(parents=True)
    (py_info_dir / "test.json").write_text("{}", encoding="utf-8")
    (py_info_dir / "notjson.txt").touch()
    cache.py_info_clear()
    remaining = [entry.name for entry in py_info_dir.iterdir()]
    assert "notjson.txt" in remaining
    assert "test.json" not in remaining


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
@pytest.mark.parametrize("unsafe", [pytest.param("", id="root"), pytest.param("py_info/4", id="entry-dir")])
def test_disk_cache_skips_writable_directory(tmp_path: Path, unsafe: str) -> None:  # pragma: posix cover
    folder = tmp_path / unsafe
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o777)
    assert isinstance(DiskCache(tmp_path).py_info(Path("/some/path")), NoOpContentStore)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
@pytest.mark.parametrize(
    ("umask", "mode"),
    [
        pytest.param(0o002, 0o755, id="group-writable"),
        pytest.param(0o000, 0o755, id="world-writable"),
        pytest.param(0o077, 0o700, id="private"),
    ],
)
def test_disk_cache_trusts_directories_it_creates(tmp_path: Path, umask: int, mode: int) -> None:  # pragma: posix cover
    root = tmp_path / "parent" / "cache"
    previous = os.umask(umask)
    try:
        store = DiskCache(root).py_info(Path("/some/path"))
    finally:
        os.umask(previous)
    assert isinstance(store, DiskContentStore)
    folders = [root.parent, root, root / "py_info", root / "py_info" / "4"]
    assert [stat.S_IMODE(folder.stat().st_mode) for folder in folders] == [mode] * len(folders)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_skips_linked_directory(tmp_path: Path) -> None:  # pragma: posix cover
    target = tmp_path / "target"
    target.mkdir()
    (tmp_path / "py_info").symlink_to(target, target_is_directory=True)
    assert isinstance(DiskCache(tmp_path).py_info(Path("/some/path")), NoOpContentStore)
    assert not (target / "4").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_skips_writable_ancestor(tmp_path: Path) -> None:  # pragma: posix cover
    ancestor = tmp_path / "shared"
    ancestor.mkdir()
    ancestor.chmod(0o777)
    assert isinstance(DiskCache(ancestor / "cache").py_info(Path("/some/path")), NoOpContentStore)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_skips_file_as_root(tmp_path: Path) -> None:  # pragma: posix cover
    root = tmp_path / "file"
    root.touch()
    assert isinstance(DiskCache(root).py_info(Path("/some/path")), NoOpContentStore)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_skips_uncreatable_directory(tmp_path: Path, mocker: MockerFixture) -> None:  # pragma: posix cover
    mocker.patch.object(Path, "mkdir", side_effect=PermissionError, autospec=True)
    assert isinstance(DiskCache(tmp_path / "cache").py_info(Path("/some/path")), NoOpContentStore)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_skips_foreign_directory(tmp_path: Path, mocker: MockerFixture) -> None:  # pragma: posix cover
    status = list(tmp_path.stat())
    status[4] = os.geteuid() + 1
    mocker.patch.object(Path, "lstat", return_value=os.stat_result(status), autospec=True)
    assert isinstance(DiskCache(tmp_path).py_info(Path("/some/path")), NoOpContentStore)


def test_disk_cache_works_without_posix_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "geteuid", raising=False)
    assert isinstance(DiskCache(tmp_path).py_info(Path("/some/path")), DiskContentStore)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_keeps_validated_relative_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # pragma: posix cover
    safe = tmp_path / "safe"
    unsafe = tmp_path / "unsafe"
    safe.mkdir()
    unsafe.mkdir()
    unsafe.chmod(0o777)
    monkeypatch.chdir(safe)
    store = DiskCache(Path("cache")).py_info(Path("/some/path"))
    monkeypatch.chdir(unsafe)
    store.write({"key": "value"})
    assert (len(list(safe.rglob("*.json"))), list(unsafe.rglob("*.json"))) == (1, [])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
def test_disk_cache_clear_skips_writable_directory(tmp_path: Path) -> None:  # pragma: posix cover
    folder = tmp_path / "py_info" / "4"
    folder.mkdir(parents=True)
    entry = folder / "entry.json"
    entry.write_text("{}", encoding="utf-8")
    tmp_path.chmod(0o777)
    DiskCache(tmp_path).py_info_clear()
    assert entry.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_disk_cache_clear_does_not_follow_linked_directory(tmp_path: Path) -> None:  # pragma: posix cover
    target = tmp_path / "target" / "4"
    target.mkdir(parents=True)
    entry = target / "credentials.json"
    entry.write_text("{}", encoding="utf-8")
    (tmp_path / "py_info").symlink_to(target.parent, target_is_directory=True)
    DiskCache(tmp_path).py_info_clear()
    assert entry.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership and modes")
@pytest.mark.parametrize(
    ("owner_offset", "mode"),
    [pytest.param(1, 0o600, id="foreign-owner"), pytest.param(0, 0o660, id="group-writable")],
)
def test_disk_content_store_rejects_untrusted_entry(
    tmp_path: Path, mocker: MockerFixture, owner_offset: int, mode: int
) -> None:  # pragma: posix cover
    store = DiskContentStore(tmp_path, "entry")
    store.write({"key": "value"})
    status = list((tmp_path / "entry.json").stat())
    status[0], status[4] = stat.S_IFREG | mode, os.geteuid() + owner_offset
    mocker.patch("python_discovery._cache.os.fstat", return_value=os.stat_result(status), autospec=True)
    assert store.read() is None
    assert not store.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_disk_content_store_does_not_follow_entry_link(tmp_path: Path) -> None:  # pragma: posix cover
    target = tmp_path / "target.json"
    target.write_text('{"key": "target"}', encoding="utf-8")
    (tmp_path / "entry.json").symlink_to(target)
    store = DiskContentStore(tmp_path, "entry")
    assert store.read() is None


def test_disk_content_store_discards_device_entry(tmp_path: Path, mocker: MockerFixture) -> None:
    store = DiskContentStore(tmp_path, "entry")
    store.write({"key": "value"})
    status = list((tmp_path / "entry.json").stat())
    status[stat.ST_MODE] = stat.S_IFCHR
    mocker.patch.object(os, "fstat", return_value=os.stat_result(status), autospec=True)

    assert (store.read(), store.exists()) == (None, False)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFOs")
def test_disk_content_store_skips_fifo(tmp_path: Path) -> None:  # pragma: posix cover
    os.mkfifo(tmp_path / "entry.json")
    store = DiskContentStore(tmp_path, "entry")
    assert store.read() is None
    assert not store.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_disk_content_store_write_replaces_entry_link(tmp_path: Path) -> None:  # pragma: posix cover
    target = tmp_path / "target.json"
    target.write_text('{"key": "target"}', encoding="utf-8")
    (tmp_path / "entry.json").symlink_to(target)
    store = DiskContentStore(tmp_path, "entry")
    store.write({"key": "value"})
    assert (target.read_text(encoding="utf-8"), store.read()) == ('{"key": "target"}', {"key": "value"})


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_disk_content_store_write_is_private_with_lax_umask(tmp_path: Path) -> None:  # pragma: posix cover
    previous = os.umask(0)
    try:
        DiskContentStore(tmp_path, "entry").write({"key": "value"})
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / "entry.json").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("python_discovery._cache.NamedTemporaryFile", id="create"),
        pytest.param("pathlib.Path.replace", id="replace"),
    ],
)
def test_disk_content_store_write_skips_io_failure(tmp_path: Path, mocker: MockerFixture, target: str) -> None:
    mocker.patch(target, side_effect=PermissionError, autospec=True)
    DiskContentStore(tmp_path, "entry").write({"key": "value"})
    assert list(tmp_path.iterdir()) == []


def test_noop_content_store_exists() -> None:
    assert NoOpContentStore().exists() is False


def test_noop_content_store_read() -> None:
    assert NoOpContentStore().read() is None


def test_noop_content_store_write() -> None:
    store = NoOpContentStore()
    store.write({"key": "value"})
    assert store.read() is None


def test_noop_content_store_remove() -> None:
    store = NoOpContentStore()
    store.remove()
    assert not store.exists()


def test_noop_content_store_locked() -> None:
    store = NoOpContentStore()
    with store.locked():
        store.write({"key": "value"})
    assert store.read() is None


def test_noop_cache_py_info() -> None:
    store = NoOpCache().py_info(Path("/some/path"))
    assert isinstance(store, NoOpContentStore)


def test_noop_cache_py_info_clear() -> None:
    cache = NoOpCache()
    cache.py_info_clear()
    assert cache.py_info(Path("/some/path")).read() is None
