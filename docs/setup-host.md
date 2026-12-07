# New Host Setup

Register the host in the private inventory, run the separately authorized
installation if the OS needs replacing, then verify the running system after
boot or deployment. Inventory evaluation establishes what Fleet can deploy.
Runtime verification establishes what the host actually runs.

Example host used below:

```text
Host name: jp-proxy-01
IP: 203.0.113.10
Current SSH port: 22
Target NixOS SSH port: 2234
Initial user: root
```

Replace all names, addresses, ports, domains, and service values with real
private inventory values.

## 1. Confirm Initial SSH Access

Password login:

```shell
ssh root@203.0.113.10
```

Key login on port 22:

```shell
ssh -p 22 root@203.0.113.10
```

Key login on a custom provider port:

```shell
ssh -p 12345 root@203.0.113.10
```

Confirm command execution and privileges before starting an installation.
You can register and evaluate the inventory before SSH is available. If the
provider key triggers a root forced command, use the supported provider login
and check `sudo -n id -u` returns `0` before a fresh install. See [SSH access troubleshooting](./host-troubleshooting.md#provider-root-ssh-runs-a-forced-command).

## 2. Create the Host Configuration

Work in the private inventory:

```shell
cd ~/deploy/fleet-private
```

Scaffold and register a proxy host with its final NixOS SSH endpoint.

```shell
just inventory-add-host jp-proxy-01 --kind proxy \
  --target-host 203.0.113.10 --target-port 2234
```

For a general ARM server with optional Komari monitoring, use the server scaffold.

```shell
just inventory-add-host example-arm --kind server --system aarch64-linux \
  --target-host 203.0.113.20 --target-port 2234
```

`--system` accepts `x86_64-linux` or `aarch64-linux` and defaults to the
inventory's system when omitted. `--kind` accepts `server`, `proxy`, or
`image`. Before building a server, fill in
`hosts/<name>/hardware-configuration.nix` with its actual filesystems,
bootloader, and EFI system partition (ESP) where applicable. Add Disko
configuration for a fresh `fleet install`. For an in-place infect conversion,
use the existing filesystems and boot mode.

Edit the host file:

```shell
$EDITOR hosts/jp-proxy-01/default.nix
```

This KVM proxy example uses BIOS GRUB on x86. On UEFI systems, declare the actual ESP mount and use a UEFI bootloader.

```nix
{
  config,
  inputs,
  pkgs,
  ...
}: let
  myvars = import ../../vars {inherit (pkgs) lib;};
in {
  imports = [
    inputs.sops-nix.nixosModules.sops
    inputs.fleetkit.nixosModules.profiles-kvm-server

    # Import optional service modules only when this host uses them.
    inputs.fleetkit.nixosModules.proxy-xray
    inputs.fleetkit.nixosModules.proxy-realm
    inputs.fleetkit.nixosModules.monitoring-komari-agent
    inputs.fleetkit.nixosModules.vpn-wireguard
  ];

  system.stateVersion = "25.05";

  fileSystems."/" = {
    device = "/dev/disk/by-label/nixos";
    fsType = "ext4";
  };
  boot.loader.grub.devices = ["/dev/sda"];

  users.mutableUsers = false;
  users.users = {
    root.openssh.authorizedKeys.keys = myvars.sshAuthorizedKeys;
    admin = {
      isNormalUser = true;
      extraGroups = ["wheel"];
      openssh.authorizedKeys.keys = myvars.sshAuthorizedKeys;
      shell = pkgs.zsh;
    };
  };
  programs.zsh.enable = true;

  my.server.ssh = {
    port = 2234;
    authorizedKeys = myvars.sshAuthorizedKeys;
    authorizedKeyUsers = ["root" "admin"];
  };

  sops.defaultSopsFile = ../../secrets/jp-proxy-01.yaml;
  sops.secrets.xray_uuid = {};
  sops.secrets.xray_reality_private_key = {};
  sops.secrets.xray_xhttp_path = {};
  sops.secrets.xray_ss2022_password = {};
  sops.secrets.komari_agent_token = {};
  sops.secrets.wg_private_key = {};
}
```

Check the real disk name on the host or rescue system:

```shell
lsblk
```

Common disk names are `/dev/vda`, `/dev/sda`, and `/dev/nvme0n1`.

## 3. Enable Optional Services

Enable only the services used by the host.

Xray example:

```nix
my.proxy.xray = {
  enable = true;
  inbounds.vless-reality = {
    type = "vless";
    listenPort = 443;
    uuidFile = config.sops.secrets.xray_uuid.path;
    flow = "xtls-rprx-vision";
    transport = "xhttp";
    xhttp.pathFile = config.sops.secrets.xray_xhttp_path.path;
    reality = {
      enable = true;
      privateKeyFile = config.sops.secrets.xray_reality_private_key.path;
      dest = "www.example.com:443";
      serverNames = ["www.example.com"];
      shortIds = ["0123456789abcdef"];
    };
  };

  inbounds.ss2022 = {
    type = "shadowsocks";
    listenPort = 8443;
    method = "2022-blake3-aes-128-gcm";
    passwordFile = config.sops.secrets.xray_ss2022_password.path;
    network = "tcp,udp";
  };
};
```

Realm forwarding example:

```nix
my.proxy.realm = {
  enable = true;
  forwards.ssh-relay = {
    listenPort = 10022;
    remote = "127.0.0.1:22";
    protocol = "tcp";
  };
};
```

Komari agent example:

```nix
my.monitoring.komariAgent = {
  enable = true;
  endpoint = "https://komari.example.com";
  tokenFile = config.sops.secrets.komari_agent_token.path;
};
```

If the monitoring endpoint is private, use `endpointFile` with a runtime
secret path, such as `config.sops.secrets.komari_agent_endpoint.path`, in place
of the literal `endpoint`. Use `tokenFile` for the token.

WireGuard example:

```nix
my.vpn.wireguard = {
  enable = true;
  interfaces.wg0 = {
    ips = ["10.7.0.1/24"];
    listenPort = 51820;
    privateKeyFile = config.sops.secrets.wg_private_key.path;
    peers = [
      {
        publicKey = "peer-public-key";
        allowedIPs = ["10.7.0.2/32"];
        persistentKeepalive = 25;
      }
    ];
  };
};
```

## 4. Add Secrets When the Host Uses SOPS

The scaffold leaves the secrets file for you to create when the host needs
it. Configure the private inventory's `.sops.yaml` creation rule and age
recipients. The first `age create` writes encrypted YAML from a hidden prompt
or stdin. If a legacy comment-only scaffold file exists, inspect it and
remove it if it contains only scaffold comments before creating the first key.

```shell
just age create jp-proxy-01.komari_agent_token
git add secrets/jp-proxy-01.yaml
just age list jp-proxy-01
```

Use the `host.key` form above or `just age create jp-proxy-01 key=komari_agent_token`.
To generate a value directly into the helper without displaying it, use a pipe.

```shell
just secret uuid | just age create jp-proxy-01.xray_uuid
```

Use `just age edit <host>.<key>` to update an existing key. Keep private age
keys, decrypted values, and credential files outside Git, console transcripts,
and provider command output. Stage only the encrypted YAML in the private
inventory.

Node decryption keys are distinct from the operator key. `fleet install` and
`fleet infect` copy the host's node identity to `/etc/sops/age/key.txt`, and
`fleet image` injects the same file into the image. Map a host to its own key
in `fleet.toml`; unmapped hosts keep using `paths.node_age_key`:

```toml
[paths.node_age_keys]
jp-proxy-01 = "local/keys/jp-proxy-01.agekey"
```

A mapped file that is missing is an error; it never falls back to the shared
key. Management commands prefer `local/keys/admin.agekey` when no
`SOPS_AGE_KEY_FILE`, `SOPS_AGE_KEY`, or `SOPS_AGE_KEY_CMD` is set.

If a service needs a separate sops file, keep `defaultSopsFile` for most values
and override only that secret:

```nix
sops.defaultSopsFile = ../../secrets/jp-proxy-01.yaml;

sops.secrets.komari_agent_token = {
  sopsFile = ../../secrets/komari.yaml;
  key = "token";
};
```

Stage every SOPS file referenced by a host so that Git-backed flake evaluation
can see it, including any file set by `sopsFile`.

## 5. Review the Inventory Entry

The scaffold adds the deployment entry to `hosts/default.nix`. Confirm that
`deployment.targetHost`, `targetPort`, and `targetUser` match installed NixOS,
and that the port matches `my.server.ssh.port` unless the provider maps it
through NAT. Record the provider OS SSH endpoint separately. Set
`buildOnTarget = true` if the target will build its own closure. For remote
deployment, if the selected builder will build the closure, confirm that it
supports the host's system. Import service modules in the host module.

## 6. Validate Locally

Stage the host files and inventory entry in the private repo, then check that
Fleet can see and evaluate them.

```shell
git add hosts/jp-proxy-01 hosts/default.nix
just inventory-list
just inventory-doctor
just eval
```

Inspect declared firewall ports:

```shell
just ports-tcp jp-proxy-01
just ports-udp jp-proxy-01
```

## Scenario A: Build an Image, dd It, Then Manage With Colmena

Use this when the provider offers rescue mode and wiping the target disk is
acceptable.

Create one host only. The same host key can be used for image generation,
`nixos-anywhere`, and later Colmena deployment.

Copy the image template:

```shell
cd ~/deploy/fleet-private
cp -R ../fleet-kit/templates/fleet-inventory/hosts/image-example hosts/jp-proxy-01
```

Register the host with `image = true`:

```nix
jp-proxy-01 = {
  image = true;
  path = ./jp-proxy-01;

  deployment = {
    targetHost = "203.0.113.10";
    targetPort = 2234;
    targetUser = "root";
    buildOnTarget = true;
    tags = ["proxy" "image" "jp"];
  };
};
```

Minimal disko image shape:

```nix
imports = [
  inputs.disko.nixosModules.disko
  inputs.fleetkit.nixosModules.profiles-kvm-server
];

disko = {
  enableConfig = true;
  devices.disk.main = {
    device = "/dev/vda";
    type = "disk";
    imageSize = "6G";
    content = {
      type = "gpt";
      partitions = {
        bios_boot = {
          size = "1M";
          type = "EF02";
          priority = 0;
        };
        root = {
          name = "NIXROOT";
          size = "100%";
          content = {
            type = "filesystem";
            format = "ext4";
            mountpoint = "/";
          };
        };
      };
    };
  };
};
```

When `disko.enableConfig = true`, do not also define `fileSystems."/"` for the
same root filesystem. Disko generates it from `mountpoint = "/"`.

Build locally on Linux:

```shell
just image jp-proxy-01
```

Build on a Linux remote builder:

```shell
just image-remote-port jp-proxy-01 2234 root@builder-ip /Users/you/.ssh/id_ed25519
```

If the builder has no `/dev/kvm`, use the script fallback:

```shell
just image-script-remote-port jp-proxy-01 2234 root@builder-ip 768 /root/disko-jp-proxy-01 /Users/you/.ssh/id_ed25519
```

Recommended `imageSize` values:

- `4G`: minimal proxy hosts.
- `6G`: default for most small hosts.
- `8G`: safer when Caddy, extra tools, or more services are included.

## Scenario B: Install Directly With nixos-anywhere

Use this when the host can boot the provider OS or rescue system and SSH is
available. `fleet install` adds target preflight, optional Debian/Ubuntu
`kexec-tools` preparation, secure age-key injection, per-phase resume markers,
local logs/failure probes, and final SSH plus configuration health verification.

Run a non-destructive dry-run first:

```shell
cd ~/deploy/fleet-private
just install jp-proxy-01 \
  --ssh-target root@203.0.113.10:12345 \
  --dry-run
```

For ARM, the default build mode is remote and kexec uses the syscall. This
example gives the provider login explicitly. It must have a real SSH shell
and noninteractive root `sudo`; unrestricted root SSH also works.

ARM install preflight also checks the Disko device, UEFI firmware, root SSH
key configuration, and serial recovery. Set up `console=ttyAMA0`, the
`serial-getty@ttyAMA0` service, and the root console login before installing.
Keep recovery credentials in the private inventory's secret workflow.

```shell
just install example-arm \
  --ssh-target ubuntu@203.0.113.20:22 \
  --build-on remote \
  --kexec-syscall \
  --backup-ref 'oci://<boot-volume-backup-id>' \
  --dry-run
```

Run only the read-only preflight before preparing the target:

```shell
just install jp-proxy-01 \
  --ssh-target root@203.0.113.10:12345 \
  --stop-after preflight
```

The preflight defaults to requiring 4096 MiB of target RAM. Override the
conservative threshold with `--min-memory-mib <MiB>`; use `0` to disable this
check. Lowering or disabling it does not make a low-memory installation safe:
kexec or the installer may still run out of memory and leave the host
unreachable.

Preparation is limited to installing `kexec-tools` on Debian/Ubuntu and does
not erase the disk. The flow then tracks `kexec`, `disko`, and `install` as
separate nixos-anywhere phases; `disko` erases the target disk. A real run must
record the provider backup reference via `--backup-ref`, or explicitly accept
the absence of a recovery point with `--allow-no-backup`. Review the target,
disk, dry-run, and recovery path within the authorized scope before using
`--yes`. `--ssh-target` selects the provider OS login and port. The installer
uses root on port 22 by default (`--post-kexec-ssh-port`), and verification
uses root on the final NixOS SSH port from the host configuration.

When a phase fails, inspect `.fleet/logs/install-<host>/` and resume with the
same backup flag, for example:

```shell
just install example-arm \
  --ssh-target ubuntu@203.0.113.20:22 \
  --backup-ref 'oci://<boot-volume-backup-id>' \
  --resume --from-stage install --yes
```

The runner never offers `continue` for a destructive phase. It will only offer
destructive retry with `--retry-destructive`; selecting it first probes the
phase's SSH endpoint, saves fresh failure state, and requires typing the stage
name again before repeating the operation.

If SSH disappears, inspect serial output and establish which system booted
before resuming. See [boot and OCI recovery](./host-troubleshooting.md#diagnose-a-boot-failure-from-serial).

## Scenario C: Convert Provider Debian With nixos-infect

Use this when the provider can boot Debian or Ubuntu and root SSH works, but
`nixos-anywhere` kexec runs out of memory or raw disk images are too hard to
debug without VNC.

Use a normal deployed `server` or `proxy` entry with the provider disk's root
UUID and boot layout. Review the plan with the current provider SSH port and
the target's architecture on the selected builder.

```shell
just infect jp-proxy-01 --ssh-target root@203.0.113.10:2222 \
  --builder x86-builder --dry-run
```

The authorized flow boots a minimal NixOS migration system, waits for SSH on
the configured NixOS port, deploys the full Colmena configuration, then checks
health before cleanup.

See [infect-host-flow.md](./infect-host-flow.md) for the complete stage and
recovery reference.

## Scenario D: Manage a Non-NixOS LXC Host

Use this for LXC or other non-NixOS hosts where replacing the OS is not the
goal.

1. Install Nix on the host.
2. Import `fleetkit.systemManagerModules.lxc-host` in the private inventory.
3. Use system-manager to activate the host profile.

Keep service expectations conservative on LXC. Kernel, firewall, WireGuard,
and systemd behavior may be constrained by the provider.

## Scenario E: NAT or Provider Port Mapping

For NAT hosts, declare internal service ports in Nix and record provider port
mapping in the private host file or private notes.

Example:

```text
Provider public TCP 31022 -> host TCP 22
Provider public TCP 31443 -> host TCP 443
```

Do not put real provider mappings in the public repository.

## Verify After Installation and Deployment

Confirm SSH on the final port after installation. Once the full configuration
is deployed, check runtime health against the intended Colmena output. For a
builder-based deployment, use the same builder and deployed inventory snapshot.

```shell
just verify jp-proxy-01 --builder x86-builder --strict-generation \
  --unit xray.service --unit komari-agent.service
```

Omit `--builder` for a deployment from the local inventory. Specify only the
units this host needs. Strict verification checks the expected generation as
well as the running system profile, D-Bus and systemd unit health. Review the
SSH or runtime evidence before repeating an install or deployment. See [Host Troubleshooting](./host-troubleshooting.md).
