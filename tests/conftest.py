"""Keep every test away from the live interstat, T3 and beads state."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_interstat_state(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("interstat-state")
    (root / "tmp").mkdir()
    monkeypatch.setenv("INTERSTAT_CACHE_DIR", str(root / "cache"))
    monkeypatch.setenv("INTERSTAT_TMP_DIR", str(root / "tmp"))
    monkeypatch.setenv("INTERSTAT_T3_DB", "")
    monkeypatch.setenv("INTERSTAT_BEADS_DIR", "")
    for name in ("CLAVAIN_BEAD_ID", "CLAVAIN_PHASE", "T3CODE_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
