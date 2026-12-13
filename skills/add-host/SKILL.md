---
name: add-host
description: >-
  Scaffold and register a NixOS server, proxy, or image host in a private
  fleet-kit inventory. Use for new VPS inventory entries and host configuration.
---

# Add host

## When to use

- Add a new machine to a private inventory.
- Treat inventory registration, authorized installation, and runtime verification as separate operations.

## Prerequisites

- CWD is the **private inventory** root (`flake.nix` + `hosts/` + `fleet.toml`)
- `fleetkit` input works (`nix flake metadata` shows it)
- Prefer current CLI: `nix flake update fleetkit` if kit just changed

## Ask (if missing)

1. Inventory name matching `[a-zA-Z][a-zA-Z0-9_-]*`, for example `example-arm`.
2. Host kind `server`, `proxy` (default), or `image`.
3. System `aarch64-linux` or `x86_64-linux`. Omitting `--system` inherits the inventory default.
4. Final NixOS SSH address, port (default `2234`), user (default `root`), and optional tags. Record the current provider login separately.

## Steps

1. Scaffold the host and register it in `hosts/default.nix`.

   ```shell
   just inventory-add-host example-arm --kind server --system aarch64-linux \
     --target-host 203.0.113.20 --target-port 2234
   ```

2. Edit `hosts/<name>/default.nix` and supply the actual hardware configuration. The `server` scaffold expects `hosts/<name>/hardware-configuration.nix` with the host's filesystems and bootloader. Select only the services this host needs. See [New Host Setup](../../docs/setup-host.md).

3. For each declared SOPS secret, import the value from the hidden prompt or stdin. The first `age create` writes the encrypted file directly. Stage the encrypted YAML before evaluation.

   ```shell
   just age create example-arm.komari_agent_token
   git add secrets/example-arm.yaml
   ```

4. Stage the host module, hardware configuration and inventory index in the private repo, then evaluate.

   ```shell
   git add hosts/example-arm hosts/default.nix
   just inventory-list
   just inventory-doctor
   just eval
   ```

5. For an explicitly authorized install, review the dry-run and recovery path. Follow the appropriate [installation procedure](../../docs/setup-host.md). After deploying, verify from the same builder context.
   Keep disk expansion disabled in the deployed configuration. For small raw
   images, enable it in `disko.imageBuilder.extraConfig` and verify the
   partition and filesystem before the first regular deploy. Keep any separate
   data mount in the deployed configuration. See [Disk Expansion](../../docs/image-host-checklist.md#6-configure-disk-expansion).

   ```shell
   just verify example-arm --builder arm-builder --strict-generation
   ```

## Verify

- [ ] The host appears in `just inventory-list`, and `hosts/default.nix` records the intended architecture and final SSH endpoint.
- [ ] The staged hardware and encrypted secrets are available to flake evaluation.
- [ ] If installation was authorized and completed, verify SSH, the intended Colmena generation, and any required services.

## Common failures

| Symptom | Action |
|---|---|
| `host already registered` | Pick another name or edit existing host |
| Eval fails on a missing SOPS file | Create the first encrypted key with `just age create <host>.<key>` and stage the YAML |
| unknown option from kit module | `nix flake update fleetkit` then retry |
| Deploy issues after add | Use skill `debug-deploy` |

