"""Layered YAML configuration loader with Pydantic schema validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

AppSource = Literal["github", "fdroid", "izzyondroid", "playstore"]
VALID_SOURCES: tuple[AppSource, ...] = ("github", "fdroid", "izzyondroid", "playstore")
SETTINGS_NAMESPACES: tuple[str, ...] = ("global", "secure", "system")

ScalarValue = str | int | float | bool | None


class ConfigError(ValueError):
    """Raised when a YAML configuration file is invalid."""


def _normalize_scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


class SettingsLayer(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    global_: dict[str, ScalarValue] = Field(default_factory=dict, alias="global")
    secure: dict[str, ScalarValue] = Field(default_factory=dict)
    system: dict[str, ScalarValue] = Field(default_factory=dict)
    device_config: dict[str, dict[str, ScalarValue]] = Field(default_factory=dict)

    @field_validator("global_", "secure", "system", "device_config", mode="before")
    @classmethod
    def _none_to_dict(cls, value: Any) -> Any:
        return {} if value is None else value


class PermissionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant: list[str] = Field(default_factory=list)
    revoke: list[str] = Field(default_factory=list)

    @field_validator("grant", "revoke", mode="before")
    @classmethod
    def _none_to_list(cls, value: Any) -> Any:
        return [] if value is None else value


class AppSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    source: AppSource
    name: str | None = None
    repo: str | None = None
    apk_regex: str | None = None
    prerelease: bool = False
    categories: list[str] = Field(default_factory=list)
    author: str | None = None
    obtainium: bool | None = None
    obtainium_extra: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("app 'id' cannot be empty")
        return cleaned

    @field_validator("categories", mode="before")
    @classmethod
    def _none_to_list(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("obtainium_extra", mode="before")
    @classmethod
    def _none_to_dict(cls, value: Any) -> Any:
        return {} if value is None else value

    @model_validator(mode="after")
    def _validate_source_fields(self) -> AppSpec:
        if self.source == "github" and not self.repo:
            raise ValueError(f"GitHub app '{self.id}' requires 'repo' (owner/name).")
        return self

    @property
    def sync_obtainium(self) -> bool:
        if self.obtainium is not None:
            return self.obtainium
        return self.source != "playstore"


class LayerFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    settings: SettingsLayer = Field(default_factory=SettingsLayer)
    permissions: dict[str, PermissionSpec] = Field(default_factory=dict)
    appops: dict[str, dict[str, str]] = Field(default_factory=dict)
    debloat: list[str] = Field(default_factory=list)
    debloat_keep: list[str] = Field(default_factory=list)
    apps: list[AppSpec] = Field(default_factory=list)
    apps_exclude: list[str] = Field(default_factory=list)

    @field_validator("settings", mode="before")
    @classmethod
    def _none_to_settings(cls, value: Any) -> Any:
        return {} if value is None else value

    @field_validator("permissions", "appops", mode="before")
    @classmethod
    def _none_to_dict(cls, value: Any) -> Any:
        return {} if value is None else value

    @field_validator("debloat", "debloat_keep", "apps", "apps_exclude", mode="before")
    @classmethod
    def _none_to_list(cls, value: Any) -> Any:
        return [] if value is None else value


class MergedConfig(BaseModel):
    sources_loaded: list[Path] = Field(default_factory=list)
    settings: dict[str, dict[str, str | None]] = Field(
        default_factory=lambda: {ns: {} for ns in SETTINGS_NAMESPACES}
    )
    device_config: dict[str, dict[str, str | None]] = Field(default_factory=dict)
    permissions: dict[str, PermissionSpec] = Field(default_factory=dict)
    appops: dict[str, dict[str, str]] = Field(default_factory=dict)
    debloat: list[str] = Field(default_factory=list)
    apps: list[AppSpec] = Field(default_factory=list)


def _find_case_insensitive(directory: Path, stem: str) -> Path | None:
    if not directory.is_dir() or not stem:
        return None
    target = stem.lower()
    for candidate in sorted(directory.iterdir()):
        if candidate.is_file() and candidate.suffix in (".yaml", ".yml"):
            if candidate.stem.lower() == target:
                return candidate
    return None


def _load_layer(path: Path) -> LayerFile:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return LayerFile()
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level YAML value must be a mapping.")
    try:
        return LayerFile.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def merge_layers(layer_paths: list[Path]) -> MergedConfig:
    """Merge an ordered list of YAML config files (later overrides earlier)."""
    merged = MergedConfig()
    debloat_ordered: list[str] = []
    debloat_seen: set[str] = set()
    debloat_keep: set[str] = set()
    apps_by_id: dict[str, AppSpec] = {}
    apps_exclude: set[str] = set()

    for path in layer_paths:
        layer = _load_layer(path)
        merged.sources_loaded.append(path)

        ns_sources = {
            "global": layer.settings.global_,
            "secure": layer.settings.secure,
            "system": layer.settings.system,
        }
        for ns, items in ns_sources.items():
            for key, val in items.items():
                merged.settings[ns][str(key)] = _normalize_scalar(val)

        for ns, kv in layer.settings.device_config.items():
            bucket = merged.device_config.setdefault(str(ns), {})
            for key, val in kv.items():
                bucket[str(key)] = _normalize_scalar(val)

        for pkg, spec in layer.permissions.items():
            cur = merged.permissions.setdefault(str(pkg), PermissionSpec())
            grant_set = set(cur.grant)
            revoke_set = set(cur.revoke)
            for perm in spec.grant:
                revoke_set.discard(perm)
                if perm not in grant_set:
                    cur.grant.append(perm)
                    grant_set.add(perm)
            for perm in spec.revoke:
                grant_set.discard(perm)
                if perm not in revoke_set:
                    cur.revoke.append(perm)
                    revoke_set.add(perm)
            cur.grant = [p for p in cur.grant if p in grant_set]
            cur.revoke = [p for p in cur.revoke if p in revoke_set]

        for pkg, ops in layer.appops.items():
            bucket = merged.appops.setdefault(str(pkg), {})
            for op, mode in ops.items():
                bucket[str(op)] = str(mode)

        for pkg in layer.debloat:
            pkg_s = pkg.strip()
            if not pkg_s:
                continue
            debloat_keep.discard(pkg_s)
            if pkg_s not in debloat_seen:
                debloat_ordered.append(pkg_s)
                debloat_seen.add(pkg_s)

        for pkg in layer.debloat_keep:
            pkg_s = pkg.strip()
            if pkg_s:
                debloat_keep.add(pkg_s)

        for app in layer.apps:
            apps_exclude.discard(app.id)
            apps_by_id[app.id] = app

        for app_id in layer.apps_exclude:
            app_s = app_id.strip()
            if app_s:
                apps_exclude.add(app_s)

    merged.debloat = [p for p in debloat_ordered if p not in debloat_keep]
    merged.apps = [app for app_id, app in apps_by_id.items() if app_id not in apps_exclude]
    return merged


def load_config(
    config_dir: Path,
    manufacturer: str | None = None,
    model: str | None = None,
) -> MergedConfig:
    """Resolve and merge common -> manufacturer -> device YAML files."""
    if not config_dir.is_dir():
        raise ConfigError(f"Config directory not found: {config_dir}")
    layers: list[Path] = []
    common = _find_case_insensitive(config_dir, "common")
    if common:
        layers.append(common)
    if manufacturer:
        mfr_file = _find_case_insensitive(config_dir / "manufacturers", manufacturer)
        if mfr_file:
            layers.append(mfr_file)
    if model:
        dev_file = _find_case_insensitive(config_dir / "devices", model)
        if dev_file:
            layers.append(dev_file)
    if not layers:
        raise ConfigError(f"No configuration files found in {config_dir}.")
    return merge_layers(layers)
