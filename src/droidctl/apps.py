"""App resolution and installation from GitHub, F-Droid, IzzyOnDroid, and Google Play."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import AppSpec
from .runner import AdbRunner, DeviceInfo, PackageStates

USER_AGENT = "droidctl/0.1"

FDROID_REPOS: dict[str, tuple[str, str]] = {
    "fdroid": (
        "https://f-droid.org/api/v1/packages",
        "https://f-droid.org/repo",
    ),
    "izzyondroid": (
        "https://apt.izzysoft.de/fdroid/api/v1/packages",
        "https://apt.izzysoft.de/fdroid/repo",
    ),
}

KNOWN_ARCH_TOKENS = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86")


@dataclass(frozen=True)
class AppResult:
    id: str
    source: str
    status: str  # "ok", "installed", "would_install", "opened_play", "failed"
    message: str = ""


def _build_client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        timeout=httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0),
    )


def _get_json(client: httpx.Client, url: str) -> Any:
    headers: dict[str, str] = {"Accept": "application/json"}
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {gh_token}"
    resp = client.get(url, headers=headers)
    resp.raise_for_status()
    return resp.json()


def _download_file(client: httpx.Client, url: str, dest: Path) -> Path:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with dest.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=65536):
                fh.write(chunk)
    return dest


def select_github_apk(
    assets: list[dict[str, Any]],
    abis: tuple[str, ...],
    apk_regex: str | None = None,
) -> dict[str, Any] | None:
    """Pick the best matching .apk asset from a GitHub release."""
    apks = [
        a for a in assets if isinstance(a.get("name"), str) and a["name"].lower().endswith(".apk")
    ]
    if not apks:
        return None

    if apk_regex:
        pattern = re.compile(apk_regex, re.IGNORECASE)
        filtered = [a for a in apks if pattern.search(a["name"])]
        if filtered:
            apks = filtered

    if len(apks) == 1:
        return apks[0]

    for abi in abis:
        for asset in apks:
            if abi in asset["name"].lower():
                return asset

    for asset in apks:
        if "universal" in asset["name"].lower():
            return asset
    for asset in apks:
        lower = asset["name"].lower()
        if not any(tok in lower for tok in KNOWN_ARCH_TOKENS):
            return asset

    return apks[0]


def _install_from_github(
    client: httpx.Client,
    runner: AdbRunner,
    app: AppSpec,
    device: DeviceInfo,
    workdir: Path,
) -> AppResult:
    assert app.repo
    if app.prerelease:
        releases = _get_json(client, f"https://api.github.com/repos/{app.repo}/releases?per_page=10")
        release = releases[0] if releases else None
    else:
        release = _get_json(client, f"https://api.github.com/repos/{app.repo}/releases/latest")
    if not release:
        return AppResult(app.id, app.source, "failed", f"no release found for {app.repo}")

    asset = select_github_apk(release.get("assets") or [], device.abis, app.apk_regex)
    if not asset:
        return AppResult(
            app.id,
            app.source,
            "failed",
            f"no matching .apk asset in {release.get('tag_name', 'latest')}",
        )

    apk_path = workdir / asset["name"]
    _download_file(client, asset["browser_download_url"], apk_path)
    res = runner.install_apks([apk_path], replace=True)
    if res.ok:
        return AppResult(app.id, app.source, "installed", f"{release.get('tag_name', '')} ({asset['name']})")
    return AppResult(app.id, app.source, "failed", res.stderr.strip() or res.stdout.strip())


def _install_from_fdroid_like(
    client: httpx.Client,
    runner: AdbRunner,
    app: AppSpec,
    workdir: Path,
    installed_vc: int | None,
    upgrade: bool,
) -> AppResult:
    api_base, repo_base = FDROID_REPOS[app.source]
    data = _get_json(client, f"{api_base}/{app.id}")
    packages = data.get("packages") or []
    suggested_vc = data.get("suggestedVersionCode")
    if suggested_vc is None and packages:
        suggested_vc = max(int(p["versionCode"]) for p in packages if "versionCode" in p)
    if suggested_vc is None:
        return AppResult(app.id, app.source, "failed", f"no versionCode found on {app.source}")
    suggested_vc = int(suggested_vc)

    if installed_vc is not None and (not upgrade or installed_vc >= suggested_vc):
        return AppResult(app.id, app.source, "ok", f"versionCode={installed_vc}")

    apk_url = f"{repo_base}/{app.id}_{suggested_vc}.apk"
    apk_path = workdir / f"{app.id}_{suggested_vc}.apk"
    _download_file(client, apk_url, apk_path)
    res = runner.install_apks([apk_path], replace=True)
    if res.ok:
        return AppResult(app.id, app.source, "installed", f"versionCode={suggested_vc}")
    return AppResult(app.id, app.source, "failed", res.stderr.strip() or res.stdout.strip())


def _collect_apks(directory: Path) -> list[Path]:
    """Collect APK files from apkeep output, unpacking .apks/.xapk bundles if present."""
    direct = sorted(directory.glob("*.apk"))
    if direct:
        return direct
    for bundle in sorted([*directory.glob("*.apks"), *directory.glob("*.xapk")]):
        extract_dir = directory / f"{bundle.stem}_extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(bundle) as zf:
            zf.extractall(extract_dir)
        apks = sorted(extract_dir.rglob("*.apk"))
        if apks:
            return apks
    return sorted(directory.rglob("*.apk"))


def _install_from_playstore(
    runner: AdbRunner,
    app: AppSpec,
    workdir: Path,
) -> AppResult:
    apkeep_bin = shutil.which(os.environ.get("APKEEP_BIN", "apkeep"))
    fallback_reason = "apkeep not found"

    if apkeep_bin:
        out_dir = workdir / f"play_{app.id}"
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [apkeep_bin, "-d", "google-play", "-a", app.id]
        email = os.environ.get("DROIDCTL_PLAY_EMAIL")
        aas_token = os.environ.get("DROIDCTL_PLAY_TOKEN")
        auth_token = os.environ.get("DROIDCTL_PLAY_AUTH_TOKEN")
        if email:
            cmd.extend(["-e", email])
        if auth_token:
            cmd.extend(["--auth-token", auth_token, "--accept-tos"])
        elif aas_token:
            cmd.extend(["-t", aas_token])
        cmd.append(str(out_dir))

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode == 0:
            apks = _collect_apks(out_dir)
            if apks:
                res = runner.install_apks(apks, replace=True)
                if res.ok:
                    return AppResult(app.id, app.source, "installed", f"apkeep ({len(apks)} apk(s))")
                fallback_reason = f"adb install failed: {res.stderr.strip() or res.stdout.strip()}"
            else:
                fallback_reason = "apkeep produced no APK files"
        else:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            fallback_reason = f"apkeep failed: {detail[-1] if detail else proc.returncode}"

    res = runner.open_url(f"market://details?id={app.id}")
    if res.ok:
        return AppResult(app.id, app.source, "opened_play", f"{fallback_reason}; opened Play Store")
    return AppResult(app.id, app.source, "failed", f"{fallback_reason}; market:// failed")


def apply_apps(
    runner: AdbRunner,
    apps: list[AppSpec],
    device: DeviceInfo,
    states: PackageStates,
    upgrade: bool = False,
    dry_run: bool = False,
) -> list[AppResult]:
    results: list[AppResult] = []
    if not apps:
        return results

    with tempfile.TemporaryDirectory(prefix="droidctl-") as tmp, _build_client() as client:
        workdir = Path(tmp)
        for app in apps:
            installed = states.is_enabled(app.id) or states.is_disabled(app.id)
            if installed and not upgrade:
                results.append(AppResult(app.id, app.source, "ok", "already installed"))
                continue
            if installed and app.source == "playstore":
                results.append(AppResult(app.id, app.source, "ok", "already installed (managed by Play)"))
                continue
            if dry_run:
                action = "upgrade" if installed else "install"
                results.append(AppResult(app.id, app.source, "would_install", f"{action} from {app.source}"))
                continue

            try:
                if app.source == "github":
                    results.append(_install_from_github(client, runner, app, device, workdir))
                elif app.source in FDROID_REPOS:
                    installed_vc = runner.get_installed_version_code(app.id) if installed else None
                    results.append(_install_from_fdroid_like(client, runner, app, workdir, installed_vc, upgrade))
                elif app.source == "playstore":
                    results.append(_install_from_playstore(runner, app, workdir))
                else:
                    results.append(AppResult(app.id, app.source, "failed", f"unknown source: {app.source}"))
            except (httpx.HTTPError, zipfile.BadZipFile, OSError, ValueError) as exc:
                results.append(AppResult(app.id, app.source, "failed", str(exc)))

    return results
