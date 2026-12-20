"""Declarative Android settings and device_config management."""

from __future__ import annotations

from dataclasses import dataclass

from .config import MergedConfig
from .runner import AdbRunner


@dataclass(frozen=True)
class SettingChange:
    scope: str  # "global", "secure", "system", or "device_config:<ns>"
    key: str
    current: str | None
    desired: str | None
    status: str  # "ok", "changed", "would_change", "failed"
    message: str = ""


def _read_setting(runner: AdbRunner, namespace: str, key: str) -> str | None:
    res = runner.shell_args("settings", "get", namespace, key)
    if not res.ok:
        return None
    val = res.stdout.strip()
    return None if val == "null" else val


def _read_device_config(runner: AdbRunner, namespace: str, key: str) -> str | None:
    res = runner.shell_args("device_config", "get", namespace, key)
    if not res.ok:
        return None
    val = res.stdout.strip()
    return None if val == "null" else val


def apply_settings(
    runner: AdbRunner,
    config: MergedConfig,
    dry_run: bool = False,
) -> list[SettingChange]:
    results: list[SettingChange] = []

    for ns, items in config.settings.items():
        for key, desired in items.items():
            current = _read_setting(runner, ns, key)
            if current == desired:
                results.append(SettingChange(ns, key, current, desired, "ok"))
                continue
            if dry_run:
                results.append(SettingChange(ns, key, current, desired, "would_change"))
                continue
            if desired is None:
                res = runner.shell_args("settings", "delete", ns, key)
            else:
                res = runner.shell_args("settings", "put", ns, key, desired)
            if res.ok:
                results.append(SettingChange(ns, key, current, desired, "changed"))
            else:
                results.append(
                    SettingChange(
                        ns,
                        key,
                        current,
                        desired,
                        "failed",
                        res.stderr.strip() or res.stdout.strip(),
                    )
                )

    for ns, items in config.device_config.items():
        scope = f"device_config:{ns}"
        for key, desired in items.items():
            current = _read_device_config(runner, ns, key)
            if current == desired:
                results.append(SettingChange(scope, key, current, desired, "ok"))
                continue
            if dry_run:
                results.append(SettingChange(scope, key, current, desired, "would_change"))
                continue
            if desired is None:
                res = runner.shell_args("device_config", "delete", ns, key)
            else:
                res = runner.shell_args("device_config", "put", ns, key, desired)
            if res.ok:
                results.append(SettingChange(scope, key, current, desired, "changed"))
            else:
                results.append(
                    SettingChange(
                        scope,
                        key,
                        current,
                        desired,
                        "failed",
                        res.stderr.strip() or res.stdout.strip(),
                    )
                )

    return results
