# Just Recipes

This document describes the `Justfile` recipes exposed by a private inventory repository generated from this project.

Run commands from the private inventory root:

```shell
cd ../fleet-private
just --list
```

Pass Fleet flags after the required Just arguments:

```shell
just secret password --length 16 --mode ss2022
just download-image aws-jp1 --output main.raw
```

## Inventory

### `just inventory-add-host <host> [fleet flags]`

Scaffold and register a host in the private inventory. Valid kinds are `server`,
`proxy` (default) and `image`. `--system` accepts `aarch64-linux` or
`x86_64-linux` and defaults to the inventory's system when omitted.

```shell
just inventory-add-host example-arm --kind server --system aarch64-linux \
  --target-host 203.0.113.20 --target-port 2234
just inventory-list
just inventory-doctor
```

Complete the hardware configuration and create any declared secrets with
`just age create <host>.<key>` before evaluation. Installation and runtime
verification use their own commands. See [New Host Setup](./setup-host.md).

## Validation And Build

### `just fmt`

Format Nix files.

```shell
just fmt
```

### `just check`

Run flake checks.

```shell
just check
```

### `just eval`

Evaluate the fleet outputs without deploying.

```shell
just eval
```

### `just build <host>`

Build one host system closure. By default this uses Colmena; pass `--builder`
to build the NixOS system closure on a remote builder. This works for regular
hosts as well as image hosts; use `just image` for disk image artifacts.

```shell
just build aws-jp1
just build aws-jp1 --builder default
```

## Deployment And Install

### `just deploy <target>`

Deploy one host or Colmena target selector.

```shell
just deploy aws-jp1
just deploy @proxy
```

Pass `--builder <name>` to sync the required worktrees to the named builder
and deploy with Colmena from there. Builder SSH uses an explicit connection
timeout and retries transient rsync or tar transport failures before the
stage runner asks for a manual resume.

```shell
just deploy example-arm --builder arm-builder
```

Pass a one-off `--ssh-target` when the current management endpoint differs
from `deployment.targetHost`, for example after a provider address change or
while validating a new IPv6 path. The override is used by preflight, the
Colmena apply, and the matching `just verify` run; it does not rewrite the
inventory. Use the same value for deploy and verify.

```shell
just deploy example-arm --builder arm-builder \
  --ssh-target 'root@[2001:db8::20]:2234'
```

Builder-based applies run as jobs. `--apply-timeout` bounds the controller's
wait (default `1800` seconds, `0` for unlimited). After a timeout, query the
job by the ID printed by Fleet and reattach with the original deployment
arguments plus `--resume`.

```shell
just jobs list --builder arm-builder
nix run .#fleet -- jobs status JOB_ID --builder arm-builder
just jobs log JOB_ID --builder arm-builder --lines 100
```

### `just deploy-all`

Deploy all Colmena hosts.

```shell
just deploy-all
```

### `just verify <host> [--builder <name>] [--strict-generation] [--unit <unit> ...] [--ssh-target <target>] [--dual-stack]`

Check the running generation and boot profile, D-Bus and systemd service
health over SSH. With `--builder`, Fleet evaluates the selected node's Colmena
output from the builder's already-synced inventory and probes through that
builder. Omit `--builder` to evaluate the local Colmena output and probe from
the controller. Verification reads the selected snapshot without running
sync, lock or apply.

```shell
just verify example-arm --builder arm-builder --strict-generation \
  --ssh-target 'root@[2001:db8::20]:2234' \
  --unit komari-agent.service --dual-stack
```

`--ssh-target` selects the management endpoint for the current invocation.
`[IPv6]:port` inherits the node's SSH user and `root@[IPv6]:port` selects root
explicitly. Verify through the endpoint used for deployment first.

`--dual-stack` requires outbound HTTPS over both IPv4 and IPv6. Test inbound
SSH by running `just verify` with an explicit endpoint for each expected
family. An outbound check failure exits with status 1.

By default, a healthy runtime with generation drift produces a warning.
`--strict-generation` requires the running generation to match the selected
Colmena node's system closure. A strict mismatch or a failed runtime check
exits with status 1. Evaluation or SSH failures exit with status 2. Verify
against the same inventory snapshot and SSH context as the deployment.

### `just install <host> [fleet flags]`

Install a fresh NixOS host with `nixos-anywhere` after explicit authorization.
The six stages are read-only `preflight`, `prepare-target`, `kexec`, `disko`,
`install`, and post-reboot `verify`. `disko` erases the configured target disk.
Each phase has a local log. Destructive stages require deliberate retry or
resume decisions.
Use `--dry-run` to print all phase commands without connecting to the target.

For a Debian or Ubuntu ARM host with a provider login on port 22, use a
noninteractive root `sudo` login or unrestricted root SSH for preparation and
kexec.

```shell
just install example-arm \
  --ssh-target ubuntu@203.0.113.20:22 \
  --build-on remote \
  --kexec-syscall \
  --backup-ref 'oci://<boot-volume-backup-id>' \
  --dry-run
```

After reviewing the dry-run, run preflight only:

```shell
just install example-arm \
  --ssh-target ubuntu@203.0.113.20:22 \
  --stop-after preflight
```

Preflight defaults to a 4096 MiB RAM threshold; `--min-memory-mib <MiB>` can
override it, and `--min-memory-mib 0` disables only this check. This is a
conservative fleet safeguard, not a guarantee that a lower-memory install will
succeed.

Preparation installs `kexec-tools` on Debian or Ubuntu when needed. Installer
SSH uses root on `--post-kexec-ssh-port` (default `22`). Verification uses root
on the configured final NixOS port (`2234` here). For the reviewed and
authorized destructive run, pass the backup reference with `--backup-ref` and
add `--yes`. Use `--allow-no-backup` to explicitly accept the absence of a
recovery point. Inspect the target state before resuming. If the installer is
still running after `disko` or `install` fails, resume from the affected stage
with `--resume --from-stage disko` or `--resume --from-stage install`.
`--retry-destructive` probes the stage's endpoint, saves failure state and
requires typing the stage name before repeating the operation.

### `just infect <host> [fleet flags]`

Convert provider Debian or Ubuntu in place, then deploy the full fleet
configuration from the remote builder. Review the dry-run before authorizing
the conversion. Pass the current provider login and its port with
`--ssh-target`, and choose a builder for the target's system.

```shell
just infect example-arm --ssh-target root@203.0.113.20:2222 \
  --builder arm-builder --dry-run
just infect example-arm-v6 --ssh-target 'root@[2001:db8::20]:2222' \
  --builder arm-builder --dry-run
```

Expect the dry-run JSON to include `"preflight": true` and
`"bootstrap_initrd": "scripted"`. If either field is missing, check the
inventory's locked Fleet version before proceeding.

`--ssh-target` accepts a bracketed IPv6 literal and selects the provider
address and SSH port. Infect uses that address after reboot and probes
`deployment.targetPort`, or the port specified by `--target-port`.

To use the inventory address and user, omit `--ssh-target`. In that form,
`--current-port` overrides the default provider SSH port of `22`. Resume from
the stage that matches the observed state.

The mandatory reboot gate checks the staged bootstrap closure, scripted
initrd, bootloader, UUID mounts, and lustrate keepers, including the node age
key. After reboot, `wait-ssh` checks the migrated system before `deploy-remote`
activates the full configuration. Use `--stop-after health-check` to allow
separate acceptance against the deployment's Colmena snapshot before cleanup.

```shell
just verify example-arm --builder arm-builder --strict-generation \
  --ssh-target 'root@[2001:db8::20]:2234' \
  --unit komari-agent.service --dual-stack
```

To review the uploaded migration config before activating it, use
`--stop-after upload-config`. To resume deployment once minimal NixOS has
booted, use `--stage deploy-remote`. See [NixOS-Infect Host Flow](./infect-host-flow.md).

## Images

### `just image <host>`

Build a disko image for a host.

```shell
just image aws-jp1
```

### `just image-remote <host> [builder]`

Build a disko image on the configured remote builder.

```shell
just image-remote aws-jp1
just image-remote aws-jp1 builder
```

### `just image-remote-no-kvm <host> [builder]`

Build a disko image on a remote builder without requiring KVM.

```shell
just image-remote-no-kvm aws-jp1
```

### `just image-download <host> [builder] [output]`

Download a remote-built disko image.

```shell
just image-download aws-jp1 output=main.raw
just image-download aws-jp1 builder output=aws-jp1.raw
```

## Builder Checks

### `just builder-ping [builder]`

Check connectivity to the configured remote builder.

```shell
just builder-ping
just builder-ping builder
```

### `just builder-dry-run <host> [builder]`

Dry-run a host build on the configured remote builder.

```shell
just builder-dry-run aws-jp1
just builder-dry-run aws-jp1 builder
```

### `just jobs <list|status|log|cancel|cleanup> ...`

Inspect long-running builder work published as a remote job. Pass
`--builder <name>` for the builder that ran it.

```shell
just jobs list --builder arm-builder
nix run .#fleet -- jobs status JOB_ID --builder arm-builder
just jobs log JOB_ID --builder arm-builder --lines 100
just jobs cancel JOB_ID --builder arm-builder
just jobs cleanup --builder arm-builder --older-than 7
```

`status` reports state, exit code, start/finish times, artifact metadata, and
the remote directory. `log` reads stdout or stderr. Query the job before
retrying an interrupted build or apply, so the same operation is not run
twice.

## Host Introspection

### `just ports-tcp <host>`

Print allowed TCP ports for a host.

```shell
just ports-tcp aws-jp1
```

### `just ports-udp <host>`

Print allowed UDP ports for a host.

```shell
just ports-udp aws-jp1
```

### `just profile <host>`

Show client connection profiles from host config and secrets.

```shell
just profile aws-jp1
```

### `just age <list|read|edit|create> <target> [key=<key>]`

List, read, edit or create a top-level key in an encrypted host secret file.
`create` prompts without echoing the value or reads from stdin. If the file
is absent, it writes the first key to a new encrypted YAML using the
matching `.sops.yaml` rule. Stage that encrypted YAML for flake evaluation.

```shell
just age create example-arm.komari_agent_token
just age list example-arm
just age list example-arm key=komari_agent_token
just age edit example-arm.komari_agent_token
```

`just age read example-arm.komari_agent_token` returns the plaintext value.
Keep that output out of logs and shared transcripts.

### `just profile-kind <host> <kind>`

Show client connection profiles for one backend kind.

Supported kinds are `xray`, `hy2`, and `wireguard`.

```shell
just profile-kind aws-jp1 xray
just profile-kind aws-jp1 hy2
```

### `just lxc-switch <host>`

Switch a system-manager LXC or existing Linux host.

```shell
just lxc-switch lxc-example
```

## Secrets

### `just secret uuid`

Generate a UUID.

```shell
just secret uuid
```

### `just secret password [flags]`

Generate a random password using the flag-based fleet CLI.

`mode` is `plain` or `ss2022`.

```shell
just secret password
just secret password --length 16 --mode ss2022
```

### `just secret hex [flags]`

Generate random hex.

```shell
just secret hex
just secret hex --bytes 16
```

### `just secret randstr [flags]`

Generate a reusable random hex string. Use `--prefix /` for xHTTP paths.

```shell
just secret randstr
just secret randstr --bytes 16 --prefix /
```

### `just secret xray-shortid [flags]`

Generate an Xray Reality shortId.

```shell
just secret xray-shortid
just secret xray-shortid --bytes 8
```

### `just secret xray-reality`

Generate an Xray Reality keypair.

```shell
just secret xray-reality
```

### `just secret age`

Print an age keypair.

```shell
just secret age
```

### `just secret age-file <name>`

Create a local age key file under `local/keys` when `name` has no slash.

```shell
just secret age-file admin
```

### `just secret wireguard`

Generate a WireGuard keypair.

```shell
just secret wireguard
```

### `just secret ssh <name> [flags]`

Generate an SSH ed25519 keypair under `local/keys` when `name` has no slash.

```shell
just secret ssh admin --comment operator@example.invalid
```

### `just secret proxy`

Generate a proxy secret bundle.

```shell
just secret proxy
```

## Maintenance

### `just up`

Regenerate the private inventory `Justfile` from the fleet template.

```shell
just up
```
