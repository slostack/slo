"""Validated language-server catalog, manifest and status data."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Annotated, Literal, Self, get_args

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from src.desktop.workspace.limits import PATH_MAX_CHARS, READ_CHUNK_MAX_BYTES

LanguageServerLanguage = Literal["python", "go"]
LanguageServerId = Literal["basedpyright", "gopls"]
LanguageServerSource = Literal["managed", "path"]

_PLACEHOLDER = re.compile(r"\{(?:install_dir|slo_python|pinned_version)\}")


def _validate_template(template: str) -> str:
    """Accept only plain text and the catalog's three exact placeholders."""
    literal_text = _PLACEHOLDER.sub("", template)
    if "{" in literal_text or "}" in literal_text:
        raise ValueError("Invalid language-server catalog placeholder.")
    return template


CommandTemplate = Annotated[str, AfterValidator(_validate_template)]
EnvironmentName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class CatalogLaunchDAO(BaseModel):
    """Managed launch argv and its PATH fallback, before expansion."""

    model_config = ConfigDict(extra="forbid")

    managed_argv: list[CommandTemplate] = Field(min_length=1)
    path_executable: CommandTemplate = Field(min_length=1)
    path_arguments: list[CommandTemplate]


class CatalogInstallStepDAO(BaseModel):
    """One install step with unexpanded arguments and environment overrides."""

    model_config = ConfigDict(extra="forbid")

    argv: list[CommandTemplate] = Field(min_length=1)
    environment: dict[EnvironmentName, CommandTemplate]


class CatalogEntryDAO(BaseModel):
    """A maintained server pin, commands and default settings."""

    model_config = ConfigDict(extra="forbid")

    server_id: LanguageServerId
    languages: list[LanguageServerLanguage] = Field(min_length=1)
    pinned_version: str = Field(min_length=1)
    launch: CatalogLaunchDAO
    requires: list[CommandTemplate]
    install_steps: list[CatalogInstallStepDAO] = Field(min_length=1)
    settings: dict[str, JsonValue]
    library_subpath: str | None


class CatalogFileDAO(BaseModel):
    """The full catalog for this schema version, with exclusive language ownership."""

    model_config = ConfigDict(extra="forbid", strict=True)

    catalog_version: Literal[1]
    servers: list[CatalogEntryDAO]
    library_source_suffixes: dict[LanguageServerLanguage, tuple[str, ...]]

    @field_validator("catalog_version", mode="before")
    @classmethod
    def validate_catalog_version_type(cls, catalog_version: object) -> int:
        """Require an integer before literal validation, which otherwise coerces true and 1.0.

        Args:
            catalog_version (object): The raw catalog version value.

        Returns:
            int: The integer to check against the supported version.

        Raises:
            ValueError: The catalog version is not an integer.
        """
        if type(catalog_version) is not int:
            raise ValueError("Catalog version must be an integer.")
        return catalog_version

    @model_validator(mode="after")
    def validate_server_ownership(self) -> Self:
        """Reject repeated server IDs and require each supported language exactly once."""
        server_ids = [entry.server_id for entry in self.servers]
        if len(set(server_ids)) != len(server_ids):
            raise ValueError("Duplicate language-server ID.")
        languages = [language for entry in self.servers for language in entry.languages]
        if len(set(languages)) != len(languages) or set(languages) != set(get_args(LanguageServerLanguage)):
            raise ValueError("Each language must have exactly one catalog entry.")
        return self


class InstallManifestDAO(BaseModel):
    """Completion record for one managed install; the installer writes it last."""

    model_config = ConfigDict(extra="forbid", strict=True)

    server_id: LanguageServerId
    version: str
    installed_at: AwareDatetime

    @model_validator(mode="after")
    def validate_utc(self) -> Self:
        """Require the recorded completion timestamp to be UTC."""
        if self.installed_at.utcoffset() != timedelta(0):
            raise ValueError("Install manifest timestamp must be UTC.")
        return self


class InstallStepDAO(BaseModel):
    """A resolved install step and the human-readable command to report."""

    argv: list[str]
    environment: dict[str, str]
    display: str


class InstallPlanDAO(BaseModel):
    """Ordered install steps resolved for this node and pin."""

    steps: list[InstallStepDAO]


class LanguageServerStatusDAO(BaseModel):
    """Current availability of one catalog entry on the node."""

    server_id: LanguageServerId
    languages: list[LanguageServerLanguage]
    state: Literal["installed", "missing"]
    source: LanguageServerSource | None
    installed_version: str | None
    pinned_version: str
    install_command: str
    missing_prerequisites: list[str]


class LanguageServersStatusDAO(BaseModel):
    """Versioned server availability returned by the helper."""

    proxy_protocol: Literal[1] = 1
    catalog_version: int
    servers: list[LanguageServerStatusDAO]


RootKind = Literal["python_stdlib", "python_packages", "basedpyright_stubs", "go_stdlib", "go_modules"]


class RootCandidateDAO(BaseModel):
    """A derived library path and the base it must stay inside."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: RootKind
    path: str
    base: str


class GoEnvDAO(BaseModel):
    """Two absolute paths reported by the shaped Go toolchain probe."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    goroot: str
    gomodcache: str

    @field_validator("goroot", "gomodcache")
    @classmethod
    def validate_absolute_path(cls, value: str) -> str:
        """Reject empty, control-bearing or non-absolute probe output."""
        if not value.startswith("/") or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        ):
            raise ValueError("Expected an absolute Go environment path.")
        return value


class ReadExternalFileParamsDAO(BaseModel):
    """Params of slo/readExternalFile: one chunk of one library file."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str = Field(min_length=1, max_length=PATH_MAX_CHARS)
    offset_bytes: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=READ_CHUNK_MAX_BYTES, ge=1, le=READ_CHUNK_MAX_BYTES)
