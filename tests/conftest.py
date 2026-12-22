"""Keep every test away from the live interstat, T3 and beads state.

Isolate HOME and interstat state directories at import time so any module-level
defaults evaluated while pytest imports test modules never point at the real
user HOME or live ~/.claude/interstat state.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

import pytest

_UNSET_ENV_VARS = ("BEADS_DIR", "CLAVAIN_BEAD_ID", "CLAVAIN_PHASE", "T3CODE_THREAD_ID")

_SESSION_ROOT = Path(tempfile.mkdtemp(prefix="interstat-pytest-"))
atexit.register(shutil.rmtree, _SESSION_ROOT, True)

_SESSION_HOME = _SESSION_ROOT / "home"
_SESSION_DATA = _SESSION_ROOT / "data"
_SESSION_CACHE = _SESSION_DATA / "cache"
_SESSION_TMP = _SESSION_ROOT / "tmp"
for _d in (_SESSION_HOME, _SESSION_DATA, _SESSION_CACHE, _SESSION_TMP):
    _d.mkdir(parents=True, exist_ok=True)

os.environ["HOME"] = str(_SESSION_HOME)
os.environ["INTERSTAT_DATA_DIR"] = str(_SESSION_DATA)
os.environ["INTERSTAT_CACHE_DIR"] = str(_SESSION_CACHE)
os.environ["INTERSTAT_TMP_DIR"] = str(_SESSION_TMP)
os.environ["INTERSTAT_T3_DB"] = ""
os.environ["INTERSTAT_BEADS_DIR"] = ""
for _name in _UNSET_ENV_VARS:
    os.environ.pop(_name, None)


@pytest.fixture(autouse=True)
def _isolated_interstat_state(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("interstat-state")
    home = root / "home"
    data = root / "data"
    cache = data / "cache"
    tmp = root / "tmp"
    for d in (home, data, cache, tmp):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("INTERSTAT_DATA_DIR", str(data))
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(cache))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(tmp))
    monkeypatch.setenv("INTERSTAT_T3_DB", "")
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", "")
    for name in _UNSET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
