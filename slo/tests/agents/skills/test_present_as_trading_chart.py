"""Contracts for the trading-chart skill and its pinned desktop examples."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT: Path = Path(__file__).resolve().parents[3]
SKILL_DIR: Path = ROOT / "skills/presentation/present-as-trading-chart"
FIXTURE_HASHES: dict[str, str] = {
    "candlesWithVolume": "f66bd75814476b0c1ae84cafbe15dece390fb40d5ef1e79c39e7827b7b1e6bf5",
    "equityCurve": "3a3517ee840461cd3012292343e1727e7962b72f349536318afe3b83ccdac755",
    "pnlBaseline": "b8978a643698e32281657afd7fa9d08bdb020957fe6aa72d33a6fe4d5ad8feb5",
    "yieldCurve": "50caa06880263d45f88b3bf852bed5655f2419cffb0c6e506e6dea7e856549c4",
    "optionPayoff": "0e4f74f7de366830a415a80d467172ce7dd678e78ce3a400ff3bd9717a6c22e3",
}

LIMITS_LIST: str = (
    "**Limits:** 256 KiB per fence; 20,000 points per series, 50,000 per chart; 4 panes; 12 series; "
    "500 markers and 20 price lines per series. Over a limit is a refusal, never a silent cut."
)


def test_skill_states_the_fence_contract() -> None:
    """Discovery metadata and ordered guidance describe the v1 fence."""
    text: str = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    _, frontmatter, body = text.split("---", 2)
    assert yaml.safe_load(frontmatter) == {
        "name": "present-as-trading-chart",
        "description": "Answer trading and market questions with a `slo-chart` fence that Slo Desktop draws as a TradingView Lightweight Chart: candles, volume, equity, P&L, payoff and yield curves.",
        "when_to_use": "Use when the answer contains a series of prices, volumes, returns, positions, P&L, an option payoff or a yield curve that a reader would understand faster as a chart. Do not use for a single number, for non-financial charts (use mermaid) or for documents (use present-as-html).",
        "group": "presentation",
        "kind": "skill",
    }
    headings: list[str] = re.findall(r"^## (.+)$", body, flags=re.MULTILINE)
    assert headings == ["Skill summary", "Guidance", "When to chart", "Fence format", "Spec v1", "What the desktop chooses", "If the desktop refuses", "Examples"]
    for term in ("slo-chart", "version", "intent", "axis", "256 KiB"):
        assert term in body
    spec_section: str = body.split("## Spec v1\n", 1)[1].split("\n## ", 1)[0]
    assert LIMITS_LIST in spec_section


def test_examples_match_the_pinned_desktop_fixtures() -> None:
    """Each of the five embedded examples equals its byte-pinned fixture."""
    text: str = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    fences: list[str] = re.findall(r"^```slo-chart\n(.*?)^```$", text, flags=re.MULTILINE | re.DOTALL)
    assert len(fences) == len(FIXTURE_HASHES)
    for (name, digest), fence in zip(FIXTURE_HASHES.items(), fences, strict=True):
        fixture: bytes = (SKILL_DIR / "examples" / f"{name}.json").read_bytes()
        assert hashlib.sha256(fixture).hexdigest() == digest
        assert fence.encode("utf-8") == fixture
        assert json.loads(fence) == json.loads(fixture)
        assert json.loads(fence)["version"] == 1


def test_index_lists_the_skill(tmp_path: Path) -> None:
    """The real generator reproduces the index and lists the presentation skill."""
    shutil.copytree(ROOT / "skills", tmp_path / "skills")
    (tmp_path / "skills/INDEX.md").unlink()
    (tmp_path / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/build_skill_index.py", tmp_path / "scripts/build_skill_index.py")
    (tmp_path / "src/agents/skills").mkdir(parents=True)
    shutil.copy2(ROOT / "src/agents/skills/registry.py", tmp_path / "src/agents/skills/registry.py")
    subprocess.run(
        [sys.executable, "scripts/build_skill_index.py"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        check=True,
        capture_output=True,
        text=True,
    )
    generated: str = (tmp_path / "skills/INDEX.md").read_text(encoding="utf-8")
    assert generated == (ROOT / "skills/INDEX.md").read_text(encoding="utf-8")
    presentation: str = generated.split("### Presentation\n", 1)[1].split("\n### ", 1)[0]
    assert "**present-as-trading-chart**" in presentation
    assert "skills/presentation/present-as-trading-chart/SKILL.md" in presentation
