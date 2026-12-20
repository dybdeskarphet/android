"""Declarative runtime permissions (pm grant/revoke) and appops management."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import MergedConfig
from .runner import AdbRunner, PackageStates


@dataclass(frozen=True)
class PermChange:
    kind: str  # "permission" or "appop"
    package: str
    name: str
    desired: str  # "grant", "revoke", or appop mode
    status: str  # "ok", "changed", "would_change", "skipped", "failed"
    message: str = ""


def _read_granted_permissions(runner: AdbRunner, pkg: str) -> dict[str, bool]:
    res = runner.shell_args("dumpsys", "package", pkg, timeout=20)
    if not res.ok:
        return {}
    perms: dict[str, bool] = {}
    for match in re.finditer(r"^\s*(android\.permission\.[A-Z0-9_]+|[\w.]+\.permission\.[A-Z0-9_]+):\s+granted=(true|false)", res.stdout, re.MULTILINE):
        perms[match.group(1)] = match.group(2) == "true"
    return perms


def _read_appop(runner: AdbRunner, pkg: str, op: str) -> str | None:
    res = runner.shell_args("appops", "get", pkg, op)
    if not res.ok:
        return None
    out = res.stdout.strip()
    if not out or "No operations" in out:
        return None
    match = re.search(rf"\b{re.escape(op)}:\s*(\w+)", out)
    return match.group(1) if match else None


def apply_permissions(
    runner: AdbRunner,
    config: MergedConfig,
    states: PackageStates,
    dry_run: bool = False,
) -> list[PermChange]:
    results: list[PermChange] = []

    for pkg, spec in config.permissions.items():
        if not states.is_enabled(pkg):
            for perm in [*spec.grant, *spec.revoke]:
                desired = "grant" if perm in spec.grant else "revoke"
                results.append(PermChange("permission", pkg, perm, desired, "skipped", "not installed/enabled"))
            continue

        current_perms = _read_granted_permissions(runner, pkg)
        for perm in spec.grant:
            if current_perms.get(perm) is True:
                results.append(PermChange("permission", pkg, perm, "grant", "ok"))
                continue
            if dry_run:
                results.append(PermChange("permission", pkg, perm, "grant", "would_change"))
                continue
            res = runner.shell_args("pm", "grant", pkg, perm)
            if res.ok:
                results.append(PermChange("permission", pkg, perm, "grant", "changed"))
            else:
                results.append(
                    PermChange("permission", pkg, perm, "grant", "failed", res.stderr.strip() or res.stdout.strip())
                )

        for perm in spec.revoke:
            if current_perms.get(perm) is False:
                results.append(PermChange("permission", pkg, perm, "revoke", "ok"))
                continue
            if dry_run:
                results.append(PermChange("permission", pkg, perm, "revoke", "would_change"))
                continue
            res = runner.shell_args("pm", "revoke", pkg, perm)
            if res.ok:
                results.append(PermChange("permission", pkg, perm, "revoke", "changed"))
            else:
                results.append(
                    PermChange("permission", pkg, perm, "revoke", "failed", res.stderr.strip() or res.stdout.strip())
                )

    for pkg, ops in config.appops.items():
        if not states.is_enabled(pkg):
            for op, mode in ops.items():
                results.append(PermChange("appop", pkg, op, mode, "skipped", "not installed/enabled"))
            continue

        for op, mode in ops.items():
            current_mode = _read_appop(runner, pkg, op)
            if current_mode == mode:
                results.append(PermChange("appop", pkg, op, mode, "ok"))
                continue
            if dry_run:
                results.append(PermChange("appop", pkg, op, mode, "would_change"))
                continue
            res = runner.shell_args("appops", "set", pkg, op, mode)
            if res.ok:
                results.append(PermChange("appop", pkg, op, mode, "changed"))
            else:
                results.append(
                    PermChange("appop", pkg, op, mode, "failed", res.stderr.strip() or res.stdout.strip())
                )

    return results
