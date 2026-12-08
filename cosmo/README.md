# Cosmo Fleet Integration (`blosmo/heavy`)

This folder holds non-secret fleet configuration templates and a non-root installer for running [`blosmo/heavy`](https://github.com/blosmo/heavy) alongside `blosmo/cosmo-apps` (`apps/hyperspace`).

## Fleet Topology

| Host ID | Role | OS / Spec | Base Work Dir | Notes |
|---|---|---|---|---|
| `vps` | Primary Linux caller & host | Linux, 8 cores, 15 GiB RAM | `/home/hyperspace/cr-host` | Runs `heavy`, `ciq`, PR gate, and Hyperspace worker |
| `mac-mini` | Always-on Apple Silicon build & simulator host | macOS, 10 cores, 24 GiB RAM | `/Users/cosmo/compute-router.noindex` | Primary Xcode / Simulator / BD-R burn host (`browser` offer) |
| `mbp` | Secondary Apple Silicon host | macOS, 12 cores, 32 GiB RAM | `/Users/cosmoscharf/compute-router.noindex` | Fallback macOS build / AirBridge host (`browser` offer) |

## Quick Setup (VPS)

1. Ensure host prerequisites are installed (`git`, `ssh`, `python3`, `rsync >= 3.1`, and optional `lsof`):
   ```sh
   sudo apt-get update && sudo apt-get install -y rsync lsof
   ```
2. Install `~/.local/bin/heavy`:
   ```sh
   ./cosmo/install-vps.sh --bin-only
   heavy --help
   ```
3. To initialize local `~/.config/compute/{system,site,routing}.json` (edit SSH hostnames/Tailscale IPs cleanly in your local `~/.config/compute/`, never commit real IPs or secrets):
   ```sh
   ./cosmo/install-vps.sh --init-config
   ```

## Connecting to Hyperspace (`apps/hyperspace`)

1. **Fleet telemetry & opt-in executor (`apps/hyperspace/lib/command-center/routing/heavy-adapter.ts`):**
   - `readHeavyFleetSnapshot()` reads sanitized host configuration, `ciq/status.json`, and tail-bounded `compute-router/jobs.log`, surfaced via local-only `GET /api/agent/heavy`.
   - `createHeavyExecutor()` provides an opt-in `Executor` adapter for `routing/router.ts`.
2. **`outside.py` Unix Socket Plug (`hyperspace.sock`):**
   - `createHeavyOutsidePlugServer()` implements Heavy's newline-delimited JSON `v: 1` plug wire protocol (`router/outside.py` + `tests/fixtures/outside-cases.json`) at `$XDG_RUNTIME_DIR/heavy/plugs/hyperspace.sock` (or `~/Library/Caches/heavy/plugs/hyperspace.sock` on macOS).
   - Enable it by setting `plugs.hyperspace.enabled: true` in your live `~/.config/compute/system.json` while the Hyperspace plug server is listening.
