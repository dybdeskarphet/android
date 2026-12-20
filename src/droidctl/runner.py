"""ADB execution runner and device introspection."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class AdbError(RuntimeError):
    """Raised when an adb command fails or no target device can be resolved."""


@dataclass(frozen=True)
class CmdResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True)
class DeviceInfo:
    serial: str
    model: str
    device: str
    manufacturer: str
    release: str
    sdk: int
    abi: str
    abis: tuple[str, ...]


@dataclass(frozen=True)
class PackageStates:
    all: frozenset[str]
    enabled: frozenset[str]
    disabled: frozenset[str]

    def is_present(self, pkg: str) -> bool:
        return pkg in self.all

    def is_enabled(self, pkg: str) -> bool:
        return pkg in self.enabled

    def is_disabled(self, pkg: str) -> bool:
        return pkg in self.disabled

    def is_uninstalled(self, pkg: str) -> bool:
        return pkg in self.all and pkg not in self.enabled and pkg not in self.disabled


class AdbRunner:
    """Thin, testable wrapper around the `adb` binary."""

    def __init__(self, serial: str | None = None, adb_bin: str = "adb") -> None:
        resolved = shutil.which(adb_bin)
        if not resolved:
            raise AdbError(f"'{adb_bin}' not found in PATH.")
        self.adb_bin = resolved
        self.serial = serial or self._detect_single_serial()

    def _base_cmd(self, with_serial: bool = True) -> list[str]:
        cmd = [self.adb_bin]
        if with_serial and self.serial:
            cmd.extend(["-s", self.serial])
        return cmd

    def _run(self, args: list[str], with_serial: bool = True, timeout: int = 120) -> CmdResult:
        proc = subprocess.run(
            [*self._base_cmd(with_serial=with_serial), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return CmdResult(
            returncode=proc.returncode,
            stdout=proc.stdout.replace("\r\n", "\n").replace("\r", ""),
            stderr=proc.stderr.replace("\r\n", "\n").replace("\r", ""),
        )

    def _detect_single_serial(self) -> str:
        res = self._run(["devices"], with_serial=False, timeout=15)
        if not res.ok:
            raise AdbError(f"adb devices failed: {res.stderr.strip() or res.stdout.strip()}")
        devices = []
        for line in res.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                devices.append(parts[0])
        if not devices:
            raise AdbError("No authorized Android device connected. Check `adb devices`.")
        if len(devices) > 1:
            raise AdbError(
                f"Multiple devices connected ({', '.join(devices)}). Specify one with --serial."
            )
        return devices[0]

    def shell(self, command: str, timeout: int = 60) -> CmdResult:
        return self._run(["shell", command], timeout=timeout)

    def shell_args(self, *args: str, timeout: int = 60) -> CmdResult:
        quoted = " ".join(shlex.quote(a) for a in args)
        return self.shell(quoted, timeout=timeout)

    def getprop(self, name: str) -> str:
        res = self.shell_args("getprop", name, timeout=15)
        return res.stdout.strip() if res.ok else ""

    def get_device_info(self) -> DeviceInfo:
        props_cmd = (
            "for p in ro.product.model ro.product.device ro.product.manufacturer "
            "ro.build.version.release ro.build.version.sdk ro.product.cpu.abi "
            "ro.product.cpu.abilist; do "
            'echo "$p=$(getprop $p)"; done'
        )
        res = self.shell(props_cmd, timeout=15)
        if not res.ok:
            raise AdbError(f"Failed to query device properties: {res.stderr.strip()}")
        props: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        abi = props.get("ro.product.cpu.abi", "")
        abilist = tuple(a for a in props.get("ro.product.cpu.abilist", "").split(",") if a)
        if not abilist and abi:
            abilist = (abi,)
        sdk_raw = props.get("ro.build.version.sdk", "0")
        sdk = int(sdk_raw) if sdk_raw.isdigit() else 0
        return DeviceInfo(
            serial=self.serial,
            model=props.get("ro.product.model", ""),
            device=props.get("ro.product.device", ""),
            manufacturer=props.get("ro.product.manufacturer", ""),
            release=props.get("ro.build.version.release", ""),
            sdk=sdk,
            abi=abi,
            abis=abilist,
        )

    def _pm_list(self, flag: str) -> frozenset[str]:
        res = self.shell_args("pm", "list", "packages", flag, timeout=30)
        if not res.ok:
            raise AdbError(f"pm list packages {flag} failed: {res.stderr.strip() or res.stdout.strip()}")
        pkgs = set()
        for line in res.stdout.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkgs.add(line[len("package:") :].strip())
        return frozenset(pkgs)

    def get_package_states(self) -> PackageStates:
        all_pkgs = self._pm_list("-u")
        enabled_pkgs = self._pm_list("-e")
        disabled_pkgs = self._pm_list("-d")
        return PackageStates(all=all_pkgs, enabled=enabled_pkgs, disabled=disabled_pkgs)

    def get_installed_version_code(self, pkg: str) -> int | None:
        res = self.shell_args("dumpsys", "package", pkg, timeout=20)
        if not res.ok:
            return None
        match = re.search(r"\bversionCode=(\d+)\b", res.stdout)
        return int(match.group(1)) if match else None

    def get_installed_version_name(self, pkg: str) -> str | None:
        res = self.shell_args("dumpsys", "package", pkg, timeout=20)
        if not res.ok:
            return None
        match = re.search(r"\bversionName=([^\s]+)", res.stdout)
        return match.group(1) if match else None

    def install_apks(self, apk_paths: list[Path], replace: bool = True, timeout: int = 300) -> CmdResult:
        if not apk_paths:
            raise ValueError("No APK files provided for installation.")
        flags = ["-r"] if replace else []
        if len(apk_paths) == 1:
            args = ["install", *flags, str(apk_paths[0])]
        else:
            args = ["install-multiple", *flags, *(str(p) for p in apk_paths)]
        return self._run(args, timeout=timeout)

    def push(self, local_path: Path, remote_path: str, timeout: int = 120) -> CmdResult:
        return self._run(["push", str(local_path), remote_path], timeout=timeout)

    def open_url(self, url: str) -> CmdResult:
        return self.shell_args("am", "start", "-a", "android.intent.action.VIEW", "-d", url)
