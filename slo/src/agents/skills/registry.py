"""Skill registry — dev-time helper for managing the committed skills tree.

This module is **not invoked at runtime**. It recursively discovers authored
``SKILL.md`` files to generate the grouped ``skills/INDEX.md``. Runtime manifest
loading is owned separately by ``SkillsLoader``; agents read selected skill
bodies on demand.

The authored skills tree is the source of truth; ``INDEX.md`` is derived.
Both ``scripts/build_skill_index.py`` and ``scripts/refresh_skills.py`` use
this registry through the same index builder without rewriting skill content.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

__all__ = ["Skill", "SkillRegistry", "SkillRule", "SkillRuleMetadataError"]


SkillKind = Literal["skill", "workflow"]

_FRONTMATTER_RE = re.compile(
    r"\A[ \t]*---\s*\n(?P<body>.*?)\n[ \t]*---\s*\n",
    re.DOTALL,
)
_GROUP_ORDER: tuple[str, ...] = (
    "orientation",
    "engineering",
    "languages",
    "design-and-analysis",
    "orchestration",
    "coding",
    "git-ops",
    "cli",
    "tui",
    "integration-tests",
    "frontend-vue",
    "presentation",
    "user-content",
)
_GROUP_TITLES: dict[str, str] = {
    "orientation": "Orientation",
    "engineering": "Shared Engineering",
    "languages": "Language Conventions and Recipes",
    "design-and-analysis": "Design and Analysis",
    "orchestration": "Orchestration",
    "coding": "Coding",
    "git-ops": "Git Ops",
    "cli": "CLI",
    "tui": "TUI",
    "integration-tests": "Integration Tests",
    "frontend-vue": "Frontend / Vue",
    "presentation": "Presentation",
    "user-content": "User Content",
}
_KIND_TITLES: dict[SkillKind, str] = {
    "workflow": "Workflows",
    "skill": "Individual Skills",
}
_VERIFIER_CODE_RE: re.Pattern[str] = re.compile(r"^[A-Z]{2,4}[0-9]{3}$")
_TOOL_CODE_RE: re.Pattern[str] = re.compile(
    r"^(ruff:[A-Z]+[0-9]*|pyright-strict|pydoclint|import-linter:(layers|forbidden))$"
)


class SkillRuleMetadataError(ValueError):
    """A ``rules:`` entry in a SKILL.md frontmatter is malformed; the message names file and entry."""


class SkillRule(BaseModel):
    """One named skill rule and the check codes that prove it."""

    id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", description="Kebab-case rule id, unique per skill.")
    text: str = Field(min_length=1, description="One-sentence rule, worded as in the skill.")
    enforced_by: tuple[str, ...] = Field(
        description="Verifier or tool codes that prove the rule; empty means reviewer judgment."
    )

    model_config = ConfigDict(title="SkillRule", extra="forbid", frozen=True)

    @field_validator("enforced_by")
    @classmethod
    def _codes_are_known_and_unique(cls, codes: tuple[str, ...]) -> tuple[str, ...]:
        """Reject a code outside the grammar and a code listed twice."""
        unknown: list[str] = [code for code in codes if not cls.is_enforcement_code(code=code)]
        if unknown:
            raise ValueError(f"unknown enforcement code(s): {', '.join(unknown)}")
        if len(set(codes)) != len(codes):
            raise ValueError("an enforcement code is listed twice")
        return codes

    @staticmethod
    def is_enforcement_code(*, code: str) -> bool:
        """Return True for a verifier code or a delegated tool code."""
        return SkillRule.is_verifier_code(code=code) or bool(_TOOL_CODE_RE.match(code))

    @staticmethod
    def is_verifier_code(*, code: str) -> bool:
        """Return True for a slo verifier check code such as ``KW001``."""
        return bool(_VERIFIER_CODE_RE.match(code))


class Skill(BaseModel):
    """One committed skill — frontmatter + location parsed from a ``SKILL.md`` file."""

    name: str = Field(description="Slug used in skills/<group>/<name>/SKILL.md")
    description: str = Field(description="Short summary of what the skill covers.")
    when_to_use: str = Field(description="Explicit routing hint for when the skill applies.")
    group: str = Field(description="Logical group shown in the generated index.")
    kind: SkillKind = Field(description="Whether this entry is a workflow or an individual skill.")
    location: str = Field(description="Repo-relative path to SKILL.md")
    rules: tuple[SkillRule, ...] = Field(
        default=(), description="Named rules with their enforcement codes; empty when the skill declares none."
    )

    model_config = ConfigDict(title="Skill", extra="ignore", from_attributes=True)

    def verifier_codes(self) -> tuple[str, ...]:
        """Unique verifier codes across all rules, in first-seen order."""
        return tuple(code for code in self._enforcement_codes() if SkillRule.is_verifier_code(code=code))

    def tool_codes(self) -> tuple[str, ...]:
        """Unique delegated tool codes across all rules, in first-seen order."""
        return tuple(code for code in self._enforcement_codes() if not SkillRule.is_verifier_code(code=code))

    def _enforcement_codes(self) -> tuple[str, ...]:
        """Every code across rules, de-duplicated, keeping the first position."""
        return tuple(dict.fromkeys(code for rule in self.rules for code in rule.enforced_by))


class SkillRegistry:
    """Load and format committed skills for the dev-time INDEX regenerator.

    Used only by ``scripts/build_skill_index.py``; never imported at runtime.
    """

    @classmethod
    def load(cls, *, skills_dir: Path) -> list[Skill]:
        """Scan ``skills_dir/**/SKILL.md`` files and return parsed ``Skill`` entries.

        Args:
            skills_dir: Absolute path to the committed ``skills/`` directory.

        Returns:
            A sorted list of valid ``Skill`` entries. Files with invalid or
            missing frontmatter are skipped silently — the regenerator script
            logs the skip count separately if needed; a malformed ``rules``
            entry raises instead.

        Raises:
            SkillRuleMetadataError: A ``rules`` entry is malformed.
        """
        results: list[Skill] = []
        if not skills_dir.is_dir():
            return results

        skill_files: list[Path] = sorted(path for path in skills_dir.rglob("SKILL.md") if path.is_file())
        for skill_file in skill_files:
            parsed = cls._parse_skill_file(
                path=skill_file,
                skills_dir=skills_dir,
            )
            if parsed is not None:
                results.append(parsed)
        return sorted(
            results,
            key=lambda skill: (
                0 if skill.kind == "workflow" else 1,
                cls._group_sort_key(group=skill.group),
                skill.name,
            ),
        )

    @classmethod
    def format_for_prompt(cls, *, skills: list[Skill]) -> str:
        """Render the grouped human-readable index body for ``skills/INDEX.md``.

        Each skill is rendered on one bullet line so the runtime ``read`` tool
        can scan the file efficiently while still surfacing the route-selection
        hints (`description`, `when_to_use`) and the concrete ``SKILL.md`` path.

        Args:
            skills: Skills to render, in the order they should appear.

        Returns:
            Grouped Markdown, terminated by a trailing newline.
        """
        if not skills:
            return "\n"

        sections: list[str] = []
        for kind in ("workflow", "skill"):
            kind_skills = [skill for skill in skills if skill.kind == kind]
            if not kind_skills:
                continue

            sections.append(f"## {cls._kind_title_for(kind=kind)}")
            sections.append("")
            for group in cls._groups_for(skills=kind_skills):
                group_skills = [skill for skill in kind_skills if skill.group == group]
                sections.append(f"### {cls._group_title_for(group=group)}")
                for skill in group_skills:
                    sections.append(cls._index_line_for(skill=skill))
                sections.append("")

        return "\n".join(sections).rstrip() + "\n"

    @classmethod
    def _index_line_for(cls, *, skill: Skill) -> str:
        """Render one skill as a single index bullet line."""
        description: str = " ".join(skill.description.split())
        when_to_use: str = " ".join(skill.when_to_use.split())
        return (
            f"- **{skill.name}** — {description} When to use: {when_to_use}"
            f"{cls._enforcement_suffix_for(skill=skill)} Path: `{skill.location}`"
        )

    @classmethod
    def _enforcement_suffix_for(cls, *, skill: Skill) -> str:
        """Return ' Enforced by: verifier ...; tools ....' or '' when the skill has no codes."""
        groups: list[str] = [
            f"{label} {cls._code_list(codes=codes)}"
            for label, codes in (("verifier", skill.verifier_codes()), ("tools", skill.tool_codes()))
            if codes
        ]
        if not groups:
            return ""
        return f" Enforced by: {'; '.join(groups)}."

    @classmethod
    def _code_list(cls, *, codes: tuple[str, ...]) -> str:
        """Join codes as inline code spans: `KW001`, `pyright-strict`."""
        return ", ".join(f"`{code}`" for code in codes)

    @classmethod
    def _parse_skill_file(
        cls,
        *,
        path: Path,
        skills_dir: Path,
    ) -> Optional[Skill]:
        """Parse the YAML frontmatter of one ``SKILL.md`` into a ``Skill``.

        Args:
            path: Absolute path to the ``SKILL.md`` file.
            skills_dir: The root skills directory; used to compute the
                ``location`` field as a repo-relative path.

        Returns:
            A ``Skill`` instance, or ``None`` if frontmatter is missing,
            malformed, or lacks the required metadata keys.
        """
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None

        frontmatter_match = _FRONTMATTER_RE.search(text)
        if frontmatter_match is None:
            return None

        frontmatter = frontmatter_match.group("body")
        try:
            data = yaml.safe_load(frontmatter)
        except yaml.YAMLError:
            return None

        if not isinstance(data, dict):
            return None

        name = cls._string_field(data=data, key="name")
        description = cls._string_field(data=data, key="description")
        when_to_use = cls._string_field(data=data, key="when_to_use")
        group = cls._string_field(data=data, key="group") or "coding"
        kind_value = cls._string_field(data=data, key="kind") or "skill"
        kind: Literal["skill", "workflow"] = "workflow" if kind_value == "workflow" else "skill"

        if not name or not description or not when_to_use:
            return None

        location = cls._location_for(path=path, skills_dir=skills_dir)
        return Skill(
            name=name,
            description=description,
            when_to_use=when_to_use,
            group=group,
            kind=kind,
            location=location,
            rules=cls._rules_field(data=data, path=path),
        )

    @classmethod
    def _string_field(cls, *, data: dict[object, object], key: str) -> str:
        """Return ``data[key]`` as a normalized string or ``""`` when absent.

        Args:
            data: Parsed frontmatter mapping.
            key: Field name to extract.

        Returns:
            Collapsed string value, or ``""`` when the field is missing or blank.
        """
        value = data.get(key)
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return " ".join(value.split())

    @classmethod
    def _rules_field(cls, *, data: dict[object, object], path: Path) -> tuple[SkillRule, ...]:
        """Return the validated ``rules`` list, or ``()`` when the key is absent.

        Raises:
            SkillRuleMetadataError: The value is not a list, an entry is invalid, or ids repeat.
        """
        raw_rules: object = data.get("rules", [])
        if not isinstance(raw_rules, list):
            raise SkillRuleMetadataError(f"{path}: 'rules' must be a list")
        rules: tuple[SkillRule, ...] = tuple(
            cls._rule_from(entry=entry, index=index, path=path) for index, entry in enumerate(raw_rules)
        )
        cls._require_unique_ids(rules=rules, path=path)
        return rules

    @classmethod
    def _rule_from(cls, *, entry: object, index: int, path: Path) -> SkillRule:
        """Validate one entry; turn pydantic's error into one line naming file, index and field."""
        try:
            return SkillRule.model_validate(entry)
        except ValidationError as error:
            detail: str = "; ".join(
                f"{'.'.join(str(part) for part in item['loc']) or '<entry>'}: {item['msg']}"
                for item in error.errors()
            )
            raise SkillRuleMetadataError(f"{path}: rules[{index}] {detail}") from error

    @classmethod
    def _require_unique_ids(cls, *, rules: tuple[SkillRule, ...], path: Path) -> None:
        """Raise when two rules in one skill share an id."""
        seen: set[str] = set()
        for rule in rules:
            if rule.id in seen:
                raise SkillRuleMetadataError(f"{path}: duplicate rule id '{rule.id}'")
            seen.add(rule.id)

    @classmethod
    def _groups_for(cls, *, skills: list[Skill]) -> list[str]:
        """Return group names ordered by the registry's preferred display order."""
        unique_groups = {skill.group for skill in skills}
        return sorted(unique_groups, key=lambda group: cls._group_sort_key(group=group))

    @classmethod
    def _group_sort_key(cls, *, group: str) -> tuple[int, str]:
        """Return a stable sort key for a skill group."""
        try:
            return (_GROUP_ORDER.index(group), group)
        except ValueError:
            return (len(_GROUP_ORDER), group)

    @classmethod
    def _group_title_for(cls, *, group: str) -> str:
        """Humanize a group slug for the rendered index heading."""
        return _GROUP_TITLES.get(group, group.replace("-", " ").title())

    @classmethod
    def _kind_title_for(cls, *, kind: SkillKind) -> str:
        """Return the section title for a skill kind."""
        return _KIND_TITLES[kind]

    @classmethod
    def _location_for(cls, *, path: Path, skills_dir: Path) -> str:
        """Return the repo-relative path to ``SKILL.md`` for the index entry.

        The location is anchored at the parent of ``skills_dir`` so the
        rendered path reads ``skills/<group>/<name>/SKILL.md`` for the standard layout.
        """
        try:
            return str(path.relative_to(skills_dir.parent))
        except ValueError:
            return str(path)
