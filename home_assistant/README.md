# GoodWe DT recovery for Home Assistant Core 2026.11.3

This release packages the `goodwe` integration from the exact Home Assistant Core wheel with a private copy of the patched python-goodwe 0.4.10 library. It uses the existing integration domain, config entry, device identifiers and entity unique IDs. The build carries the original translations and both projects' licenses.

## What changes

The old DT driver disabled meter polling for the lifetime of the instance after one timeout or Modbus rejection. The patched driver continues polling the inverter runtime block and schedules a meter retry after 15 seconds, doubling up to five minutes. Repeated illegal-address replies before the first successful meter response can lengthen the probe interval to 15 minutes. A valid response restores the normal polling cadence. The meter sensors stay registered across timeouts and restarts.

House consumption requires a current PV value and a current meter power value. A missing meter block or a disconnected meter leaves house consumption unavailable. A genuine zero power reading remains valid. The Core adapter withholds missing, undefined and zero cumulative meter totals instead of replaying a previous value or feeding a false reset to the recorder. Valid cumulative readings keep their original `kWh` units and `total_increasing` state class. The SQLite regression checks that the published entities produce exactly the valid import and export deltas across dropped, disconnected, undefined and zero samples.

## Manual installation

Use only with **Home Assistant Core 2026.11.3**. Create a Home Assistant backup that includes the recorder if it is stored locally. Download `goodwe-ha-2026.11.3.2.zip` from the [release assets](https://github.com/MuntedDaze/goodwe/releases/tag/ha-overlay-2026.11.3.2). Keep the existing GoodWe integration entry and its entities in place.

Run this in PowerShell after substituting your Samba config path for `\\HOME_ASSISTANT\config`. The download path assumes the ZIP is in Downloads.

```powershell
$share = '\\HOME_ASSISTANT\config'
$zip = Join-Path $HOME 'Downloads\goodwe-ha-2026.11.3.2.zip'
$expected = '1d89a0b93d2292f94941a6cc18672bde8bb898c1405c0d6c39431ef79b328687'
$components = Join-Path $share 'custom_components'
$target = Join-Path $components 'goodwe'
$stage = Join-Path $share 'goodwe-overlay-stage-2026.11.3.2'
$unpack = Join-Path ([System.IO.Path]::GetTempPath()) ('goodwe-ha-' + [guid]::NewGuid())

if ((Get-Content -Raw -LiteralPath (Join-Path $share '.HA_VERSION')).Trim() -ne '2026.11.3') {
    throw 'This package requires Home Assistant Core 2026.11.3.'
}
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash -ne $expected) {
    throw 'The ZIP checksum does not match the release.'
}
if ((Test-Path -LiteralPath $target) -or (Test-Path -LiteralPath $stage)) {
    throw 'A GoodWe override or staging directory already exists. Review it before proceeding.'
}

Expand-Archive -LiteralPath $zip -DestinationPath $unpack
New-Item -ItemType Directory -Path $components -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $unpack 'custom_components\goodwe') -Destination $stage -Recurse
$manifest = Get-Content -Raw -LiteralPath (Join-Path $stage 'manifest.json') | ConvertFrom-Json
if ($manifest.domain -ne 'goodwe' -or $manifest.version -ne '2026.11.3.2') {
    throw 'The staged GoodWe manifest does not match the release.'
}
Move-Item -LiteralPath $stage -Destination $target
```

From the Home Assistant terminal, run `ha core check`. After it passes, run `ha core restart` once. Core will log that it found a custom `goodwe` integration. Confirm the existing GoodWe entities are updating with their prior signs, units and IDs. The `custom_components.goodwe._vendor.goodwe.dt` logger can show meter failure reasons and retry delays at debug level.

For overnight validation, check that any missing meter reports go unavailable, the selector falls back when its normal criteria are met, and recovered inverter reports requalify under the existing selector. Check that cumulative import/export history resumes without a zero or reset at the gap. The fallback selector requires its own healthy source and reports, according to its existing configuration.

## Rollback and Core upgrades

Move `/config/custom_components/goodwe` to a fresh directory **outside** `/config/custom_components`, then restart Core. If the configuration check fails before the first restart, move the folder out immediately. The built-in `goodwe` integration resumes using the same config entry and registry when Core starts. Keep the config entry, registries and recorder database during rollback. On Core 2026.11.3 the original meter latching behavior returns with the built-in driver.

The custom integration takes precedence over Core's built-in `goodwe` for the same domain. A Core update does not replace files under `/config/custom_components`. While the override is present, the packaged Core code and namespaced library continue loading even if the installed Core release has newer GoodWe code. Remove the override **before a Core update**, or rebuild and validate a new package against the target Core version before using it there. Recheck the exact Core version from `.HA_VERSION` before installation.

When the upstream library recovery ships, check the target Core release's `goodwe` manifest for the fixed version. Verify that its coordinator also withholds missing or invalid DT meter samples, or that equivalent freshness handling is present. Remove the override before switching to that Core release. After startup, confirm the built-in integration loaded and verify the same entities, energy statistics and overnight recovery. A python-goodwe release alone does not change the dependency pinned by Home Assistant Core.

## Build and test

Use Python 3.14.2 or newer in the 3.14 series, from the repository root. The builder checks the exact published Core wheel's SHA-256 before reading it. It uses sorted entries, fixed ZIP metadata and an uncompressed ZIP so the same source and wheel produce the same bytes across platforms.

```shell
python -m pip download --only-binary=:all: --no-deps --dest .build/wheels homeassistant==2026.11.3
python home_assistant/build_overlay.py .build/wheels/homeassistant-2026.11.3-py3-none-any.whl
python -m unittest discover -s tests
python -m pip install .build/wheels/homeassistant-2026.11.3-py3-none-any.whl PyYAML==6.0.3
python -m unittest discover -s home_assistant/tests -v
```

The output is a ZIP and SHA-256 file under `dist`. The Core test uses a temporary SQLite database, synthetic Modbus responses and a synthetic selector fixture. An alternate selector YAML can be supplied through `GOODWE_SELECTOR_FIXTURE` for offline replay. [GitHub Actions](https://github.com/MuntedDaze/goodwe/actions/workflows/recovery.yaml) tests the library on Python 3.12 and 3.14, exercises the staged override and makes the package available as a workflow artifact.
