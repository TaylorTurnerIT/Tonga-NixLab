# Skyrim Research PR Bot Staging and Smoke-Test Runbook

This runbook stages the silent `skyrim-research` PR bot container on `homelab`. It contains no secrets, private binaries, or game-derived hashes.

## Architecture and Zero-Trust Posture

The container runs outbound-only with no inbound ports. It has no Caddy route, no DNS record, and no Podman or Docker socket mount.

The repository ships two aligned activation definitions that use the pinned local image `localhost/skyrim-pr-bot:2026.12.25` with `--memory=16g`, `--cpus=6`, `--stop-timeout=30`, `--init`, `--security-opt=no-new-privileges:true`, `--cap-drop=ALL`, `Restart=always`, and `RestartSec=30`:

- `containers/skyrim-pr-bot.nix`: declarative NixOS module imported by `containers/default.nix`. The module sets `services.skyrimPrBot.enable = false` by default and wraps all configuration in `lib.mkIf cfg.enable`.
- `containers/skyrim-pr-bot/skyrim-pr-bot.container`: reference Podman Quadlet unit for activation without a NixOS switch.

Both definitions mount `/var/lib/skyrim-pr-bot/inputs` and `/var/lib/skyrim-pr-bot/toolchains` read-only (`:ro`), and mount the GitHub token file read-only from outside `/var/lib/skyrim-pr-bot` (`/run/secrets/skyrim_pr_bot_gh_token` for NixOS SOPS or `/etc/skyrim-pr-bot/gh-token` for Quadlet). `--stop-timeout=30` overrides the host Podman default `stop_timeout = 0` so `pr_bot.py` can handle `SIGTERM` cleanup cleanly. `--init` runs Podman's init reaper (`catatonit`) as PID 1 so `[gh] <defunct>` zombie processes are reaped between hourly container restarts.

`localhost/**` is excluded from remote registry lookups in `renovate.json`. The `Containerfile` pins the base Ubuntu 24.04 image by SHA-256 digest and verifies all downloaded binary archives by SHA-256 or SHA-512 checksum.

## Pre-Switch Host Drift Check

Before running any `nixos-rebuild switch` on `homelab`, inspect and reconcile live host drift against `docs/BASELINE.md`:

- Confirm the status and source of `zaneyos-ci.service`.
- Confirm the status and source of `/etc/containers/systemd/tntech-hpc.container`.
- Reconcile all active services noted in `docs/BASELINE.md` so a switch does not stop unrecorded workloads.

Do not run `nixos-rebuild switch` until host drift is reconciled.

## Host Directory Layout

Create the runtime directory tree separately from `/srv/retired-data/`. Set directory permissions to `0700` owned by `root:root`.

```text
/var/lib/skyrim-pr-bot/
├── bot-source/       # Separate supervisor/code tree updated by auto_deploy
├── checkout/         # Repository checkout and .local/pr-bot runtime state
├── config/           # Non-repo service.toml and service-runners.json (rw for approved-revision)
├── gh-config/        # Seeded gh CLI configuration (hosts.yml mode 0600)
├── ghidra-project/   # Analyzed Ghidra project (explicit non-dot path)
├── home/             # Container HOME override (never /root)
├── inputs/           # Private binary and table inputs (mounted :ro in container)
├── toolchains/       # Pinned MSVC toolchains for Wine compilation (mounted :ro in container)
├── verifier-work/    # Verifier scratch directory
└── wineprefix/       # Persistent Wine prefix
```

For Quadlet-only deployments, store the host-only GitHub token outside `/var/lib/skyrim-pr-bot` at `/etc/skyrim-pr-bot/gh-token` (`0700` directory, `0600` file, `root:root`) so the container can read it only through the read-only secret mount.

Keep `ghidra-project` at `/var/lib/skyrim-pr-bot/ghidra-project` because Ghidra rejects project paths that contain any dot-prefixed directory segment (such as `.local`).

## Build the Image

Build the `linux/amd64` image on `homelab` (or transfer an OCI archive built for `linux/amd64`):

```bash
podman build \
  --platform linux/amd64 \
  -t localhost/skyrim-pr-bot:2026.12.25 \
  containers/skyrim-pr-bot
```

The build installs Python 3.13.18, GitHub CLI `gh` v2.108.0, Eclipse Temurin OpenJDK 25, Ghidra 12.2, standalone Linux `x86_64` `agy` v1.6.4, Wine, LLVM tools, and the container scripts (`entrypoint.sh` and `low_disk_guard.py`).

## Private Input Transfer and Verification

Transfer approximately 6.2 GiB of private inputs from `<local-handoff-dir>` over SSH with `rsync` (pass `--chown=root:root` or run `chown -R root:root /var/lib/skyrim-pr-bot` afterward so `git` inside the UID 0 container does not fail with `dubious ownership`), then verify every file on `homelab` with `sha256sum -c`:

1. Target executable (`<local-handoff-dir>/inputs/` -> `/var/lib/skyrim-pr-bot/inputs/`).
2. Full function table (`<local-handoff-dir>/inputs/` -> `/var/lib/skyrim-pr-bot/inputs/`).
3. Address Library (`<local-handoff-dir>/inputs/` -> `/var/lib/skyrim-pr-bot/inputs/`).
4. Analyzed Ghidra project (`<local-handoff-dir>/ghidra-project/` -> `/var/lib/skyrim-pr-bot/ghidra-project/`).
5. Three pinned MSVC toolchains (`<local-handoff-dir>/toolchains/` -> `/var/lib/skyrim-pr-bot/toolchains/`). Verify them against `tools/verifier/pinned.sha256` and `tools/verifier/pinned/*.sha256` in the repository checkout.
6. Optional `.local/sources/` seed directory into `/var/lib/skyrim-pr-bot/checkout/.local/sources/`.

Verify checksums on `homelab` against the private manifest delivered outside this repository:

```bash
sha256sum -c <private-input-manifest.sha256>
```

After checksum verification passes, update `<STATE NAME="OWNER" TYPE="string" VALUE="..." />` in `/var/lib/skyrim-pr-bot/ghidra-project/Skyrim.rep/project.prp` to `VALUE="root"` and keep mode `0640`. Otherwise, `analyzeHeadless` fails with `ghidra.util.NotOwnerException` because the container runs as `root`.

When transferring the MSVC toolchains from case-insensitive macOS APFS to case-sensitive Linux `ext4`, `msvc-wine/install.sh` skips case-only symlinks. Create the 5 required symlinks in each staged toolchain directory (`/var/lib/skyrim-pr-bot/toolchains/msvc-*`) so `msvcenv.sh`'s lowercase paths resolve under `unit_build.prepare_host` instead of failing with `toolchain-mismatch`:

```bash
for tc in /var/lib/skyrim-pr-bot/toolchains/msvc-*; do
  ln -sfn VC "$tc/vc"
  ln -sfn Tools "$tc/VC/tools"
  ln -sfn MSVC "$tc/VC/Tools/msvc"
  ln -sfn Include "$tc/Windows Kits/10/include"
  ln -sfn Lib "$tc/Windows Kits/10/lib"
done
```

> **WARNING:** Never copy `.local/pr-bot/bot-status.json` from a MacBook or another host. Start `homelab` with fresh PR bot state so active locks, revisions, and status records stay isolated.

## Non-Secret Configuration Settings

Stage the non-secret host configuration files with mode `0600` (`service.toml` and `service-runners.json` under `/var/lib/skyrim-pr-bot/config/`, plus `export_pack.json` under `/var/lib/skyrim-pr-bot/checkout/.local/config/`). Use these target values:

- `SR_BOT_NAME = "homelab-neon"`
- `SR_REVIEW_BACKEND = "agy"` (required; `pr_bot_service.py` defaults to `"codex"` when unset)
- `SR_PRS_AT_ONCE = "3"`
- `SR_REVIEW_MODEL = "gemini-4-neon-high"`
- `SR_REVIEW_CHUNK = "40"`
- `max_parallel = 4` in `service-runners.json` (can increase up to `6` with `--cpus=6`)
- `low_disk_hook` invoking `["/usr/bin/python3.13", "/usr/local/libexec/skyrim-pr-bot/low_disk_guard.py", "/var/lib/skyrim-pr-bot", "150"]` (or a host copy at `/var/lib/skyrim-pr-bot/config/low_disk_guard.py`)
- `auto_deploy = true` pointing at the separate `/var/lib/skyrim-pr-bot/bot-source` tree

The entrypoint prefers `/var/lib/skyrim-pr-bot/bot-source/tools/pr_bot_service.py` and falls back to `/var/lib/skyrim-pr-bot/checkout/tools/pr_bot_service.py`. It unsets `GH_TOKEN` and `GITHUB_TOKEN` before calling `gh auth login --with-token` and keeps both variables unset for `pr_bot_service.py`.

## Ordered Smoke-Test Gates

Run all three gates interactively before enabling the background service.

### Gate 1: Headless `agy` Authentication and Invocation

Run `agy` inside a temporary container that mounts `/var/lib/skyrim-pr-bot`:

```bash
podman run --rm -it \
  -v /var/lib/skyrim-pr-bot:/var/lib/skyrim-pr-bot:rw \
  -e HOME=/var/lib/skyrim-pr-bot/home \
  localhost/skyrim-pr-bot:2026.12.25 \
  agy login --no-browser
```

Then check authentication, usage output, and a bounded non-interactive call:

```bash
podman run --rm -i \
  --security-opt=no-new-privileges:true \
  --cap-drop=ALL \
  -v /var/lib/skyrim-pr-bot:/var/lib/skyrim-pr-bot:rw \
  -v /var/lib/skyrim-pr-bot/inputs:/var/lib/skyrim-pr-bot/inputs:ro \
  -v /var/lib/skyrim-pr-bot/toolchains:/var/lib/skyrim-pr-bot/toolchains:ro \
  -e HOME=/var/lib/skyrim-pr-bot/home \
  localhost/skyrim-pr-bot:2026.12.25 \
  bash -lc 'agy login --status && agy usage --json && printf "%s\n" "{\"event\":\"user\",\"message\":{\"content\":\"Reply with OK.\"}}" | agy --model gemini-4-neon-high --sandbox --disable-slash-commands --input-format stream-json --output-format stream-json --print-timeout 60s'
```

**Status: unverified.** Headless `agy` authentication, token persistence inside a container without host D-Bus Secret Service, and `--cap-drop=ALL` compatibility with `agy` and Wine are unverified. Do not enable the service until Gates 1 and 2 succeed under the hardened container flags across restarts.

### Gate 2: Linux Wine Compile Smoke Test

Inside the container with `/var/lib/skyrim-pr-bot` mounted (including `:ro` `inputs` and `toolchains`, `--security-opt=no-new-privileges:true`, and `--cap-drop=ALL`), run the MSVC `cl` and `link` banner checks under Linux Wine, compile one translation unit with the staged toolchains, and verify all three toolchains through `unit_build.prepare_host(..., use_cache=False)` (not only `sha256sum -c` on `VC/Tools/MSVC/...`) so case-sensitive `msvcenv.sh` paths resolve without `toolchain-mismatch`. Confirm exit code `0` and expected object output before moving to Gate 3.

### Gate 3: Service Check and Disk Guard Check

Run the service preflight check and the disk guard dry run:

```bash
podman run --rm \
  --security-opt=no-new-privileges:true \
  --cap-drop=ALL \
  -v /var/lib/skyrim-pr-bot:/var/lib/skyrim-pr-bot:rw \
  -v /var/lib/skyrim-pr-bot/inputs:/var/lib/skyrim-pr-bot/inputs:ro \
  -v /var/lib/skyrim-pr-bot/toolchains:/var/lib/skyrim-pr-bot/toolchains:ro \
  -v /etc/skyrim-pr-bot/gh-token:/run/secrets/skyrim-pr-bot-gh-token:ro \
  localhost/skyrim-pr-bot:2026.12.25 \
  python3.13 /var/lib/skyrim-pr-bot/bot-source/tools/pr_bot_service.py \
  --config /var/lib/skyrim-pr-bot/config/service.toml check

podman run --rm \
  --security-opt=no-new-privileges:true \
  --cap-drop=ALL \
  -v /var/lib/skyrim-pr-bot:/var/lib/skyrim-pr-bot:rw \
  localhost/skyrim-pr-bot:2026.12.25 \
  python3.13 /usr/local/libexec/skyrim-pr-bot/low_disk_guard.py \
  /var/lib/skyrim-pr-bot 150 --dry-run
```

Then run a hardened `-readOnly` `analyzeHeadless` smoke test to confirm Ghidra opens `/var/lib/skyrim-pr-bot/ghidra-project` (`Skyrim` / `SkyrimSE.exe`) under `--security-opt=no-new-privileges:true --cap-drop=ALL` without `NotOwnerException`:

```bash
podman run --rm \
  --security-opt=no-new-privileges:true \
  --cap-drop=ALL \
  -v /var/lib/skyrim-pr-bot:/var/lib/skyrim-pr-bot:rw \
  -e HOME=/var/lib/skyrim-pr-bot/home \
  localhost/skyrim-pr-bot:2026.12.25 \
  /opt/ghidra/support/analyzeHeadless \
  /var/lib/skyrim-pr-bot/ghidra-project Skyrim \
  -process SkyrimSE.exe -readOnly -noanalysis
```

## Activation Paths

### Option A: Podman Quadlet (No NixOS Switch)

Use this path when host drift blocks a NixOS switch:

1. Create `/etc/skyrim-pr-bot` with mode `0700` (`root:root`) and place the GitHub token at `/etc/skyrim-pr-bot/gh-token` with mode `0600`.
2. Copy `containers/skyrim-pr-bot/skyrim-pr-bot.container` to `/etc/containers/systemd/skyrim-pr-bot.container`.
3. Run `systemctl daemon-reload` and `systemctl start skyrim-pr-bot.service`.

### Option B: Declarative NixOS Module

Use this path after reconciling host drift against `docs/BASELINE.md`:

1. Add the SOPS secret `skyrim_pr_bot_gh_token` to `secrets/secrets.yaml`.
2. Set `services.skyrimPrBot.enable = true;` in the `homelab` NixOS configuration.
3. Deploy with `./deploy-nix.sh` and check `podman-skyrim-pr-bot.service`.

## Logs and Monitoring

- Service log (rotated at 50 MiB to `service.log.1` by `low_disk_guard.py`):
  `/var/lib/skyrim-pr-bot/checkout/.local/pr-bot/service.log`
- Quadlet unit logs: `journalctl -u skyrim-pr-bot.service`
- NixOS unit logs: `journalctl -u podman-skyrim-pr-bot.service`
