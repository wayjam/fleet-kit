# Host Troubleshooting

This document covers common problems while maintaining the private host
inventory and deploying hosts.

## Changed an Option, but Nix Says It Does Not Exist

Typical error:

```text
error: The option `my.proxy.xray.inbounds' does not exist.
Definition values:
- In `/nix/store/...-source/hosts/image-example':
    {
      vless-reality = {
        ...
```

Common situation:

- `fleet-private/flake.nix` uses the public repo as a local path input:

  ```nix
  inputs.fleetkit.url = "path:/path/to/deploy/fleet-kit";
  ```

- A module option changed in `fleet-kit`.
- The host configuration in the private inventory was updated to the new option.
- `nix build`, `just image-remote-port`, or `just eval` still evaluates the old
  module snapshot.

Cause:

Nix flakes lock path inputs by `narHash`. Even local path inputs are evaluated
through the source snapshot recorded in `flake.lock`.

Check the lock file:

```shell
cd ~/deploy/fleet-private
rg -n '"fleetkit"|narHash|path' flake.lock
```

Refresh the public repo input:

```shell
nix flake update fleetkit
```

Older Nix versions:

```shell
nix flake lock --update-input fleetkit
```

Then re-evaluate:

```shell
nix eval .#nixosConfigurations.image-example.config.my.proxy.xray.inbounds.vless-reality.type
```

Rule of thumb:

- Changes under `fleet-private/hosts/...` usually do not require updating the
  `fleetkit` input.
- Changes under `fleet-kit/modules/...`, `fleet-kit/flake.nix`, or public
  template files used by the flake usually require `nix flake update fleetkit`
  from the private inventory.
- If an error path contains `/nix/store/...-source/...`, verify which flake
  snapshot is being evaluated.

## Builder Can Reach the Target Only After Its Key Is Installed

`fleet deploy <host> --builder <name>` now checks SSH from the builder to the
target before starting Colmena. This matters on the first deployment from an
older system generation: the new NixOS configuration may authorize the builder
key, while the currently running generation still does not. Add the builder's
public key through the current access path (or use a controlled temporary
bootstrap), then resume at `target-preflight`; do not rebuild the closure just
to discover that SSH authorization is missing.

## Activation Returns an Error After the New Generation Is Active

Do not immediately retry an `apply` that reports an activation error. First
check `nixos-version`, `/run/current-system`, `systemctl is-system-running`,
`systemctl --failed`, and the services this host is meant to run. NixOS
activation can switch the system profile and restart services while still
returning non-zero because a unit reload failed; distinguish that partial
activation from a failure before the new generation became active.

NixOS 26.05 changes the default D-Bus implementation to `dbus-broker` and
documents changing that implementation as a reboot-required switch inhibitor.
When upgrading across this boundary, Fleet compares the running process with
the target `services.dbus.implementation` and requires a boot-only deployment
when they differ. See
the [NixOS 26.05 release notes](https://github.com/NixOS/nixpkgs/blob/release-26.05/nixos/doc/manual/release-notes/rl-2605.section.md).

The 26.05 switch-inhibitor check compares keys present in both generations. A
25.05 system has no D-Bus inhibitor key, so the first 26.05 switch can pass that
check without comparing the old implementation. `fleet deploy <host>` therefore
probes the running D-Bus process before online activation. If it differs from
the target, use a boot-only activation and reboot manually:

```shell
just deploy <host> --builder default --activation boot
# Reboot the host through the already-confirmed access path.
just verify <host> --builder default --strict-generation --unit komari-agent.service
```

`--activation boot` sets the next-boot generation and leaves the reboot to the
operator. After a failed online `apply`, inspect the probe to see whether the
target generation became active before retrying. `just verify` checks the
running generation, boot profile, D-Bus, failed systemd units, and any
explicitly requested units. `--builder` evaluates the Colmena output from the
builder's existing snapshot and probes from that builder. Use the snapshot
from the deployment you are verifying. By default, a healthy runtime with
configuration drift reports a warning. `--strict-generation` fails on a
generation mismatch. If evaluation or SSH fails, recover observability first.

## Host File References an Untracked Secret

Typical error:

```text
error: getting status of '/nix/store/...-source/secrets/jp-proxy-01.yaml': No such file or directory
```

Cause:

Flakes evaluate files tracked by git. A sops file can exist in the working tree
but still be absent from the flake source if it has not been added.

Fix:

```shell
cd ~/deploy/fleet-private
git status --short
git add secrets/jp-proxy-01.yaml
just check
```

Apply the same rule to any secret with an explicit `sopsFile`.

If the encrypted file is absent, create its first key directly with
`just age create <host>.<key>`. If a legacy scaffold left a comment-only
file, inspect it first and remove it if it contains only scaffold comments
before creating the first encrypted key. Keep the age private key and raw
secret values outside Git and diagnostic output.

## Disko Option Does Not Exist

Typical error:

```text
error: The option `disko' does not exist
```

Cause:

The host defines `disko = { ... }` but does not import the disko module.

Fix:

```nix
imports = [
  inputs.disko.nixosModules.disko
  inputs.fleetkit.nixosModules.profiles-kvm-server
];
```

## Root Filesystem Is Defined Twice

Typical situation:

- The host has `disko.enableConfig = true`.
- The host also defines `fileSystems."/"` manually.

Cause:

Disko generates `fileSystems."/"` from the partition with `mountpoint = "/"`.
A second manual root filesystem definition can conflict with it.

Fix:

Use one source of truth. For image and disko hosts, prefer the disko-generated
filesystem configuration.

## Duplicate GRUB Devices

Typical error:

```text
You cannot have duplicated devices in mirroredBoots
```

Common cause:

A BIOS/GRUB + GPT disko configuration already defines the boot disk, while the
host also sets:

```nix
boot.loader.grub.devices = ["/dev/vda"];
```

Fix:

Remove the duplicate manual GRUB device setting unless the host has a specific
bootloader reason to keep it.

## Build Fails on macOS With x86_64-linux Required

Typical error:

```text
a 'x86_64-linux' ... is required ... but I am a 'aarch64-darwin'
```

Cause:

The controller machine is macOS, but the target NixOS system or disko image is
`x86_64-linux`.

Options:

- Set `buildOnTarget = true` for normal Colmena deployments.
- Use a Linux remote builder.
- Use `nixos-anywhere` so the target host performs the Linux installation.
- For disk images, build on Linux or use a configured remote builder.

## Host and Builder Architectures Differ

Compare `uname -m` on the provider OS, the declared host system, and the
builder's Nix system. `aarch64` maps to `aarch64-linux` and `x86_64` maps to
`x86_64-linux`. First evaluate the host from the private inventory, then run
the second block on the chosen Linux builder.

```shell
nix eval --raw .#nixosConfigurations.example-arm.pkgs.stdenv.hostPlatform.system
```

```shell
uname -m
nix eval --impure --expr builtins.currentSystem
```

For the infect bootstrap, select a builder of the matching Linux system.
An x86 builder can connect to an ARM target while still producing an x86
migration closure. For an ARM fresh install, check the configured Disko
device and the target's UEFI firmware as part of install preflight.

## Temporary Linux Remote Builder

Use this when a Linux VPS, rescue system, or temporary VM should build
`x86_64-linux` artifacts for a macOS controller.

Install multi-user Nix on the builder:

```shell
curl --proto '=https' --tlsv1.2 -L https://nixos.org/nix/install | sh -s -- --daemon
```

Minimal dependencies on small distributions:

```shell
apt-get update
apt-get install -y curl xz-utils sudo
```

Load the Nix environment if needed:

```shell
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh
```

Verify the builder:

```shell
nix --version
nix eval --impure --expr builtins.currentSystem
```

Expected system:

```text
"x86_64-linux"
```

Recommended `/etc/nix/nix.conf` for a temporary root builder:

```text
experimental-features = nix-command flakes
trusted-users = root
substituters = https://cache.nixos.org https://nix-community.cachix.org
trusted-public-keys = cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY= nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs=
```

Restart the daemon:

```shell
systemctl restart nix-daemon
```

Check KVM:

```shell
test -e /dev/kvm && echo kvm-ok || echo no-kvm
```

For multi-user Nix, build users also need KVM access:

```shell
getent group kvm
sudo -u nixbld1 test -r /dev/kvm -a -w /dev/kvm && echo nixbld-kvm-ok || echo nixbld-no-kvm
```

If needed:

```shell
for user in $(getent passwd | cut -d: -f1 | grep '^nixbld'); do
  usermod -aG kvm "$user"
done
systemctl restart nix-daemon
```

Verify from the private inventory:

```shell
cd ~/deploy/fleet-private
just builder-ping-port 2222 root@203.0.113.10 /Users/you/.ssh/id_ed25519
just builder-dry-run-port image-example 2222 root@203.0.113.10 /Users/you/.ssh/id_ed25519
```

Then build:

```shell
just image-remote-port image-example 2222 root@203.0.113.10 /Users/you/.ssh/id_ed25519
```

## Remote Builder Has Matching Features but Nix Still Finds No Machine

Typical error:

```text
Failed to find a machine for remote build!
required (system, features): (x86_64-linux, [])
1 available machines:
([x86_64-linux], 1, [], [])
```

If the required features match the listed builder, the last line can be
misleading. The local Nix daemon may not be able to SSH into the builder.

Important distinction:

- `nix store info --store ssh-ng://root@203.0.113.10:2222` may use the current
  shell user.
- `nix build --builders ...` may be started by the local Nix daemon.
- The daemon may not inherit `NIX_SSHOPTS`.
- Older Nix versions may not handle `ssh-ng://user@host:port` as expected.
- The daemon may not have access to the same SSH key as the current user.

Check the local Nix version:

```shell
nix --version
```

Test the store URI:

```shell
nix store info --store ssh-ng://root@203.0.113.10:2222
```

Prefer passing an explicit SSH key in the builder recipe:

```shell
cd ~/deploy/fleet-private
just builder-ping-port 2222 root@203.0.113.10 /Users/you/.ssh/id_ed25519
just builder-dry-run-port image-example 2222 root@203.0.113.10 /Users/you/.ssh/id_ed25519
just image-remote-port image-example 2222 root@203.0.113.10 /Users/you/.ssh/id_ed25519
```

Equivalent builder machine spec:

```text
ssh-ng://root@203.0.113.10:2222 x86_64-linux /Users/you/.ssh/id_ed25519 1 1 - -
```

Minimal remote build test:

```shell
nix build --no-link \
  --builders "ssh-ng://root@203.0.113.10:2222 x86_64-linux /Users/you/.ssh/id_ed25519 1 1 - -" \
  --option builders-use-substitutes true \
  --max-jobs 0 \
  --impure --expr '(with import <nixpkgs> { system = "x86_64-linux"; }; runCommand "remote-builder-test" {} "uname -m > $out")'
```

If the log shows building on the remote store, the SSH path and daemon
scheduling are working.

## KVM Feature Is Actually Missing

Typical error:

```text
required (system, features): (x86_64-linux, [kvm])
1 available machines:
([x86_64-linux], 1, [], [])
```

Cause:

`system.build.diskoImages` uses a VM and requires a builder with the `kvm`
feature.

Check the builder:

```shell
ssh -p 2222 root@203.0.113.10 'test -e /dev/kvm && echo kvm-ok || echo no-kvm'
```

If KVM exists, the builder machine spec must include `kvm`:

```text
ssh-ng://root@203.0.113.10:2222 x86_64-linux /Users/you/.ssh/id_ed25519 1 1 kvm -
```

If KVM is not available, use the script fallback:

```shell
just image-script-remote-port image-example 2222 root@203.0.113.10 768 /root/disko-image-example /Users/you/.ssh/id_ed25519
```

This builds `system.build.diskoImagesScript` and runs it on the remote host.
QEMU falls back to TCG, which is slower but does not require KVM.

## Remote Build Fails With Invalid Public Key

Typical error:

```text
error: public key is not valid
```

Cause:

The builder has an invalid `trusted-public-keys` entry in `/etc/nix/nix.conf`.

Check the builder:

```shell
ssh -p 2222 root@203.0.113.10 \
  'nix show-config | grep -E "substituters|trusted-public-keys|trusted-users"'
```

Common valid values:

```text
substituters = https://cache.nixos.org https://nix-community.cachix.org
trusted-public-keys = cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY= nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs=
trusted-users = root
```

Restart the builder daemon after changes:

```shell
systemctl restart nix-daemon
```

## Custom SSH Port Does Not Work With Remote Build

For older Nix versions or daemon-driven builds, use a daemon-visible SSH alias
instead of relying on `NIX_SSHOPTS`.

On macOS, configure root's SSH client:

```shell
sudo mkdir -p /var/root/.ssh
sudo chmod 700 /var/root/.ssh
sudo $EDITOR /var/root/.ssh/config
```

Example:

```sshconfig
Host linux-builder
  HostName 203.0.113.10
  User root
  Port 2222
  StrictHostKeyChecking accept-new
```

If root needs a separate key:

```shell
sudo ssh-keygen -t ed25519 -f /var/root/.ssh/nix-builder -N ''
sudo cat /var/root/.ssh/nix-builder.pub
```

Add the public key to the builder's `/root/.ssh/authorized_keys`, then add:

```sshconfig
  IdentityFile /var/root/.ssh/nix-builder
```

Verify daemon-side SSH:

```shell
sudo ssh linux-builder nix --version
```

Use the alias:

```shell
cd ~/deploy/fleet-private
just image-remote image-example linux-builder
```


## Provider Root SSH Runs a Forced Command

Public-key authentication can succeed while cloud-init or sshd runs a
forced command that tells the client to log in as the provider user. Check that
SSH actually executes the requested command. For `fleet install`, use an
unrestricted root login or a provider login with a working shell and
noninteractive root `sudo`.

```shell
ssh -p 22 root@203.0.113.20 'id -u'
ssh -p 22 ubuntu@203.0.113.20 'sudo -n id -u'
```

The appropriate login returns `0`. Pass it to `install --ssh-target`. The
installer and final NixOS use the root login on their respective ports.
`fleet infect` needs unrestricted root SSH to the current provider OS.

## Diagnose a Boot Failure From Serial

Start with a fresh capture from the provider serial console and identify the
last stage reached. OCI console history includes early boot output. Use an
interactive serial connection if you need to watch a new boot or log in.
On OCI ARM, check that the installed system sends kernel output to `ttyAMA0`
and configures a serial getty when console login is required. Redact private
IDs, addresses and secrets from serial logs before sharing them. See [OCI console history](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/displayingconsole.htm).

### UEFI stops before loading NixOS

From the provider OS or rescue environment, use `lsblk -f` and
`findmnt --mountpoint /boot` or `findmnt --mountpoint /boot/efi` to locate the
root filesystem and ESP. For an offline disk mounted under `/mnt`, check the
mounts under `/mnt/boot` or `/mnt/boot/efi`. If `/boot` is missing or empty,
check the mounts before reinstalling the bootloader. The ESP must be mounted
where the bootloader expects it. Check that it contains the EFI loader for
the target architecture (`BOOTAA64.EFI` on ARM or `BOOTX64.EFI` on x86 when
using the removable path) and that the intended generation's boot files exist.

A systemd userspace soft reboot skips firmware, so use a firmware reboot to
verify a change to the EFI boot path. If a guest reboot stalls, capture serial
output before an authorized provider reboot or power cycle. Check for fresh
UEFI and kernel output and verify the guest boot. [OCI instance actions](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/instance/action.html)

### NixOS loads but provider OS services still run

On NixOS 26.05, the default systemd initrd skips classic lustrate. An
unconsumed `/etc/NIXOS_LUSTRATE` and missing `/old-root` can explain why
Debian or Ubuntu units remain and the new SSH services fail. Check the
migration generation and disk state before another reboot or cleanup. The
scripted initrd setting belongs in the first-boot migration configuration. [NixOS-Infect Host Flow](./infect-host-flow.md#host-requirements)

### NixOS reaches userspace but SSH is unavailable

Check `sshd`, the listening socket and firewall from the guest console, then
verify external network rules and any port forwarding. [SSH endpoints by stage](#colmena-cannot-connect-after-installation)

OCI agent plugin `RUNNING` can be stale after a boot attempt. A Run Command
execution in `ACCEPTED` has yet to prove that the guest executed it. Check the
specific command's execution, exit code, and expected output before using it
as evidence. If the result is unavailable, use serial evidence or a verified
SSH session. See [OCI Run Command](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/runningcommands.htm).

## Recover an OCI Instance by Replacing Its Boot Source

In the verified ARM recovery, the OCI `UpdateInstance` API replaced the boot
source with a compatible image while preserving the old boot volume. This
causes downtime. Confirm authorization for the exact instance and source image,
check the OCI profile and region, and record the instance OCID, VNIC and IP
addresses, current boot volume, and private recovery references before the
change. OCI documents image compatibility and IAM requirements. [OCI boot-volume replacement](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/replacingbootvolume.htm)

Set the variables below privately. The example changes the selected instance's
boot source and retains its previous volume. The volume size in the observed
recovery was 150 GiB. Choose the size for the instance you're recovering.

```shell
oci --config-file "$oci_config_path" compute instance \
  update-instance-update-instance-source-via-image-details \
  --instance-id "$instance_ocid" \
  --source-details-image-id "$recovery_image_ocid" \
  --source-details-is-preserve-boot-volume-enabled true \
  --source-details-boot-volume-size-in-gbs "$boot_volume_size_gib" \
  --update-operation-constraint ALLOW_DOWNTIME \
  --wait-for-state RUNNING
```

Verify the result with fresh OCI queries and guest access. `oci compute
instance get` confirms the instance OCID, `oci compute instance list-vnics`
confirms the VNIC and IP, and `oci compute boot-volume-attachment list` shows
the active boot-volume attachment. The observed recovery kept the same
instance and IP and showed the new boot volume `ATTACHED`. Confirm the new
guest's SSH host fingerprint through a trusted path and check SSH on the
provider port before starting another installation. [OCI CLI image-source update](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/instance/update-instance-update-instance-source-via-image-details.html)

Keep the preserved volumes until the replacement is healthy and the operator
explicitly authorizes cleanup of specific old volume OCIDs. Check each volume
and its attachment state by OCID. The old volumes in this recovery were
`AVAILABLE` and unattached. If an old volume is still attached for recovery,
unmount it, confirm the matching old attachment is in the approved scope,
detach it, and wait for detach to complete. Keep the active boot volume and
any recovery backup outside the deletion scope. For each approved, unattached
old boot volume, delete by its exact OCID and wait for `TERMINATED`.

```shell
oci --config-file "$oci_config_path" bv boot-volume delete \
  --boot-volume-id "$confirmed_old_boot_volume_ocid" \
  --wait-for-state TERMINATED
```

After cleanup, confirm that the replacement boot volume is still attached and
the instance remains healthy. [OCI CLI boot-volume deletion](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/bv/boot-volume/delete.html)

## Colmena Cannot Connect After Installation

Check the SSH endpoint for the current stage. The provider OS uses the
initial user and port from `--ssh-target`. `fleet install` uses root on the
installer port (`--post-kexec-ssh-port`, default `22`) between kexec and the
final reboot. The installed system and Colmena use the final NixOS endpoint,
usually root on `2234`. An open SSH port can belong to the wrong environment.
Check `/etc/os-release` and the system profile before resuming a phase. The
kexec installer reports `VARIANT_ID=installer` in `/etc/os-release`.

```shell
ssh -p 2234 root@203.0.113.20 'nixos-version; readlink -f /run/current-system'
```

Check that `deployment.targetPort` matches `my.server.ssh.port` for direct
SSH, and check the guest firewall, OCI network rules, authorized keys, and
any provider NAT mappings. For a builder-based deployment, test access from
the builder as well as the controller.

Inspect declared ports:

```shell
just ports-tcp jp-proxy-01
just ports-udp jp-proxy-01
```

## References

- [Nix manual: Installing a Binary Distribution](https://nixos.org/manual/nix/stable/installation/installing-binary)
- [Nix manual: Multi-User Mode](https://nixos.org/manual/nix/stable/installation/multi-user)
- [nix.dev: Distributed Builds](https://nix.dev/tutorials/nixos/distributed-builds-setup.html)
- [Nix manual: Remote Builds](https://nix.dev/manual/nix/2.18/advanced-topics/distributed-builds)
