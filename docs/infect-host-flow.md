# NixOS-Infect Host Flow

This document describes the low-memory VPS install path based on
`nixos-infect`.

Use this flow when a provider machine can boot Debian or Ubuntu and SSH works,
but kexec or raw disk images are impractical. For example, kexec may run out
of memory or an image may repeatedly fail in Stage 1. Confirm an independent
recovery path, such as the provider serial console and a boot-volume backup.

Do not use this flow on machines that contain data you need to keep. It replaces
the operating system and is intended for newly provisioned or easily reinstalled
hosts.

## Standard Command

Run from the private inventory. Preview the provider login, builder and
stages first.

```shell
just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --dry-run

just infect example-arm-v6 --ssh-target 'root@[2001:db8::20]:2222' \
  --builder arm-builder --dry-run
```

`--ssh-target` accepts `user@host:port`, `[IPv6]:port`, or `user@[IPv6]:port`.
It selects the provider address and current SSH port. Infect keeps probing that
address after reboot, using `deployment.targetPort` or `--target-port` for the
installed SSH port. To use the inventory address and user, omit `--ssh-target`
and set `--current-port` if the provider port differs from the default of `22`.
Confirm unrestricted root command execution on the provider OS before running
infect.
`--timeout` bounds each bootstrap command and sets the default SSH-connect
deadline; `--boot-timeout` separately bounds how long Fleet waits for SSH
after the first boot. A lost SSH connection no longer consumes the whole
command budget, and a slow first boot does not truncate long builds.

After authorizing the conversion, removing `--dry-run` starts the synchronous
flow below. The command prompts for destructive confirmation. Use `--yes`
only for the reviewed target and stage scope.

```text
pre-clean -> probe -> render-config -> upload-config -> run-infect
-> install-secrets -> reboot -> wait-ssh -> deploy-remote -> health-check
-> post-clean
```

## Address And Access Model

Plan an SSH management path from the controller during conversion and from the
builder for full deployment. Validate command execution at each endpoint.
Client-facing listeners, DNS records, certificates, and profiles follow the
full host configuration. Before probing a provider OS with a changed address,
check the actual interface addresses and routes that bootstrap networking will
inherit. [Public address change procedure](./host-troubleshooting.md#public-address-changes-need-a-temporary-management-path)

## Host Requirements

Use a normal deployed NixOS entry with the provider disk layout, for example
`--kind server --system aarch64-linux` for an ARM server.

```nix
example-arm = {
  system = "aarch64-linux";
  image = false;

  path = ./example-arm;

  deployment = {
    targetHost = "203.0.113.20";
    targetPort = 2234;
    targetUser = "root";
    buildOnTarget = false;
    tags = ["server" "kvm"];
  };
};
```

Declare the existing root and any separate `/boot` partition by UUID, and use
the actual ESP mount for UEFI in the final host hardware configuration. Disko
partitioning belongs to the fresh-install path.

Leave `my.server.diskExpansion.enable` unset or `false` in the deployed
configuration before converting. Fleet marks in-place conversions so the
raw-image expansion unit skips startup. An enabled unit would still keep
its tools in the system closure. Existing mounts belong in the host's
`fileSystems`.

Determine firmware and disk facts from the running system:

- Boot mode: `/sys/firmware/efi` exists means UEFI. A mounted ESP alone does
  not prove UEFI.
- Root, boot, and ESP sources: `findmnt`, then `blkid -s UUID -o value`.
- Device names are not stable; the rendered config should reference UUIDs.

A changed `root_uuid`, `boot_uuid`, `esp_uuid`, firmware mode, or disk means
the saved probe and migration plan are stale. Re-probe before rebuilding.

Roles come from host modules and tags. Confirm the expected services and the
host-specific sops age identity before deployment. The node key is installed at
`/etc/sops/age/key.txt` and must remain in the lustrate keeper list; a shared
admin key is not a substitute. See
[roles and secrets](./host-troubleshooting.md#roles-and-secrets-must-match-the-host).

The default `builder` backend checks that the selected builder supports the
target architecture. To build the bootstrap on the target, use
`--infect-backend nixos-infect`. Colmena can also build the final configuration
on the target with `buildOnTarget = true`. Include the builder's public key
when deploying from the builder, including when it orchestrates a target-side
build.

## Builder, Lock, And Build Source

Validate the builder before a destructive stage:

```shell
just doctor builder --builder arm-builder
ssh arm-builder 'uname -m; nix eval --impure --expr builtins.currentSystem'
```

Match the builder's Nix system to the target closure for builder-side builds.
Before modifying the provider OS, Fleet checks the node age identity, required
commands such as `xz`, available space, and filesystem layout. On BIOS, check
that the configured GRUB target resolves to the probed parent disk.

During `deploy-remote`, Fleet syncs the inventory and runs `lock` on the
builder. Check the resolved `fleetkit` path, revision, or content hash in that
snapshot to confirm which modules Colmena will evaluate. [Builder lock troubleshooting](./host-troubleshooting.md#the-builder-must-evaluate-the-actual-locked-source)

Run the dry-run through the private inventory's pinned `.#fleet`. Expect
`"preflight": true` and `"bootstrap_initrd": "scripted"` in its JSON output.
If either field is missing or differs, check the locked CLI and refresh a stale
`fleetkit` pin before conversion. The pre-reboot gate checks the built closure.

On NixOS 26.05 the systemd initrd is the default. The classic
`/etc/NIXOS_LUSTRATE` migration requires the scripted initrd. Fleet sets
`boot.initrd.systemd.enable = false` in the temporary migration configuration
so that the first boot moves the provider OS into `/old-root` and carries
forward the files on the lustrate list, including the installed node age key.
The final Colmena configuration can use its normal initrd. Check the mounted
ESP and boot files before reboot. The scripted initrd is scheduled for removal
in NixOS 26.11, so use a bootstrap channel that still provides it. See the
[NixOS 26.05 release notes](https://nixos.org/manual/nixos/stable/release-notes#sec-release-26.05-highlights)
and [boot troubleshooting](./host-troubleshooting.md#diagnose-a-boot-failure-from-serial).

## Pre-Reboot Gate Is Mandatory

`run-infect` records the built bootstrap system at
`/root/fleet-infect/bootstrap-system`. The `reboot` stage refuses to run unless
the gate passes:

- `/nix/var/nix/profiles/system` matches the recorded bootstrap system and its
  `boot.json` points at that toplevel.
- The staged initrd contains the scripted lustrate logic and the bootloader
  selects the staged generation.
- `/etc/NIXOS` and the lustrate markers exist; the lustrate keeper list includes
  `/etc/nixos`, the node age key, and the infect install marker.
- The closure's `etc/fstab` entries and current mounts agree with the probed
  root and boot filesystems and their UUIDs.
- On UEFI, the staged GRUB entry references the bootstrap init and the expected
  EFI loader exists at the ESP path.

If the gate fails, keep the provider OS running. Inspect the staged closure
and boot files, repair the configuration, and rerun the affected stage. If the
provider OS or disk changed, start again with a fresh probe.

## Bootstrap And Full Deployment

Treat the migration closure and the full host configuration as two products:

| Product | What it proves | Resume point |
|---|---|---|
| Bootstrap | The provider OS was replaced; the migrated system boots with root/boot UUID mounts, migration markers, the node age key, and SSH on the final port | `wait-ssh` |
| Full | The complete host configuration is active with its roles, units, and address families | `deploy-remote` / `health-check` |

`wait-ssh` confirms the root UUID, disk, migration markers, and node key on
the installed SSH port. After bootstrap checks pass, `deploy-remote` syncs
the inventory to the builder and runs the full Colmena deployment.

## Stages And Recovery

Before the first reboot, `/root/fleet-infect` on the target holds `probe.json`,
the rendered NixOS files, and `*.done` stage markers. The script backend also
writes `infect.log` there. Once lustrate runs, look under `/old-root` for
files from the provider system until cleanup removes them.

| Stage | Mutates target | Purpose | Resume from here when |
| --- | --- | --- | --- |
| `pre-clean` | Yes | Clear provider OS caches and check free space | Starting an authorized conversion on a fresh provider OS |
| `probe` | Yes, writes state dir | Collect root disk, UUID, boot mode, network, modules, memory | Provider OS was reinstalled or facts changed |
| `render-config` | Yes, writes rendered files | Generate the temporary migration configuration from probe and host settings | Probe succeeded and configuration needs regenerating |
| `upload-config` | Yes | Copy rendered config to `/etc/nixos` | Rendered config exists but `/etc/nixos` needs updating |
| `run-infect` | Yes, destructive | Build and record the migration closure using the builder, or run the script with `--infect-backend nixos-infect` | Boot and disk state are known and the failed operation has been reviewed |
| `install-secrets` | Yes | Install the node age key and preserve it through lustrate | Infect succeeded before reboot and the key still needs installing |
| `reboot` | Yes | Run the mandatory pre-reboot gate, then reboot into NixOS | The closure and key are staged and the gate passes |
| `wait-ssh` | Updates SSH host records | Wait for the target NixOS port and verify resumed identity, migration markers, and node key | Reboot happened and the command was interrupted |
| `deploy-remote` | Yes | Sync the inventory to the builder and deploy the full Colmena config | Minimal NixOS booted and full deployment is pending |
| `health-check` | No | Verify the full running generation against the deployment's Colmena snapshot and check runtime health | Full deployment succeeded and runtime checks are pending |
| `post-clean` | Yes | Remove lustrate leftovers and collect Nix garbage | Health and full acceptance have passed and cleanup is pending |

Select a stage only after establishing the current boot and disk state.
`--stage` chooses the starting stage. Pair it with `--stop-after` to run just
that stage when diagnosing or resuming.

```shell
just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --stop-after upload-config

just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --stage wait-ssh --stop-after wait-ssh

just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --stage deploy-remote --stop-after health-check --dual-stack
```

Keep the same provider address and arguments when resuming. For `wait-ssh` and
later stages Fleet uses the installed SSH port. Confirm `/etc/os-release`,
the running generation, and the root UUID before selecting a resume point.

Use `--no-deploy` for a bootstrap-only conversion. Its health check covers the
bootstrap system, and Fleet skips full deployment and cleanup. Resume full
deployment with `--stage deploy-remote` after inspecting the bootstrap.

## Failure Boundaries

- **Controller → target.** Inspect provider SSH and command execution before
  conversion. After reboot, test the final port and use the console to
  distinguish GRUB, initrd, userspace, and network failures.
- **Controller → builder.** Check remote Nix, source sync, the builder lock,
  and job status. A transport failure can leave the builder apply running.
- **Builder → target.** Check closure copy and SSH preflight from the builder.
  Confirm firewall and root key access in the current system.

Query the builder job before resuming an interrupted apply:

```shell
just jobs list --builder arm-builder
nix run .#fleet -- jobs status JOB_ID --builder arm-builder
just jobs log JOB_ID --builder arm-builder --lines 100
```

See [deployment failures span two SSH hops](./host-troubleshooting.md#deployment-failures-span-two-ssh-hops).

## Acceptance

For a dual-stack host, pass `--dual-stack` to infect so `health-check` requires
outbound HTTPS over both IPv4 and IPv6. Pause with `--stop-after health-check`
to check additional role units and inbound SSH on both families before
cleanup. Use the Colmena snapshot on the builder that ran the deployment.

```shell
just verify example-arm --builder arm-builder --strict-generation --dual-stack \
  --ssh-target root@203.0.113.20:2234 --unit komari-agent.service
just verify example-arm --builder arm-builder --strict-generation \
  --ssh-target 'root@[2001:db8::20]:2234' --unit komari-agent.service
```

Use the deployment endpoint for the first run and the second family's
endpoint for the second. Pass `--unit` for each service required by the host's
roles and check that each service can read its configured secrets. Resume at
`post-clean` after acceptance passes.

## Logs

Main logs are printed by the local command. Inspect the target's migration
artifacts before discarding a failed boot source or running `post-clean`.

```text
/root/fleet-infect/probe.json
/root/fleet-infect/configuration.nix
/root/fleet-infect/hardware-configuration.nix
/root/fleet-infect/bootstrap-system
/root/fleet-infect/infect.log
```

Keep diagnostic output private and redact credentials, addresses, and IDs
before sharing excerpts. If the provider OS is reinstalled or the boot disk
changes, start a new conversion with fresh probe data. If the machine is
already on minimal NixOS, resume from `wait-ssh` or `deploy-remote`. See
[serial diagnosis and OCI recovery](./host-troubleshooting.md#diagnose-a-boot-failure-from-serial)
if the reboot never reaches the expected SSH endpoint.
