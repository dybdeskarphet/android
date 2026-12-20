"""Declarative Android package debloating and restoration."""

from __future__ import annotations

from dataclasses import dataclass

from .runner import AdbRunner, PackageStates


@dataclass(frozen=True)
class DebloatResult:
    package: str
    status: str  # "uninstalled", "disabled", "restored", "already", "skipped", "would_debloat", "would_restore", "failed"
    message: str = ""


def package_state_label(states: PackageStates, pkg: str) -> str:
    if not states.is_present(pkg):
        return "not_present"
    if states.is_uninstalled(pkg):
        return "uninstalled"
    if states.is_disabled(pkg):
        return "disabled"
    if states.is_enabled(pkg):
        return "active"
    return "unknown"


def _clear_pkg(runner: AdbRunner, pkg: str) -> None:
    runner.shell_args("am", "force-stop", pkg)
    res = runner.shell_args("pm", "clear", pkg)
    if not res.ok:
        runner.shell_args("pm", "clear", "--user", "0", pkg)


def debloat_packages(
    runner: AdbRunner,
    packages: list[str],
    states: PackageStates,
    mode: str = "auto",  # "auto", "uninstall", "disable"
    dry_run: bool = False,
) -> list[DebloatResult]:
    if mode not in ("auto", "uninstall", "disable"):
        raise ValueError(f"Invalid debloat mode: {mode}")

    results: list[DebloatResult] = []
    for pkg in packages:
        if not states.is_present(pkg):
            results.append(DebloatResult(pkg, "skipped", "not installed"))
            continue
        if states.is_uninstalled(pkg):
            results.append(DebloatResult(pkg, "already", "uninstalled for user 0"))
            continue
        if states.is_disabled(pkg):
            results.append(DebloatResult(pkg, "already", "disabled"))
            continue
        if dry_run:
            results.append(DebloatResult(pkg, "would_debloat", f"mode={mode}"))
            continue

        _clear_pkg(runner, pkg)

        if mode != "disable":
            un = runner.shell_args("pm", "uninstall", "--user", "0", pkg)
            out = f"{un.stdout} {un.stderr}".lower()
            if "success" in out:
                results.append(DebloatResult(pkg, "uninstalled", "data cleared"))
                continue

        if mode != "uninstall":
            dis = runner.shell_args("pm", "disable-user", "--user", "0", pkg)
            out = f"{dis.stdout} {dis.stderr}".lower()
            if "disabled" not in out:
                dis = runner.shell_args("pm", "disable", pkg)
                out = f"{dis.stdout} {dis.stderr}".lower()
            if "disabled" in out:
                _clear_pkg(runner, pkg)
                results.append(DebloatResult(pkg, "disabled", "data cleared"))
                continue

        results.append(DebloatResult(pkg, "failed", "could not uninstall or disable"))

    return results


def restore_packages(
    runner: AdbRunner,
    packages: list[str],
    states: PackageStates,
    dry_run: bool = False,
) -> list[DebloatResult]:
    results: list[DebloatResult] = []
    for pkg in packages:
        if not states.is_present(pkg):
            results.append(DebloatResult(pkg, "skipped", "not on device ROM"))
            continue
        if states.is_enabled(pkg):
            results.append(DebloatResult(pkg, "already", "already enabled"))
            continue
        if dry_run:
            results.append(DebloatResult(pkg, "would_restore"))
            continue

        restored = False
        inst = runner.shell_args("cmd", "package", "install-existing", "--user", "0", pkg)
        if "installed" in f"{inst.stdout} {inst.stderr}".lower():
            restored = True
        else:
            inst = runner.shell_args("pm", "install-existing", "--user", "0", pkg)
            if "installed" in f"{inst.stdout} {inst.stderr}".lower():
                restored = True

        en = runner.shell_args("pm", "enable", pkg)
        if "enabled" in f"{en.stdout} {en.stderr}".lower():
            restored = True

        if restored:
            results.append(DebloatResult(pkg, "restored"))
        else:
            results.append(DebloatResult(pkg, "failed", "could not restore"))

    return results
