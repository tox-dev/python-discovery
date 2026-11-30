from __future__ import annotations

import tempfile
from typing import TYPE_CHECKING

import pytest

from python_discovery._compat import fs_is_case_sensitive

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from pytest_mock import MockerFixture


@pytest.fixture
def _fresh_case_sensitivity_probe() -> Generator[None]:
    fs_is_case_sensitive.cache_clear()
    yield
    fs_is_case_sensitive.cache_clear()


@pytest.mark.usefixtures("_fresh_case_sensitivity_probe")
def test_fs_is_case_sensitive_ignores_lower_cased_twin_in_shared_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    (case_probe := tmp_path / "CaSe").touch()
    expected = not case_probe.with_name("case").exists()
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "tmpabcdef").touch()
    monkeypatch.setattr(tempfile, "tempdir", str(shared))
    mocker.patch("tempfile._get_candidate_names", autospec=True, return_value=iter(["AbCdEf", "GhIjKl"]))

    assert fs_is_case_sensitive() is expected
