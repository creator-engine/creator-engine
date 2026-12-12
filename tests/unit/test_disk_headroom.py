"""Unit tests for ce4_core.disk_headroom (F-1.2).

that refuses to start the baseline-diff suite when free space is low.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from ce4_core import disk_headroom as dh




# ---------------------------------------------------------------------------
# disk_headroom module — unit tests
# ---------------------------------------------------------------------------


class TestFreeGb:
    """Tests for disk_headroom.free_gb using a statvfs mock."""

    def _make_stat(self, *, f_bavail: int, f_frsize: int) -> object:
        """Build a minimal os.stat_result-like object."""

        class _StatVFS:
            pass

        s = _StatVFS()
        s.f_bavail = f_bavail
        s.f_frsize = f_frsize
        return s

    def test_returns_gib(self, tmp_path: Path) -> None:
        # 32 GiB free: 32 * 1024**3 bytes in blocks of 4096
        gib_32 = 32 * (1024 ** 3)
        block_size = 4096
        blocks = gib_32 // block_size
        with patch("os.statvfs", return_value=self._make_stat(f_bavail=blocks, f_frsize=block_size)):
            result = dh.free_gb(tmp_path)
        assert abs(result - 32.0) < 0.01

    def test_zero_free(self, tmp_path: Path) -> None:
        with patch("os.statvfs", return_value=self._make_stat(f_bavail=0, f_frsize=4096)):
            result = dh.free_gb(tmp_path)
        assert result == 0.0


class TestEffectiveMinFreeGb:
    def test_default(self, monkeypatch) -> None:
        monkeypatch.delenv(dh.MIN_FREE_GB_ENV, raising=False)
        assert dh.effective_min_free_gb() == dh.DEFAULT_MIN_FREE_GB

    def test_override_via_env(self, monkeypatch) -> None:
        monkeypatch.setenv(dh.MIN_FREE_GB_ENV, "15.5")
        assert dh.effective_min_free_gb() == pytest.approx(15.5)

    def test_invalid_env_raises(self, monkeypatch) -> None:
        monkeypatch.setenv(dh.MIN_FREE_GB_ENV, "not-a-number")
        with pytest.raises(RuntimeError, match=dh.MIN_FREE_GB_ENV):
            dh.effective_min_free_gb()

    def test_zero_env_raises(self, monkeypatch) -> None:
        monkeypatch.setenv(dh.MIN_FREE_GB_ENV, "0")
        with pytest.raises(RuntimeError, match=dh.MIN_FREE_GB_ENV):
            dh.effective_min_free_gb()

    def test_negative_env_raises(self, monkeypatch) -> None:
        monkeypatch.setenv(dh.MIN_FREE_GB_ENV, "-5")
        with pytest.raises(RuntimeError, match=dh.MIN_FREE_GB_ENV):
            dh.effective_min_free_gb()

    def test_empty_env_uses_default(self, monkeypatch) -> None:
        monkeypatch.setenv(dh.MIN_FREE_GB_ENV, "")
        assert dh.effective_min_free_gb() == dh.DEFAULT_MIN_FREE_GB


class TestCheckHeadroom:
    """Tests for disk_headroom.check_headroom using a statvfs seam."""

    def _patch_free_gb(self, measured_gb: float):
        return patch.object(dh, "free_gb", return_value=measured_gb)

    def test_passes_when_above_threshold(self, tmp_path: Path) -> None:
        with self._patch_free_gb(50.0):
            result = dh.check_headroom(tmp_path, min_free_gb=30.0)
        assert result == pytest.approx(50.0)

    def test_passes_at_exact_threshold(self, tmp_path: Path) -> None:
        with self._patch_free_gb(30.0):
            result = dh.check_headroom(tmp_path, min_free_gb=30.0)
        assert result == pytest.approx(30.0)

    def test_raises_when_below_threshold(self, tmp_path: Path) -> None:
        with self._patch_free_gb(10.0):
            with pytest.raises(dh.DiskHeadroomError) as exc_info:
                dh.check_headroom(tmp_path, min_free_gb=30.0)
        err = exc_info.value
        assert err.free_gb == pytest.approx(10.0)
        assert err.min_free_gb == pytest.approx(30.0)
        assert "disk_headroom" in str(err)
        assert "10.0 GiB free" in str(err)
        assert "30.0 GiB required" in str(err)
        assert dh.MIN_FREE_GB_ENV in str(err)

    def test_names_module_in_error_message(self, tmp_path: Path) -> None:
        """Error message must name 'disk_headroom' for operator visibility."""
        with self._patch_free_gb(0.5):
            with pytest.raises(dh.DiskHeadroomError, match="disk_headroom"):
                dh.check_headroom(tmp_path, min_free_gb=30.0)

    def test_uses_env_threshold_when_min_free_gb_is_none(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv(dh.MIN_FREE_GB_ENV, "20")
        with self._patch_free_gb(25.0):
            result = dh.check_headroom(tmp_path)
        assert result == pytest.approx(25.0)

    def test_uses_default_threshold_when_no_arg_no_env(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv(dh.MIN_FREE_GB_ENV, raising=False)
        with self._patch_free_gb(dh.DEFAULT_MIN_FREE_GB - 1.0):
            with pytest.raises(dh.DiskHeadroomError):
                dh.check_headroom(tmp_path)

    def test_zero_free_raises(self, tmp_path: Path) -> None:
        with self._patch_free_gb(0.0):
            with pytest.raises(dh.DiskHeadroomError):
                dh.check_headroom(tmp_path, min_free_gb=1.0)


