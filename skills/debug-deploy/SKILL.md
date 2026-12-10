---
name: debug-deploy
description: >-
  Diagnose Fleet deploy, sync, lock, builder, SSH, and Colmena failures. Use
  when a public address changes, a deployment stalls or fails during apply,
  or a NixOS infect migration fails to boot or reach full acceptance.
---

# Debug deploy

Work from the private inventory. Record the host, builder, failing stage,
SSH endpoint, and exact error. Keep console access for changes to networking
or boot.

## Check the builder and the lock

```shell
just inventory-doctor
just doctor builder --builder arm-builder
just sync --dry-run --builder arm-builder
```

- Check builder SSH, remote Nix, sync transport, and space. Compare the
  builder's Nix system with the target architecture for a builder-side build.
- Check `repos.inventory_name` and the sync plan. Path mode syncs the inventory
  and kit and overrides `fleetkit` to the builder's synced path. Remote mode
  syncs the inventory and resolves `fleetkit` from its lock.
- If the CLI or module is stale, update the private pin with
  `nix flake update fleetkit` and check the lock in the actual builder snapshot
  after `sync` and `lock`. A local evaluation or a dry-run cannot verify that
  snapshot. [Builder lock troubleshooting](../../docs/host-troubleshooting.md#the-builder-must-evaluate-the-actual-locked-source)

## Recover from a public address change

1. Keep a working management address for SSH. Update client-facing service
   addresses, DNS, and listeners independently.
2. From the guest, inspect addresses, routes, and policy rules. Temporarily
   add the new address with the provider's prefix. Check the route and gateway
   with the new source address and test sourced HTTPS. From the actual
   builder, prove inbound SSH command execution and separately test service
   reachability. Persist the new network settings once those checks pass.
3. Deploy over the verified management address and use it again for strict
   verification. Pass `--unit` for each required service.

```shell
just deploy example-arm --builder arm-builder --ssh-target 'root@[2001:db8::20]:2234'
just verify example-arm --builder arm-builder --ssh-target '[2001:db8::20]:2234' \
  --strict-generation --unit komari-agent.service --dual-stack
```

`[IPv6]:port` inherits the inventory user. `root@[IPv6]:port` explicitly
selects root. `--dual-stack` tests outbound HTTPS over both families. Test
inbound SSH separately with an explicit `--ssh-target` for each expected
family. [Public address change procedure](../../docs/host-troubleshooting.md#public-address-changes-need-a-temporary-management-path)

## Locate a failed or interrupted deployment

- **Controller → builder.** Diagnose the outer SSH connection, then inspect
  sync, lock, or job errors on the builder.
- **Builder → target.** From the builder, test the exact user, address, and
  port. Check routing, firewall, and whether the running system authorizes the
  builder's key. Resume at `target-preflight` after repairing that hop.
- **Apply or runtime.** Record the builder job ID. `--apply-timeout` limits the
  controller's wait. The job can continue after a timeout or disconnect. Query
  it and resume the existing job with the original deployment arguments and
  `--resume`. Inspect generation, D-Bus, and failed units before a retry.

```shell
nix run .#fleet -- jobs status JOB_ID --builder arm-builder
just jobs log JOB_ID --builder arm-builder --lines 100
```

For a confirmed D-Bus implementation change, use `--activation boot`, confirm
console access, reboot deliberately, and verify the running generation.
[SSH and job diagnosis](../../docs/host-troubleshooting.md#deployment-failures-span-two-ssh-hops)
· [Activation troubleshooting](../../docs/host-troubleshooting.md#activation-returns-an-error-after-the-new-generation-is-active)

## Gate an infect migration

- Before any changes, verify console login, builder architecture, provider SSH,
  target disk, root UUID, and node age identity. Check firmware using
  `/sys/firmware/efi`; verify actual root, `/boot`, and ESP mounts with
  `findmnt` and UUIDs with `blkid`.
- Use `just infect ... --dry-run` through the private inventory's locked Fleet
  and confirm `"preflight": true` and `"bootstrap_initrd": "scripted"`.
- Require the pre-reboot gate to pass on the built bootstrap closure, scripted
  initrd, bootloader entry, filesystem mounts, and lustrate keepers, including
  the node age key. Repair a failed gate before rebooting.
- After reboot, verify bootstrap SSH, root UUID, completed lustrate, and the
  surviving key before full deployment. If SSH is down, test both configured
  families from the builder and use serial output to locate the failing layer.
- Before cleanup, verify the full generation against the same Colmena snapshot
  on the deployment builder. Check required role units, secret availability,
  inbound SSH, and IPv4 and IPv6 egress where both families are required.
  [Infect flow](../../docs/infect-host-flow.md) · [Serial boot diagnosis](../../docs/host-troubleshooting.md#diagnose-a-boot-failure-from-serial)
