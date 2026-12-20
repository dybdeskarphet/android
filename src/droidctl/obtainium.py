"""Obtainium JSON export builder for declared non-Play-Store apps."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import AppSpec


def _source_metadata(app: AppSpec) -> tuple[str, str, str, dict[str, Any]]:
    """Return (url, author, override_source, default_additional_settings)."""
    if app.source == "github":
        assert app.repo
        author = app.author or app.repo.split("/", 1)[0]
        extra: dict[str, Any] = {
            "includePrereleases": app.prerelease,
            "autoApkFilterByArch": True,
            "trackOnly": False,
        }
        if app.apk_regex:
            extra["apkFilterRegEx"] = app.apk_regex
        return f"https://github.com/{app.repo}", author, "GitHub", extra

    if app.source == "fdroid":
        return (
            f"https://f-droid.org/packages/{app.id}/",
            app.author or "",
            "FDroid",
            {
                "filterVersionsByRegEx": "",
                "trySelectingSuggestedVersionCode": True,
                "autoSelectHighestVersionCode": True,
                "trackOnly": False,
            },
        )

    if app.source == "izzyondroid":
        return (
            f"https://apt.izzysoft.de/fdroid/index/apk/{app.id}",
            app.author or "",
            "IzzyOnDroid",
            {
                "filterVersionsByRegEx": "",
                "trySelectingSuggestedVersionCode": True,
                "autoSelectHighestVersionCode": True,
                "trackOnly": False,
            },
        )

    raise ValueError(f"Unsupported Obtainium source '{app.source}' for app '{app.id}'.")


def build_obtainium_export(apps: list[AppSpec]) -> dict[str, Any]:
    """Build an Obtainium-compatible export dict for all synced (non-Play) apps."""
    entries: list[dict[str, Any]] = []
    for app in apps:
        if not app.sync_obtainium:
            continue
        url, author, override_source, additional = _source_metadata(app)
        if app.obtainium_extra:
            additional.update(app.obtainium_extra)
        entries.append(
            {
                "id": app.id,
                "url": url,
                "author": author,
                "name": app.name or app.id,
                "preferredApkIndex": 0,
                "additionalSettings": json.dumps(additional, separators=(",", ":")),
                "categories": app.categories,
                "overrideSource": override_source,
                "pinned": False,
                "disabled": False,
            }
        )
    return {"apps": entries, "settings": None}


def write_obtainium_export(apps: list[AppSpec], output_path: Path) -> Path:
    payload = build_obtainium_export(apps)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return output_path
