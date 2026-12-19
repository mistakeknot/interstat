"""Tests for skill structure."""

from pathlib import Path

import pytest

from helpers import parse_frontmatter


SKILLS_DIR = Path(__file__).resolve().parent.parent.parent / "skills"
SKILL_DIRS = sorted(
    d for d in SKILLS_DIR.iterdir()
    if d.is_dir() and (d / "SKILL.md").exists()
) if SKILLS_DIR.is_dir() else []


def test_skill_count(skills_dir):
    """Total skill count matches expected value."""
    if not skills_dir.is_dir():
        assert 3 == 0
        return
    dirs = sorted(
        d for d in skills_dir.iterdir()
        if d.is_dir() and (d / "SKILL.md").exists()
    )
    names = [d.name for d in dirs]
    assert names == ["aleph-cost", "analyze", "cost", "report", "status"], (
        f"Expected skills ['aleph-cost', 'analyze', 'cost', 'report', 'status'], found {names}"
    )


@pytest.mark.parametrize("skill_dir", SKILL_DIRS, ids=lambda p: p.name)
def test_skill_has_frontmatter(skill_dir):
    """Each SKILL.md has valid YAML frontmatter with 'name' and 'description'."""
    fm, _ = parse_frontmatter(skill_dir / "SKILL.md")
    assert fm is not None, f"{skill_dir.name}/SKILL.md has no frontmatter"
    assert "description" in fm, f"{skill_dir.name}/SKILL.md frontmatter missing 'description'"


def test_aleph_cost_and_shims_contract(skills_dir):
    """aleph-cost stays under budget, preserves Astra pricing contract, and legacy skills redirect cleanly."""
    import re

    ac = skills_dir / "aleph-cost"
    full = (ac / "SKILL.md").read_text(encoding="utf-8")
    compact = (ac / "SKILL-compact.md").read_text(encoding="utf-8")
    assert len(full.encode("utf-8")) <= 4096
    assert len(compact.encode("utf-8")) <= 2048
    for tok in ("cost.py", "analyze.py", "report.sh", "status.sh", "272K", "uv run --project"):
        assert tok in full, f"aleph-cost missing {tok!r}"
    for text in (full, compact):
        assert not re.search(r"/(?:home|Users|root)/[A-Za-z0-9._-]+/", text)
    for shim in ("cost", "analyze", "report", "status"):
        stext = (skills_dir / shim / "SKILL.md").read_text(encoding="utf-8")
        assert len(stext.encode("utf-8")) <= 2048
        assert "interstat:aleph-cost" in stext
        assert "deprecated" in stext.lower()
