"""Spec 121.d.7 test 12: each database test recipe sits in the skill an agent reads, and its Python parses."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

SKILLS: Path = Path(__file__).resolve().parents[3] / "skills"
PLAN_AND_COUNT_HEADING: str = "### Query plan and query count"
SORT_KEY_HEADING: str = "### Sort key use"
RECIPES: tuple[tuple[str, str, str], ...] = (
    ("languages/python/test-domain-services/SKILL.md", PLAN_AND_COUNT_HEADING, "## 10. The `autocommit` flag"),
    ("languages/go/go-test-domain-services/SKILL.md", PLAN_AND_COUNT_HEADING, "## 9. Commit visibility"),
    (
        "languages/typescript/typescript-test-domain-services/SKILL.md",
        PLAN_AND_COUNT_HEADING,
        "### Testing infrastructure failures",
    ),
    ("languages/python/build-clickhouse-features/SKILL.md", SORT_KEY_HEADING, "### Schema Sync for Tests"),
)
SHARED_PLAN_AND_COUNT_TEXT: tuple[str, ...] = (
    "**Plan test.** Ask the database for its plan and look for the index by name.",
    "Both tests must be seen to fail once: drop the index, and read the parents one by one.",
)


def _recipe_section(*, text: str, heading: str, next_heading: str) -> str:
    """Return the recipe text from its heading up to the heading that must follow it."""
    assert text.count(f"\n{heading}\n") == 1, heading
    section: str = text.split(f"\n{heading}\n", 1)[1]
    assert next_heading in section, f"{heading} must come before {next_heading}"
    return section.split(next_heading, 1)[0]


@pytest.mark.parametrize(("location", "heading", "next_heading"), RECIPES)
def test_each_recipe_is_in_its_skill(location: str, heading: str, next_heading: str) -> None:
    """The recipe heading sits in its named place, the shared text is copied, and each Python example parses."""
    section: str = _recipe_section(
        text=(SKILLS / location).read_text(encoding="utf-8"), heading=heading, next_heading=next_heading
    )
    if heading == PLAN_AND_COUNT_HEADING:
        for sentence in SHARED_PLAN_AND_COUNT_TEXT:
            assert sentence in section, location
    examples: list[str] = re.findall(r"```python\n(.*?)\n```", section, flags=re.DOTALL)
    expects_python: bool = location.startswith("languages/python/")
    assert bool(examples) == expects_python, location
    for example in examples:
        ast.parse(example)
