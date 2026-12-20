"""Command-line interface for droidctl (built with Typer and Rich)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from .apps import apply_apps
from .config import ConfigError, MergedConfig, load_config
from .debloat import debloat_packages, package_state_label, restore_packages
from .obtainium import write_obtainium_export
from .permissions import apply_permissions
from .runner import AdbError, AdbRunner, DeviceInfo
from .settings import apply_settings

ALL_SECTIONS = ("settings", "permissions", "debloat", "apps", "obtainium")
DEFAULT_OBTAINIUM_REMOTE = "/sdcard/Download/obtainium.json"

console = Console()
err_console = Console(stderr=True)


class DebloatMode(str, Enum):
    auto = "auto"
    uninstall = "uninstall"
    disable = "disable"


@dataclass
class GlobalOptions:
    config: Path = Path("config")
    serial: str | None = None
    manufacturer: str | None = None
    device: str | None = None


STATUS_STYLES: dict[str, str] = {
    "ok": "green",
    "already": "dim",
    "skipped": "dim",
    "not_present": "dim",
    "changed": "cyan",
    "installed": "cyan",
    "uninstalled": "cyan",
    "disabled": "yellow",
    "restored": "green",
    "would_change": "yellow",
    "would_install": "yellow",
    "would_debloat": "yellow",
    "would_restore": "yellow",
    "opened_play": "magenta",
    "active": "yellow",
    "failed": "bold red",
}

app = typer.Typer(
    name="droidctl",
    help="Declarative, device-layered Android configuration CLI over adb.",
    no_args_is_help=True,
    add_completion=True,
)


def _fail(message: str) -> typer.Exit:
    err_console.print(f"[bold red]Error:[/] {message}")
    return typer.Exit(code=1)


def _parse_sections(raw: str | None) -> set[str]:
    if not raw:
        return set(ALL_SECTIONS)
    chosen = {s.strip().lower() for s in raw.split(",") if s.strip()}
    invalid = chosen - set(ALL_SECTIONS)
    if invalid:
        raise ConfigError(
            f"Unknown section(s): {', '.join(sorted(invalid))}. "
            f"Valid: {', '.join(ALL_SECTIONS)}."
        )
    return chosen


def _load_target(opts: GlobalOptions) -> tuple[AdbRunner, DeviceInfo, MergedConfig]:
    runner = AdbRunner(serial=opts.serial)
    device = runner.get_device_info()
    mfr = opts.manufacturer or device.manufacturer
    model = opts.device or device.model
    cfg = load_config(opts.config, manufacturer=mfr, model=model)
    return runner, device, cfg


def _styled(status: str) -> str:
    style = STATUS_STYLES.get(status, "white")
    return f"[{style}]{status.upper()}[/{style}]"


def _print_header(device: DeviceInfo, cfg: MergedConfig) -> None:
    layers = ", ".join(str(p) for p in cfg.sources_loaded)
    console.print(
        f"[bold]Device :[/] {device.manufacturer} {device.model} ({device.device}) "
        f"[dim]\\[serial={device.serial}][/]"
    )
    console.print(f"[bold]Android:[/] {device.release} (SDK {device.sdk}, ABI={device.abi})")
    console.print(f"[bold]Layers :[/] {layers}\n")


def _print_summary(statuses: list[str]) -> None:
    if not statuses:
        console.print("  [dim]none configured[/]")
        return
    counts = Counter(statuses)
    parts = [
        f"[{STATUS_STYLES.get(k, 'white')}]{k}={v}[/]"
        for k, v in sorted(counts.items())
    ]
    console.print("  [bold]summary:[/] " + ", ".join(parts))


@app.callback()
def main_callback(
    ctx: typer.Context,
    config: Annotated[
        Path,
        typer.Option("--config", help="Config directory containing common/manufacturers/devices YAML."),
    ] = Path("config"),
    serial: Annotated[
        str | None,
        typer.Option("--serial", help="Target adb device serial."),
    ] = None,
    manufacturer: Annotated[
        str | None,
        typer.Option("--manufacturer", help="Override detected manufacturer layer."),
    ] = None,
    device: Annotated[
        str | None,
        typer.Option("--device", help="Override detected device model layer."),
    ] = None,
) -> None:
    ctx.obj = GlobalOptions(config=config, serial=serial, manufacturer=manufacturer, device=device)


@app.command()
def info(ctx: typer.Context) -> None:
    """Show detected device properties and matched config layers."""
    try:
        _, dev, cfg = _load_target(ctx.obj)
    except (AdbError, ConfigError, ValueError) as exc:
        raise _fail(str(exc)) from exc

    _print_header(dev, cfg)
    n_settings = sum(len(v) for v in cfg.settings.values()) + sum(
        len(v) for v in cfg.device_config.values()
    )
    n_perms = sum(len(p.grant) + len(p.revoke) for p in cfg.permissions.values())
    n_appops = sum(len(v) for v in cfg.appops.values())
    n_obt = sum(1 for a in cfg.apps if a.sync_obtainium)

    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_row("[bold]Settings[/]", str(n_settings))
    table.add_row("[bold]Permissions[/]", f"{n_perms} (appops: {n_appops})")
    table.add_row("[bold]Debloat[/]", f"{len(cfg.debloat)} package(s)")
    table.add_row("[bold]Apps[/]", f"{len(cfg.apps)} total ({n_obt} synced to Obtainium)")
    console.print(table)


@app.command()
def status(
    ctx: typer.Context,
    only: Annotated[
        str | None,
        typer.Option("--only", help=f"Comma-separated sections ({','.join(ALL_SECTIONS)})."),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("-v", "--verbose", help="Show every debloat package, not just active ones."),
    ] = False,
) -> None:
    """Inspect current device state against declared config (read-only)."""
    try:
        runner, dev, cfg = _load_target(ctx.obj)
        sections = _parse_sections(only)
        _print_header(dev, cfg)
        states = runner.get_package_states()
    except (AdbError, ConfigError, ValueError) as exc:
        raise _fail(str(exc)) from exc

    if "settings" in sections:
        console.print("[bold cyan]\\[settings][/]")
        changes = apply_settings(runner, cfg, dry_run=True)
        for c in changes:
            if c.status != "ok":
                console.print(f"  {_styled('would_change')} {c.scope} {c.key}: {c.current!r} -> {c.desired!r}")
        _print_summary([c.status for c in changes])

    if "permissions" in sections:
        console.print("\n[bold cyan]\\[permissions & appops][/]")
        changes_p = apply_permissions(runner, cfg, states, dry_run=True)
        for c in changes_p:
            if c.status != "ok":
                detail = f" ({c.message})" if c.message else ""
                console.print(f"  {_styled(c.status)} {c.kind} {c.package} {c.name}={c.desired}{detail}")
        _print_summary([c.status for c in changes_p])

    if "debloat" in sections:
        console.print("\n[bold cyan]\\[debloat][/]")
        labels = [package_state_label(states, pkg) for pkg in cfg.debloat]
        rows = [
            (pkg, lbl)
            for pkg, lbl in zip(cfg.debloat, labels, strict=True)
            if verbose or lbl == "active"
        ]
        if rows:
            table = Table(show_header=False, box=None, padding=(0, 2))
            for pkg, lbl in rows:
                table.add_row(_styled(lbl), pkg)
            console.print(table)
        _print_summary(labels)

    if "apps" in sections:
        console.print("\n[bold cyan]\\[apps][/]")
        app_results = apply_apps(runner, cfg.apps, dev, states, dry_run=True)
        if app_results:
            table = Table(show_header=False, box=None, padding=(0, 2))
            for r in app_results:
                table.add_row(_styled(r.status), r.id, f"[dim]{r.source}[/]", r.message)
            console.print(table)
        _print_summary([r.status for r in app_results])


def _run_apply(
    opts: GlobalOptions,
    *,
    only: str | None,
    dry_run: bool,
    debloat_mode: DebloatMode,
    upgrade_apps: bool,
    obtainium_output: Path,
    push_obtainium: bool,
) -> None:
    try:
        runner, dev, cfg = _load_target(opts)
        sections = _parse_sections(only)
        _print_header(dev, cfg)
        if dry_run:
            console.print("[yellow]DRY-RUN:[/] no changes will be written to the device.\n")
        states = runner.get_package_states()
    except (AdbError, ConfigError, ValueError) as exc:
        raise _fail(str(exc)) from exc

    failed = 0

    if "settings" in sections:
        console.print("[bold cyan]\\[settings][/]")
        changes = apply_settings(runner, cfg, dry_run=dry_run)
        for c in changes:
            if c.status == "ok":
                continue
            detail = f" ({c.message})" if c.message else ""
            console.print(f"  {_styled(c.status)} {c.scope} {c.key}: {c.current!r} -> {c.desired!r}{detail}")
            if c.status == "failed":
                failed += 1
        _print_summary([c.status for c in changes])

    if "permissions" in sections:
        console.print("\n[bold cyan]\\[permissions & appops][/]")
        changes_p = apply_permissions(runner, cfg, states, dry_run=dry_run)
        for c in changes_p:
            if c.status == "ok":
                continue
            detail = f" ({c.message})" if c.message else ""
            console.print(f"  {_styled(c.status)} {c.kind} {c.package} {c.name}={c.desired}{detail}")
            if c.status == "failed":
                failed += 1
        _print_summary([c.status for c in changes_p])

    if "debloat" in sections:
        console.print(f"\n[bold cyan]\\[debloat][/] [dim](mode={debloat_mode.value})[/]")
        results_d = debloat_packages(
            runner,
            cfg.debloat,
            states,
            mode=debloat_mode.value,
            dry_run=dry_run,
        )
        for r in results_d:
            if r.status in ("already", "skipped"):
                continue
            detail = f" ({r.message})" if r.message else ""
            console.print(f"  {_styled(r.status)} {r.package}{detail}")
            if r.status == "failed":
                failed += 1
        _print_summary([r.status for r in results_d])

    if "apps" in sections:
        console.print("\n[bold cyan]\\[apps][/]")
        results_a = apply_apps(
            runner,
            cfg.apps,
            dev,
            states,
            upgrade=upgrade_apps,
            dry_run=dry_run,
        )
        for r in results_a:
            detail = f" ({r.message})" if r.message else ""
            console.print(f"  {_styled(r.status)} {r.id} [dim]\\[{r.source}][/]{detail}")
            if r.status == "failed":
                failed += 1
        _print_summary([r.status for r in results_a])

    if "obtainium" in sections and any(a.sync_obtainium for a in cfg.apps):
        console.print("\n[bold cyan]\\[obtainium][/]")
        if dry_run:
            n_obt = sum(1 for a in cfg.apps if a.sync_obtainium)
            console.print(f"  [yellow]WOULD_WRITE[/] {obtainium_output} ({n_obt} app(s))")
            if push_obtainium:
                console.print(f"  [yellow]WOULD_PUSH[/] {DEFAULT_OBTAINIUM_REMOTE}")
        else:
            write_obtainium_export(cfg.apps, obtainium_output)
            console.print(f"  [cyan]WRITTEN[/] {obtainium_output}")
            if push_obtainium:
                res = runner.push(obtainium_output, DEFAULT_OBTAINIUM_REMOTE)
                if res.ok:
                    console.print(f"  [cyan]PUSHED[/] {DEFAULT_OBTAINIUM_REMOTE}")
                else:
                    console.print(f"  {_styled('failed')} push failed: {res.stderr.strip() or res.stdout.strip()}")
                    failed += 1

    if failed:
        raise typer.Exit(code=1)


@app.command()
def diff(
    ctx: typer.Context,
    only: Annotated[str | None, typer.Option("--only", help=f"Comma-separated sections ({','.join(ALL_SECTIONS)}).")] = None,
    debloat_mode: Annotated[DebloatMode, typer.Option("--debloat-mode")] = DebloatMode.auto,
    upgrade_apps: Annotated[bool, typer.Option("--upgrade-apps")] = False,
    obtainium_output: Annotated[Path, typer.Option("--obtainium-output")] = Path("out/obtainium.json"),
    push_obtainium: Annotated[bool, typer.Option("--push-obtainium")] = False,
) -> None:
    """Preview changes without modifying the device."""
    _run_apply(
        ctx.obj,
        only=only,
        dry_run=True,
        debloat_mode=debloat_mode,
        upgrade_apps=upgrade_apps,
        obtainium_output=obtainium_output,
        push_obtainium=push_obtainium,
    )


@app.command()
def apply(
    ctx: typer.Context,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview without making changes.")] = False,
    only: Annotated[str | None, typer.Option("--only", help=f"Comma-separated sections ({','.join(ALL_SECTIONS)}).")] = None,
    debloat_mode: Annotated[
        DebloatMode,
        typer.Option("--debloat-mode", help="Uninstall with disable fallback (auto), uninstall, or disable."),
    ] = DebloatMode.auto,
    upgrade_apps: Annotated[bool, typer.Option("--upgrade-apps", help="Check/upgrade installed apps.")] = False,
    obtainium_output: Annotated[Path, typer.Option("--obtainium-output")] = Path("out/obtainium.json"),
    push_obtainium: Annotated[bool, typer.Option("--push-obtainium", help="Push export to /sdcard/Download.")] = False,
) -> None:
    """Apply declared configuration to the connected device."""
    _run_apply(
        ctx.obj,
        only=only,
        dry_run=dry_run,
        debloat_mode=debloat_mode,
        upgrade_apps=upgrade_apps,
        obtainium_output=obtainium_output,
        push_obtainium=push_obtainium,
    )


@app.command()
def restore(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, typer.Argument(help="Specific packages (default: device debloat list).")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Restore debloated packages on the connected device."""
    try:
        runner, dev, cfg = _load_target(ctx.obj)
        _print_header(dev, cfg)
        targets = packages if packages else cfg.debloat
        if not targets:
            console.print("No packages to restore.")
            return
        states = runner.get_package_states()
    except (AdbError, ConfigError, ValueError) as exc:
        raise _fail(str(exc)) from exc

    results = restore_packages(runner, targets, states, dry_run=dry_run)
    failed = 0
    for r in results:
        detail = f" ({r.message})" if r.message else ""
        console.print(f"  {_styled(r.status)} {r.package}{detail}")
        if r.status == "failed":
            failed += 1
    _print_summary([r.status for r in results])
    if failed:
        raise typer.Exit(code=1)


@app.command()
def obtainium(
    ctx: typer.Context,
    output: Annotated[Path, typer.Option("-o", "--output", help="Output JSON path.")] = Path("out/obtainium.json"),
    push: Annotated[bool, typer.Option("--push", help="Push JSON to device storage.")] = False,
    remote: Annotated[str, typer.Option("--remote")] = DEFAULT_OBTAINIUM_REMOTE,
    offline: Annotated[bool, typer.Option("--offline", help="Skip adb and use --manufacturer/--device.")] = False,
) -> None:
    """Generate Obtainium JSON for non-Play-Store apps."""
    opts: GlobalOptions = ctx.obj
    try:
        if offline:
            cfg = load_config(opts.config, manufacturer=opts.manufacturer, model=opts.device)
            write_obtainium_export(cfg.apps, output)
            n_obt = sum(1 for a in cfg.apps if a.sync_obtainium)
            console.print(f"Wrote {n_obt} app(s) to {output}")
            if push:
                err_console.print("[yellow]Warning:[/] --push ignored in --offline mode.")
            return

        runner, dev, cfg = _load_target(opts)
        _print_header(dev, cfg)
        write_obtainium_export(cfg.apps, output)
        n_obt = sum(1 for a in cfg.apps if a.sync_obtainium)
        console.print(f"Wrote {n_obt} app(s) to {output}")
        if push:
            res = runner.push(output, remote)
            if not res.ok:
                raise AdbError(f"Push failed: {res.stderr.strip() or res.stdout.strip()}")
            console.print(f"Pushed to {remote}")
    except (AdbError, ConfigError, ValueError) as exc:
        raise _fail(str(exc)) from exc


if __name__ == "__main__":
    app()
