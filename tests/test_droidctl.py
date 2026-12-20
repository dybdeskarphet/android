"""Unit tests for droidctl."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from droidctl.apps import _collect_apks, apply_apps, select_github_apk
from droidctl.cli import app as cli_app
from droidctl.config import AppSpec, ConfigError, load_config
from droidctl.debloat import debloat_packages, restore_packages
from droidctl.obtainium import build_obtainium_export
from droidctl.permissions import apply_permissions
from droidctl.runner import CmdResult, DeviceInfo, PackageStates
from droidctl.settings import apply_settings
from typer.testing import CliRunner


class FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], CmdResult] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, ...]] = []
        self.opened_urls: list[str] = []

    def shell_args(self, *args: str, timeout: int = 60) -> CmdResult:
        self.calls.append(args)
        if args in self.responses:
            return self.responses[args]
        return CmdResult(0, "", "")

    def open_url(self, url: str) -> CmdResult:
        self.opened_urls.append(url)
        return CmdResult(0, "", "")


class TestConfigMerging(unittest.TestCase):
    def test_layered_merge_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manufacturers").mkdir()
            (root / "devices").mkdir()
            (root / "common.yaml").write_text(
                """
settings:
  global:
    window_animation_scale: 0.5
    stay_on: true
  device_config:
    privacy:
      foo: bar
permissions:
  com.example.a:
    grant: [android.permission.CAMERA]
debloat:
  - com.bloat.one
  - com.bloat.two
apps:
  - id: com.app.keep
    source: fdroid
  - id: com.app.drop
    source: playstore
""",
                encoding="utf-8",
            )
            (root / "manufacturers" / "samsung.yaml").write_text(
                """
settings:
  global:
    window_animation_scale: 1.0
debloat:
  - com.samsung.bloat
apps:
  - id: com.app.keep
    source: izzyondroid
    name: Keep Override
""",
                encoding="utf-8",
            )
            (root / "devices" / "SM-S942B.yaml").write_text(
                """
settings:
  global:
    stay_on: null
permissions:
  com.example.a:
    revoke: [android.permission.CAMERA]
debloat_keep:
  - com.bloat.two
apps_exclude:
  - com.app.drop
""",
                encoding="utf-8",
            )

            cfg = load_config(root, manufacturer="Samsung", model="sm-s942b")
            self.assertEqual(cfg.settings["global"]["window_animation_scale"], "1.0")
            self.assertIsNone(cfg.settings["global"]["stay_on"])
            self.assertEqual(cfg.device_config["privacy"]["foo"], "bar")
            self.assertEqual(cfg.permissions["com.example.a"].grant, [])
            self.assertEqual(cfg.permissions["com.example.a"].revoke, ["android.permission.CAMERA"])
            self.assertEqual(cfg.debloat, ["com.bloat.one", "com.samsung.bloat"])
            self.assertEqual([a.id for a in cfg.apps], ["com.app.keep"])
            self.assertEqual(cfg.apps[0].source, "izzyondroid")
            self.assertEqual(cfg.apps[0].name, "Keep Override")

    def test_invalid_source_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "common.yaml").write_text("apps:\n  - id: a.b\n    source: apkmirror\n")
            with self.assertRaises(ConfigError):
                load_config(root)


class TestGithubSelectionAndObtainium(unittest.TestCase):
    def test_select_github_apk_prefers_abi_then_regex(self) -> None:
        assets = [
            {"name": "app-armeabi-v7a.apk"},
            {"name": "app-arm64-v8a.apk"},
            {"name": "app-fdroid-arm64-v8a.apk"},
            {"name": "app-arm64-v8a.apk.sha256"},
        ]
        chosen = select_github_apk(assets, ("arm64-v8a",), apk_regex="fdroid")
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen["name"], "app-fdroid-arm64-v8a.apk")

        chosen_abi = select_github_apk(assets[:2], ("arm64-v8a", "armeabi-v7a"))
        self.assertEqual(chosen_abi["name"], "app-arm64-v8a.apk")  # type: ignore[index]

    def test_obtainium_excludes_playstore(self) -> None:
        apps = [
            AppSpec(id="dev.imranr.obtainium", source="github", repo="ImranR98/Obtainium", name="Obtainium"),
            AppSpec(id="org.fdroid.fdroid", source="fdroid", name="F-Droid"),
            AppSpec(id="com.aurora.store", source="izzyondroid", name="Aurora Store"),
            AppSpec(id="org.signal.android", source="playstore", name="Signal"),
        ]
        export = build_obtainium_export(apps)
        self.assertIsNone(export["settings"])
        ids = [entry["id"] for entry in export["apps"]]
        self.assertEqual(ids, ["dev.imranr.obtainium", "org.fdroid.fdroid", "com.aurora.store"])
        by_id = {e["id"]: e for e in export["apps"]}
        self.assertEqual(by_id["dev.imranr.obtainium"]["overrideSource"], "GitHub")
        self.assertEqual(by_id["org.fdroid.fdroid"]["overrideSource"], "FDroid")
        self.assertEqual(by_id["com.aurora.store"]["overrideSource"], "IzzyOnDroid")
        parsed_extra = json.loads(by_id["dev.imranr.obtainium"]["additionalSettings"])
        self.assertTrue(parsed_extra["autoApkFilterByArch"])


class TestOperations(unittest.TestCase):
    def test_settings_idempotency_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "common.yaml").write_text(
                "settings:\n  global:\n    a: '1'\n    b: '2'\n    c: null\n",
                encoding="utf-8",
            )
            cfg = load_config(root)
            runner = FakeRunner(
                {
                    ("settings", "get", "global", "a"): CmdResult(0, "1\n", ""),
                    ("settings", "get", "global", "b"): CmdResult(0, "0\n", ""),
                    ("settings", "get", "global", "c"): CmdResult(0, "old\n", ""),
                }
            )
            results = apply_settings(runner, cfg, dry_run=False)  # type: ignore[arg-type]
            by_key = {r.key: r.status for r in results}
            self.assertEqual(by_key, {"a": "ok", "b": "changed", "c": "changed"})
            self.assertIn(("settings", "put", "global", "b", "2"), runner.calls)
            self.assertIn(("settings", "delete", "global", "c"), runner.calls)

    def test_debloat_and_restore(self) -> None:
        states = PackageStates(
            all=frozenset({"com.a", "com.b", "com.c"}),
            enabled=frozenset({"com.a"}),
            disabled=frozenset({"com.b"}),
        )
        runner = FakeRunner(
            {
                ("pm", "uninstall", "--user", "0", "com.a"): CmdResult(0, "Success\n", ""),
                ("cmd", "package", "install-existing", "--user", "0", "com.c"): CmdResult(
                    0, "Package com.c installed for user: 0\n", ""
                ),
                ("pm", "enable", "com.c"): CmdResult(0, "Package com.c new state: enabled\n", ""),
            }
        )
        res_d = debloat_packages(runner, ["com.a", "com.b", "com.missing"], states)  # type: ignore[arg-type]
        self.assertEqual({r.package: r.status for r in res_d}, {"com.a": "uninstalled", "com.b": "already", "com.missing": "skipped"})

        res_r = restore_packages(runner, ["com.a", "com.c", "com.missing"], states)  # type: ignore[arg-type]
        self.assertEqual({r.package: r.status for r in res_r}, {"com.a": "already", "com.c": "restored", "com.missing": "skipped"})

    def test_permissions_skips_when_already_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "common.yaml").write_text(
                """
permissions:
  com.example.app:
    grant: [android.permission.CAMERA, android.permission.POST_NOTIFICATIONS]
appops:
  com.example.app:
    RUN_ANY_IN_BACKGROUND: ignore
""",
                encoding="utf-8",
            )
            cfg = load_config(root)
            states = PackageStates(
                all=frozenset({"com.example.app"}),
                enabled=frozenset({"com.example.app"}),
                disabled=frozenset(),
            )
            runner = FakeRunner(
                {
                    ("dumpsys", "package", "com.example.app"): CmdResult(
                        0,
                        "      android.permission.CAMERA: granted=true\n"
                        "      android.permission.POST_NOTIFICATIONS: granted=false\n",
                        "",
                    ),
                    ("appops", "get", "com.example.app", "RUN_ANY_IN_BACKGROUND"): CmdResult(
                        0, "RUN_ANY_IN_BACKGROUND: ignore\n", ""
                    ),
                }
            )
            res = apply_permissions(runner, cfg, states)  # type: ignore[arg-type]
            by_name = {r.name: r.status for r in res}
            self.assertEqual(
                by_name,
                {
                    "android.permission.CAMERA": "ok",
                    "android.permission.POST_NOTIFICATIONS": "changed",
                    "RUN_ANY_IN_BACKGROUND": "ok",
                },
            )

    def test_playstore_falls_back_to_market_intent(self) -> None:
        runner = FakeRunner()
        device = DeviceInfo("ser", "SM-S942B", "m1s", "samsung", "17", 37, "arm64-v8a", ("arm64-v8a",))
        states = PackageStates(frozenset(), frozenset(), frozenset())
        with mock.patch("droidctl.apps.shutil.which", return_value=None):
            res = apply_apps(
                runner,  # type: ignore[arg-type]
                [AppSpec(id="org.signal.android", source="playstore")],
                device,
                states,
            )
        self.assertEqual(res[0].status, "opened_play")
        self.assertEqual(runner.opened_urls, ["market://details?id=org.signal.android"])

    def test_deep_sleeping_app_treated_as_installed(self) -> None:
        runner = FakeRunner()
        device = DeviceInfo("ser", "SM-X520", "gts10fewifi", "samsung", "17", 37, "arm64-v8a", ("arm64-v8a",))
        states = PackageStates(
            all=frozenset({"ch.protonvpn.android"}),
            enabled=frozenset(),
            disabled=frozenset({"ch.protonvpn.android"}),
        )
        res = apply_apps(
            runner,  # type: ignore[arg-type]
            [AppSpec(id="ch.protonvpn.android", source="fdroid")],
            device,
            states,
        )
        self.assertEqual(res[0].status, "ok")

    def test_collect_apks_unpacks_apks_bundle(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            bundle = d / "app.apks"
            with zipfile.ZipFile(bundle, "w") as zf:
                zf.writestr("base.apk", b"fake")
                zf.writestr("split_config.arm64_v8a.apk", b"fake")
            apks = _collect_apks(d)
            self.assertEqual([p.name for p in apks], ["base.apk", "split_config.arm64_v8a.apk"])


class TestCli(unittest.TestCase):
    def test_offline_obtainium_command(self) -> None:
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "common.yaml").write_text(
                "apps:\n  - id: org.fdroid.fdroid\n    source: fdroid\n",
                encoding="utf-8",
            )
            out_file = Path(tmp) / "obtainium.json"
            result = runner.invoke(
                cli_app,
                ["--config", str(cfg_dir), "obtainium", "--offline", "-o", str(out_file)],
            )
            self.assertEqual(result.exit_code, 0, msg=result.output)
            data = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual([a["id"] for a in data["apps"]], ["org.fdroid.fdroid"])


if __name__ == "__main__":
    unittest.main()
