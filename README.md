# android (droidctl)

Declarative, layered Android device configuration over `adb` (PC-only).

## Layout

```text
config/
├── common.yaml                 # Shared across all devices
├── manufacturers/
│   └── samsung.yaml            # Shared across Samsung devices (e.g. S26 & Tab S10 FE)
└── devices/
    └── SM-S942B.yaml           # Galaxy S26 overrides & debloat list
references/
└── debloat.yaml                # Original reference debloat list
src/droidctl/                   # CLI implementation
tests/                          # Unit tests
```

Configs merge in order: `common.yaml` → `manufacturers/<manufacturer>.yaml` → `devices/<model>.yaml` (matched automatically from `ro.product.manufacturer` and `ro.product.model`).

- Later layers override earlier keys in `settings`, `permissions`, `appops`, and `apps` (by `id`).
- Use `debloat_keep: [...]` or `apps_exclude: [...]` in a device file to opt out of entries from `common.yaml` or `manufacturers/*.yaml`.
- Set any setting or `device_config` value to `null` to delete it.

## Usage

```sh
uv run droidctl info
uv run droidctl status
uv run droidctl diff
uv run droidctl apply
uv run droidctl apply --only settings,permissions
uv run droidctl apply --only debloat --debloat-mode disable
uv run droidctl apply --only apps --upgrade-apps
uv run droidctl restore
uv run droidctl obtainium --push
```

### Multiple devices

Pass `--serial <adb-serial>` when more than one device is connected, or `--manufacturer` / `--device` to override layer matching (useful with `obtainium --offline`).

## App sources & Obtainium sync

Supported `source` values in `apps`:

- `github` (`repo: owner/name`, optional `apk_regex`, `prerelease`)
- `fdroid`
- `izzyondroid`
- `playstore` — tries `apkeep` first (handles single and split `.apks`/`.xapk` bundles via `adb install-multiple`), and falls back to opening `market://details?id=<pkg>` on the device if `apkeep` is missing or fails.

Optional environment variables for `apkeep` / GitHub (never stored in YAML):

- `APKEEP_BIN` — custom path to `apkeep`
- `DROIDCTL_PLAY_EMAIL`, `DROIDCTL_PLAY_TOKEN` (AAS token) or `DROIDCTL_PLAY_AUTH_TOKEN`
- `GITHUB_TOKEN` / `GH_TOKEN`

`obtainium` exports every declared non-Play-Store app (`github`, `fdroid`, `izzyondroid`) to an Obtainium-compatible JSON file (`out/obtainium.json`). Override per app with `obtainium: true|false` and `obtainium_extra: {...}`.

## Tests

```sh
uv run python -m unittest discover -s tests -v
```
