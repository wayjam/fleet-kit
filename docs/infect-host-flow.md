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
```

`--ssh-target user@host:port` selects the current provider endpoint. To use
the inventory address and user, omit `--ssh-target` and set `--current-port`
if the provider port differs from its default of `22`. The post-reboot port
comes from `deployment.targetPort` unless you override it with `--target-port`.
Confirm unrestricted root command execution on the provider OS before running infect.

After authorizing the conversion, removing `--dry-run` starts the synchronous
flow below. The command prompts for destructive confirmation. Use `--yes`
only for the reviewed target and stage scope.

```text
pre-clean -> probe -> render-config -> upload-config -> run-infect
-> install-secrets -> reboot -> wait-ssh -> deploy-remote -> health-check
-> post-clean
```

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

Declare the existing root and any separate `/boot` partition by UUID, and
use the actual ESP mount for UEFI in the final host hardware configuration.
Disko partitioning belongs to the fresh-install path. The default `builder`
backend checks that the selected builder supports the target architecture.
To build the bootstrap on the target, use `--infect-backend nixos-infect`.
Colmena can also build the final configuration on the target with
`buildOnTarget = true`. Include the builder's public key when deploying
from the builder, including when it orchestrates a target-side build.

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
| `run-infect` | Yes, destructive | Build and activate the migration closure using the builder, or run the script with `--infect-backend nixos-infect` | Boot and disk state are known and the failed operation has been reviewed |
| `install-secrets` | Yes | Install the age key and preserve it through lustrate | Infect succeeded before reboot and the key still needs installing |
| `reboot` | Yes | Reboot into NixOS | The migration closure and key are staged and the boot path has been checked |
| `wait-ssh` | Updates SSH host records | Wait for the target NixOS port and verify lustrate and the age key | Reboot happened and the command was interrupted |
| `deploy-remote` | Yes | Sync the inventory to the builder and deploy the full Colmena config | Minimal NixOS booted and full deployment is pending |
| `health-check` | No | Check the running NixOS system over SSH before cleanup | Full deployment succeeded and runtime checks are pending |
| `post-clean` | Yes | Remove lustrate leftovers and collect Nix garbage | Health has been confirmed and cleanup is pending |

Select a stage only after establishing the current boot and disk state.
`--stage` chooses the starting stage. Pair it with `--stop-after` to run just
that stage when diagnosing or resuming.

```shell
just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --stop-after upload-config

just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --stage wait-ssh --stop-after wait-ssh

just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --stage deploy-remote
```

After deployment, verify the running system against the Colmena output on the
same builder. Add a unit requirement for each service the host needs.

```shell
just verify example-arm --builder arm-builder --strict-generation \
  --unit komari-agent.service
```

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
