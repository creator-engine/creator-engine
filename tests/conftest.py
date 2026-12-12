"""Lean pytest configuration for CE4 security, broker, and engine suites."""

from __future__ import annotations

from collections.abc import Generator
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
EGRESS_BROKER_ROOT = REPO_ROOT / "tools" / "egress-broker"
MINT_BROKER_ROOT = REPO_ROOT / "tools" / "mint-broker"
HOST_OPS_BROKER_ROOT = REPO_ROOT / "tools" / "host-ops-broker"

for _root in (REPO_ROOT, EGRESS_BROKER_ROOT, MINT_BROKER_ROOT, HOST_OPS_BROKER_ROOT):
    _root_str = str(_root)
    if _root_str not in sys.path:
        sys.path.insert(0, _root_str)


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def unix_socket_tmp_path() -> Generator[Path, None, None]:
    """Provide a short, private 0700 AF_UNIX endpoint root for one test."""
    root = Path(tempfile.mkdtemp(prefix="ce4-unix-", dir=tempfile.gettempdir()))
    try:
        root_stat = os.lstat(root)
        if (
            stat.S_ISLNK(root_stat.st_mode)
            or not stat.S_ISDIR(root_stat.st_mode)
            or root_stat.st_uid != os.getuid()
            or stat.S_IMODE(root_stat.st_mode) != 0o700
        ):
            raise RuntimeError("refusing unsafe AF_UNIX temporary directory")
        yield root
    finally:
        try:
            root_stat = os.lstat(root)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(root_stat.st_mode):
                root.unlink()
            elif stat.S_ISDIR(root_stat.st_mode):
                shutil.rmtree(root)
            else:
                root.unlink()
