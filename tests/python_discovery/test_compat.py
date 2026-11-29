from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from python_discovery._compat import fs_is_case_sensitive

if TYPE_CHECKING:
    from collections.abc import Generator

    from pytest_mock import MockerFixture


@pytest.fixture
def _fresh_case_sensitivity_probe() -> Generator[None]:
    fs_is_case_sensitive.cache_clear()
    yield
    fs_is_case_sensitive.cache_clear()


@pytest.mark.usefixtures("_fresh_case_sensitivity_probe")
def test_fs_is_case_sensitive_probes_only_inside_private_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    shared = tmp_path / "ShaRed"
    shared.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(shared))
    exists = mocker.spy(Path, "exists")

    fs_is_case_sensitive()

    exists.assert_called_once()
    probed = exists.call_args.args[0]
    assert probed.name == "tmp"
    assert probed.parent.parent == shared
