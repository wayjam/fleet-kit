---
name: debug-deploy
description: >-
  Debug fleet deploy/sync/lock/apply failures against a remote builder or
  colmena apply errors. Use when deploy fails, flake lock override mismatches,
  path fleet-config missing on builder, stale fleet CLI, rsync/tar sync issues.
---

# Debug deploy

## When to use

- `just deploy` / `fleet deploy` stage sync|lock|apply fails
- Builder cannot find inputs (`dotfiles` vs `fleetkit`, missing path)
- Suspect stale `nix run .#fleet` after kit edits

## Prerequisites

- CWD = **private inventory**
- Note the failing **stage** and **full error snippet**

## Decision tree

### 0. Stale path lock (CLI/modules old)

If kit was edited but private lock was not updated:

```shell
nix flake update fleetkit
```

`fleet` also warns when the local path kit tree is newer than `flake.lock`
(`FLEET_SKIP_STALE_CHECK=1` to silence).

### 1. Inventory / layout

```shell
just inventory-doctor
just doctor
```

Check especially:

- `repos.inventory_name` == directory name (`fleet-private`, not old `fleet-inventory`)
- `repos.public_name` sibling exists when fleetkit is a **path** input
- flake uses `fleetkit`, not legacy `dotfiles`

### 2. Sync plan (no transfer)

```shell
just sync --dry-run --builder default
# or: nix run .#fleet -- sync --dry-run --builder default
```

Expect log lines like:

```text
fleet sync: fleetkit_mode=path|remote sync_method=rsync|tar repos=[...]
```

| mode | meaning |
|---|---|
| `path` | sync inventory **and** kit; lock overrides `fleetkit` to remote path |
| `remote` | sync inventory only; builder fetches kit from lock |

If the log omits `fleet sync:` and shows only the old `tar` output, refresh the fleetkit lock using step 0.

### 3. Builder health

```shell
just doctor builder --builder default
```

Check SSH, remote Nix, rsync and disk space. Inspect `uname -m` and `nix eval --impure --expr builtins.currentSystem` on the chosen builder. Use `aarch64-linux` for an ARM infect bootstrap build and `x86_64-linux` for x86. See [architecture troubleshooting](../../docs/host-troubleshooting.md#host-and-builder-architectures-differ).

### 4. Classic error signatures

| Error | Likely cause | Fix |
|---|---|---|
| `override-input fleetkit` does not match any input | Remote tree is **old inventory** (`dotfiles` only) or wrong `inventory_name` | Fix `fleet.toml` `inventory_name`; re-sync |
| `path '//Users/.../fleet-config' does not exist` | Builder evaluating host path to laptop absolute path | Ensure synced inventory uses `fleetkit` + override/path on builder |
| Stage sync SSH 255 | Network/SSH | Retry; check `fleet.toml` builder host/port/key |
| Module option missing after kit change | Stale lock | `nix flake update fleetkit` |

### Install lost SSH after a boot or reboot

Confirm the stage's SSH endpoint and test command execution. A provider's root key may authenticate and still run a forced command. For fresh install, a provider login with noninteractive root `sudo` can serve for preparation and kexec. Follow the serial output to distinguish UEFI, initrd, and installed SSH failures before retrying a destructive stage. See [serial diagnosis and OCI recovery](../../docs/host-troubleshooting.md#diagnose-a-boot-failure-from-serial).

### D-Bus reload failure or NixOS 26.05 implementation change

NixOS 26.05 defaults to `dbus-broker`. Its inhibitor key may be absent from a
running 25.05 generation, so the first 26.05 switch can pass the inhibitor check
without comparing the old implementation. Fleet checks the live D-Bus process
before `apply` and blocks an online implementation transition.

For an intentional implementation transition, use a boot-only activation; it
does not reboot the host:

```shell
just deploy <host> --builder default --activation boot
# Reboot manually via the known-good console/access path.
just verify <host> --builder default --strict-generation
```

Add `--unit <unit>` for each service the host must run, for example
`--unit komari-agent.service --unit xray.service` on a proxy. The verify command
evaluates the Colmena node from the builder's existing inventory and probes the
host over the same SSH path as deploy. Confirm the builder snapshot still
matches the deployment you want to verify.

Use the automatic probe to decide what to do after an `apply` failure.

- Target generation active and D-Bus process differs from the target. Schedule a controlled reboot, then run verification.
- Target generation absent. Inspect the activation failure before planning a reboot.
- SSH or probe unavailable. Treat runtime state as unknown and recover observability first.

When `dbus-preflight` reports a mismatch, abort the attempt and rerun with the
explicit `--activation boot` workflow above.

Details: [docs/host-troubleshooting.md](../../docs/host-troubleshooting.md)

### 5. Config diff (optional)

```shell
just diff <host>
```

Runs `colmena apply dry-activate` (no switch). Needs eval/SSH depending on host settings.

## Verify

- [ ] `just sync --dry-run` shows expected mode + repos
- [ ] `just doctor` has no FAIL
- [ ] The deployment completed, and `just verify <host> --builder <name> --strict-generation` confirms the running generation and required services.
