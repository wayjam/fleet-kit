"""`fleet deploy <target>` and `fleet deploy-all`.

With ``--builder``: sync the local worktree to the remote builder and apply
from there (merges the old ``deploy-remote`` recipe).

Remote-builder deploy is split into stages for resume / retry / interactivity:
  sync → lock → apply
"""

import fcntl
import json
import shlex
import subprocess
import sys
from types import SimpleNamespace
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from builder import (
    apply_builder_overrides,
    builder_config,
    lock_fleetkit_on_builder,
    remote_nix_expr,
    ssh_args,
    sync_to_builder,
)
from common import capture, die, run
from console import status as format_status
from nix import colmena_cmd, eval_host_raw, host_deployment, nixos_host_names
from orchestrator import RunContext, Stage, StageRunner, make_context
from target import normalize_ssh_target
from remote_job import poll_remote_job, start_remote_job, wait_remote_job


# ---------------------------------------------------------------------------
# Stage implementations
# ---------------------------------------------------------------------------


def _stage_sync(ctx: RunContext) -> None:
    builder = ctx.data["builder"]
    sync_to_builder(ctx.config, builder)


def _stage_lock(ctx: RunContext) -> None:
    builder = ctx.data["builder"]
    lock_fleetkit_on_builder(ctx.config, builder)


def _override_deployment(deployment, endpoint):
    if not endpoint:
        return deployment
    default_user = deployment.get("targetUser") or "root"
    configured_host = deployment.get("targetHost") or ""
    if "@" in configured_host:
        default_user = configured_host.rsplit("@", 1)[0]
    user, host, port, _ = normalize_ssh_target(
        endpoint,
        default_user=default_user,
        default_port=deployment.get("targetPort") or 22,
    )
    return {"targetHost": host, "targetUser": user, "targetPort": port}


def _nix_string(value):
    return json.dumps(value, ensure_ascii=False).replace("${", r"\${")


def _hive_override(ctx):
    deployment = ctx.data.get("ssh_override")
    if deployment is None:
        return None
    node = _nix_string(ctx.data["deploy_target"])
    fields = " ".join(
        f"{key} = force {_nix_string(value) if isinstance(value, str) else value};"
        for key, value in deployment.items()
    )
    return (
        '{ outputs = { self }: let '
        'flake = builtins.getFlake (builtins.getEnv "FLEET_INVENTORY_PATH"); hive = flake.colmena; '
        'force = content: { _type = "override"; priority = 50; inherit content; }; '
        f'in {{ colmena = hive // {{ {node} = {{ imports = [ hive.{node} ]; deployment = {{ {fields} }}; }}; }}; }}; }}'
    )


@contextmanager
def _local_colmena_command(ctx):
    command = colmena_cmd()
    hive = _hive_override(ctx)
    if hive is None:
        yield command
        return
    with TemporaryDirectory(prefix="fleet-colmena-") as directory:
        path = Path(directory) / "flake.nix"
        path.write_text(hive)
        yield ["env", f"FLEET_INVENTORY_PATH={Path.cwd()}", *command[:-1], str(path)]


def _remote_colmena_script(config, builder, args, *, hive=None):
    inventory_name = config.get("repos", {}).get("inventory_name", "fleet-inventory")
    inventory = shlex.quote(f"{builder['remote_root']}/{inventory_name}")
    command = colmena_cmd()[1:]
    prefix = f'cd {inventory}; remote_nix={remote_nix_expr(builder)}; '
    if hive is None:
        return prefix + '"$remote_nix" ' + shlex.join([*command, *args])
    return (
        prefix + 'tmp=$(mktemp -d); trap \'rm -rf -- "$tmp"\' EXIT; '
        f"export FLEET_INVENTORY_PATH=\"$PWD\"; printf '%s\\n' {shlex.quote(hive)} > \"$tmp/flake.nix\"; "
        f'"$remote_nix" {shlex.join(command[:-1])} "$tmp/flake.nix" {shlex.join(args)}'
    )


def _colmena_node(ctx, host):
    name = json.dumps(host, ensure_ascii=False).replace("${", r"\${")
    expression = (
        f"{{ nodes, ... }}: let c = nodes.{name}.config; in {{ "
        "generation = toString c.system.build.toplevel; "
        "dbus = c.services.dbus.implementation; "
        "deployment = { inherit (c.deployment) targetHost targetUser targetPort; }; }"
    )
    args = ["eval", "-E", expression]
    builder = ctx.data.get("builder")
    if builder:
        script = _remote_colmena_script(ctx.config, builder, args, hive=_hive_override(ctx))
        output = capture([*ssh_args(builder), "set -eu; " + script])
    else:
        with _local_colmena_command(ctx) as command:
            output = capture([*command, *args])
    node = json.loads(output)
    if not node["generation"] or node["dbus"] not in {"dbus", "broker"}:
        raise RuntimeError("cannot determine the expected system generation or D-Bus implementation")
    return node


def _stage_target_ssh_preflight(ctx: RunContext) -> None:
    """Verify the builder can reach the target before building/applying."""
    deployment = ctx.data.get("ssh_override") or host_deployment(ctx.data["deploy_target"])
    _target_output(ctx, deployment, "true")


def _target_probe_command(target_user, target_host, target_port, script):
    target = target_host if target_user is None else f"{target_user}@{target_host}"
    port_args = [] if target_port is None else ["-p", str(target_port)]
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        "-o", "ConnectionAttempts=1",
        *port_args,
        "--",
        target,
        script,
    ]


def _dbus_probe_script():
    return (
        "set -eu; pid=$(systemctl show dbus.service -p MainPID --value 2>/dev/null || true); "
        "exe=unknown; impl=unknown; configured_exe=unknown; configured_impl=unknown; "
        "case $pid in ''|0|*[!0-9]*) ;; *) "
        "exe=$(readlink -f /proc/$pid/exe 2>/dev/null || true); "
        "case $exe in *dbus-broker-launch) impl=broker ;; *dbus-daemon) impl=dbus ;; esac ;; esac; "
        "unit_exec=$(systemctl show dbus.service -p ExecStart --value 2>/dev/null || true); "
        "configured_exe=$(printf '%s' \"$unit_exec\" | sed -n 's/.*path=\\([^ ;}]*\\).*/\\1/p'); "
        "configured_exe=$(readlink -f \"$configured_exe\" 2>/dev/null || true); "
        "case $configured_exe in *dbus-broker-launch) configured_impl=broker ;; *dbus-daemon) configured_impl=dbus ;; esac; "
        "printf 'running_dbus=%s\\n' \"$impl\"; printf 'running_dbus_exe=%s\\n' \"$exe\"; "
        "printf 'configured_dbus=%s\\n' \"$configured_impl\"; printf 'configured_dbus_exe=%s\\n' \"$configured_exe\""
    )


def _target_output(ctx, deployment, script):
    target_host = deployment.get("targetHost")
    if not target_host:
        raise RuntimeError("the Colmena node has no deployment.targetHost for SSH probes")
    target_user = deployment.get("targetUser", "root")
    if "@" in target_host:
        target_user, target_host = target_host.rsplit("@", 1)
    target_port = deployment.get("targetPort")
    command = _target_probe_command(target_user, target_host, target_port, script)
    if ctx.data.get("builder"):
        builder = ctx.data["builder"]
        result = subprocess.run(
            [*ssh_args(builder), " ".join(shlex.quote(part) for part in command) + " || exit 1"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 255:
            raise RuntimeError(f"controller → builder '{builder['name']}' SSH failed: {result.stderr.strip()}")
        source = f"builder '{builder['name']}'"
    else:
        result = subprocess.run(command, capture_output=True, text=True)
        source = "controller"
    if result.returncode != 0:
        raise RuntimeError(f"{source} → target {target_host} SSH probe failed: {result.stderr.strip() or result.returncode}")
    return result.stdout


def _stage_dbus_preflight(ctx, deployment=None):
    host = ctx.data["deploy_target"]
    deployment = deployment or ctx.data.get("ssh_override") or host_deployment(host)
    target_impl = eval_host_raw(host, "services.dbus.implementation", "unknown")
    if target_impl not in {"dbus", "broker"}:
        raise RuntimeError(f"cannot determine target D-Bus implementation ({target_impl}); refusing deployment")

    try:
        output = _target_output(ctx, deployment, _dbus_probe_script())
    except Exception as exc:
        raise RuntimeError(
            f"cannot determine the target's running D-Bus implementation ({exc}); "
            "refusing an online activation with unknown D-Bus state"
        ) from exc
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    running_impl = values.get("running_dbus", "unknown")
    if running_impl == "unknown" and getattr(ctx.args, "activation", "switch") != "boot":
        raise RuntimeError(
            "cannot identify the running D-Bus process; refusing online activation. "
            "Inspect the host or use `--activation boot` if a controlled reboot is planned."
        )
    if running_impl == target_impl:
        print(format_status(
            "✓ D-BUS OK",
            f"running and target implementations match ({target_impl})",
            level="success",
            stream=sys.stderr,
        ), file=sys.stderr)
        ctx.data["dbus_preflight_ok"] = True
        return

    if getattr(ctx.args, "activation", "switch") == "boot":
        print(format_status(
            "! REBOOT REQUIRED",
            f"D-Bus {running_impl} → {target_impl}; boot activation selected. "
            "After deployment, reboot the host manually and run `just verify <host>`. ",
            level="warning",
            stream=sys.stderr,
        ), file=sys.stderr)
        ctx.data["dbus_preflight_ok"] = True
        return

    raise RuntimeError(
        f"D-Bus implementation transition detected: running={running_impl}, target={target_impl}. "
        "NixOS 26.05's switch inhibitor cannot compare this key when the running generation "
        "predates inhibitors. Do not use online switch; deploy with `--activation boot`, "
        "reboot the host manually when ready, then run `just verify <host>`."
    )


def _stage_dbus_preflight_all(ctx):
    try:
        hosts = nixos_host_names()
    except Exception as exc:
        raise RuntimeError(f"cannot enumerate NixOS hosts for D-Bus preflight: {exc}") from exc
    original_target = ctx.data.get("deploy_target")
    complete = False
    try:
        for host in hosts:
            ctx.data["deploy_target"] = host
            print(f"[fleet] D-Bus preflight: checking {host}...", file=sys.stderr)
            _stage_dbus_preflight(ctx)
        complete = True
    finally:
        ctx.data["deploy_target"] = original_target
        ctx.data["dbus_preflight_ok"] = complete


def _dbus_preflight_stage(name, description, run_stage):
    return Stage(
        name=name,
        description=description,
        run=run_stage,
        retryable=False,
        continueable=False,
    )


def _post_apply_diagnostic(ctx, cause):
    host = ctx.data.get("deploy_target")
    if not host:
        original_target = ctx.data.get("deploy_target")
        reports = []
        try:
            for target in nixos_host_names():
                ctx.data["deploy_target"] = target
                reports.append(f"[{target}] {_post_apply_diagnostic(ctx, cause)}")
        except Exception as exc:
            reports.append(f"host enumeration failed: {exc}")
        finally:
            ctx.data["deploy_target"] = original_target
        return f"deploy-all apply failed ({cause}); per-host read-only probes:\n" + "\n\n".join(reports)
    try:
        node = _colmena_node(ctx, host)
    except Exception as exc:
        return (
            f"apply failed ({cause}); could not evaluate the Colmena target configuration ({exc}). "
            "Do not retry or reboot until target access/state is confirmed."
        )
    try:
        script = (
            "set +e; "
            "printf 'generation='; readlink -f /run/current-system 2>/dev/null || echo unknown; "
            "printf 'system_profile='; readlink -f /nix/var/nix/profiles/system 2>/dev/null || echo unknown; "
            f"{_dbus_probe_script()}; "
            "printf 'system_state='; systemctl is-system-running 2>/dev/null || true; "
            "printf 'failed_units='; systemctl --failed --no-legend 2>/dev/null | awk '{print $1}' | paste -sd, -; "
            "if busctl --system list >/dev/null 2>&1; then echo bus=ok; else echo bus=fail; fi"
        )
        output = _target_output(ctx, node["deployment"], script).strip()
    except Exception as exc:
        return (
            f"apply failed ({cause}); post-apply target state is UNKNOWN ({exc}). "
            "Do not retry or reboot until target access/state is confirmed."
        )

    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    target_generation = node["generation"]
    target_impl = node["dbus"]
    generation = values.get("generation", "unknown")
    system_profile = values.get("system_profile", "unknown")
    running_impl = values.get("running_dbus", "unknown")
    if running_impl == "unknown":
        state = "running D-Bus implementation could not be identified; reboot is not yet a verified remedy"
    elif target_impl in {"dbus", "broker"} and running_impl != target_impl:
        if target_generation and generation == target_generation:
            state = "target generation is active but its D-Bus implementation is not; controlled reboot required"
        elif target_generation and system_profile == target_generation:
            state = "target generation is installed for boot but not active; controlled reboot and verification required"
        else:
            state = "D-BUS differs from target, but target generation is not active; reboot is not yet a verified remedy"
    else:
        failed_units = values.get("failed_units", "")
        if values.get("bus") != "ok":
            state = "system D-Bus probe failed; inspect before retrying or rebooting"
        elif failed_units:
            state = f"failed systemd units detected ({failed_units}); inspect affected services"
        elif generation != target_generation:
            state = "target generation is not active; inspect activation failure before retrying"
        else:
            state = "generation and D-Bus match, but apply returned non-zero; inspect activation logs"
    return (
        f"apply failed ({cause}); post-apply state: {state}. "
        f"Read-only target probe:\n{output}\n"
        "Do not blindly retry apply. Follow the classification above; reboot only when the "
        "target generation is confirmed active or installed for boot, then run `just verify <host>`."
    )


def _applying_config(ctx):
    builder = ctx.data["builder"]
    return {
        "builder": [builder.get(key) for key in ("name", "host", "user", "port", "remote_root", "remote_nix")],
        "inventory": ctx.config.get("repos", {}).get("inventory_name", "fleet-inventory"),
        "endpoint": ctx.data.get("ssh_override"),
        "activation": ctx.args.activation,
    }


def _save_apply_job(ctx, job):
    path = ctx.state_dir / "apply-job.json"
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(job) + "\n")
    pending.replace(path)


def _stage_apply_remote(ctx: RunContext) -> None:
    previous = ctx.data.get("apply_job")
    if previous is None and not ctx.data.get("dbus_preflight_ok"):
        if ctx.data.get("deploy_target"):
            _stage_dbus_preflight(ctx)
        else:
            _stage_dbus_preflight_all(ctx)
    builder = ctx.data["builder"]
    job = previous or {"id": f"deploy-{uuid4().hex}", "config": _applying_config(ctx), "state": "pending"}
    if previous is None:
        _save_apply_job(ctx, job)
        on_args = ["--on", ctx.data["deploy_target"]] if ctx.data.get("deploy_target") else []
        script = _remote_colmena_script(ctx.config, builder, ["apply", ctx.args.activation, *on_args], hive=_hive_override(ctx))
    job_id = job["id"]
    ctx.data["job_id"] = job_id
    if previous is None:
        start_remote_job(builder, job_id, "set -eu; " + script, resume=True)
    else:
        print(f"[fleet] resuming builder job '{job_id}'", file=sys.stderr)
    result = wait_remote_job(builder, job_id, timeout=getattr(ctx.args, "apply_timeout", 1800), strict=True)
    if result.state == "lost":
        raise RuntimeError(f"builder job {job_id} stopped without an exit status; inspect the target and builder logs before applying again")
    _save_apply_job(ctx, {**job, "state": result.state})
    if not result.succeeded:
        if result.exit_code is None:
            raise RuntimeError(f"builder job {job_id} finished as {result.state} without a Colmena exit status")
        raise RuntimeError(_post_apply_diagnostic(ctx, f"job {job_id} {result.state}, exit {result.exit_code}"))


def _run_builder_deploy(ctx, stages):
    args = ctx.args
    from_stage = getattr(args, "from_stage", None)
    resume = getattr(args, "resume", False) or from_stage is not None
    restart = getattr(args, "restart", False)
    stop_after = getattr(args, "stop_after", None)
    with (ctx.state_dir / "deploy.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            die(f"another {ctx.command} is already running for {ctx.target}")
        job_file = ctx.state_dir / "apply-job.json"
        if job_file.exists():
            job = json.loads(job_file.read_text())
            pending = job["state"] == "pending"
            if pending and restart:
                if job["config"]["builder"] != _applying_config(ctx)["builder"]:
                    die(f"inspect job {job['id']} on the original builder before restarting")
                observed = poll_remote_job(ctx.data["builder"], job["id"], strict=True)
                if not observed.done or observed.state == "lost":
                    die(f"previous apply job {job['id']} is {observed.state}; resolve the builder job and target state before restarting")
            elif pending and not resume:
                die(f"previous apply job {job['id']} has an unresolved result; use --resume before starting another apply")
            if resume and not restart and (pending or from_stage in (None, "apply")):
                if job["config"] != _applying_config(ctx):
                    die(f"resume requires the original builder, inventory, SSH endpoint and activation for job {job['id']}")
                ctx.data["apply_job"] = job
                from_stage = "apply"
            else:
                job_file.unlink()
        StageRunner(ctx).run_pipeline(
            stages, restart=restart, resume=resume, from_stage=from_stage, stop_after=stop_after,
        )


def _stage_apply_local(ctx: RunContext) -> None:
    on_args = ["--on", ctx.data["deploy_target"]] if ctx.data.get("deploy_target") else []
    goal = "boot" if getattr(ctx.args, "activation", "switch") == "boot" else "switch"
    try:
        with _local_colmena_command(ctx) as command:
            run([*command, "apply", goal, *on_args])
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(_post_apply_diagnostic(ctx, f"exit {exc.returncode}")) from exc


# ---------------------------------------------------------------------------
# Public command entry points
# ---------------------------------------------------------------------------


def cmd_deploy(args, config, *, state_dir=None):
    if not hasattr(args, "activation"):
        args.activation = "switch"
    if args.builder:
        builder = apply_builder_overrides(builder_config(config, args.builder), args)
        ctx = make_context("deploy", args.target, args, config)
        if state_dir is not None:
            ctx.state_dir = state_dir
            ctx.state_dir.mkdir(parents=True, exist_ok=True)
        ctx.data["builder"] = builder
        ctx.data["deploy_target"] = args.target
        if getattr(args, "ssh_target", None):
            ctx.data["ssh_override"] = _override_deployment(host_deployment(args.target), args.ssh_target)

        stages = [
            Stage(name="sync", description="sync worktree to builder", run=_stage_sync, retryable=True),
            Stage(name="lock", description="flake lock --override-input on builder", run=_stage_lock, retryable=True),
            Stage(
                name="target-preflight",
                description=f"verify builder SSH access to {args.target}",
                run=_stage_target_ssh_preflight,
                retryable=True,
            ),
            _dbus_preflight_stage(
                "dbus-preflight",
                f"check whether {args.target} can safely switch D-Bus online",
                _stage_dbus_preflight,
            ),
            Stage(name="apply", description=f"colmena apply --on {args.target} on builder", run=_stage_apply_remote, retryable=False, destructive=True),
        ]
        _run_builder_deploy(ctx, stages)
    else:
        ctx = make_context("deploy", args.target, args, config)
        ctx.data["deploy_target"] = args.target
        if getattr(args, "ssh_target", None):
            ctx.data["ssh_override"] = _override_deployment(host_deployment(args.target), args.ssh_target)
        _stage_dbus_preflight(ctx)
        _stage_apply_local(ctx)


def cmd_deploy_all(args, config):
    if not hasattr(args, "activation"):
        args.activation = "switch"
    if args.builder:
        builder = apply_builder_overrides(builder_config(config, args.builder), args)
        ctx = make_context("deploy-all", "all", args, config)
        ctx.data["builder"] = builder
        ctx.data["deploy_target"] = None  # apply all hosts

        stages = [
            Stage(name="sync", description="sync worktree to builder", run=_stage_sync, retryable=True),
            Stage(name="lock", description="flake lock --override-input on builder", run=_stage_lock, retryable=True),
            _dbus_preflight_stage(
                "dbus-preflight",
                "check D-Bus implementation compatibility on every host",
                _stage_dbus_preflight_all,
            ),
            Stage(name="apply", description="colmena apply (all hosts) on builder", run=_stage_apply_remote, retryable=False, destructive=True),
        ]
        _run_builder_deploy(ctx, stages)
    else:
        ctx = make_context("deploy-all", "all", args, config)
        ctx.data["deploy_target"] = None
        _stage_dbus_preflight_all(ctx)
        goal = "boot" if args.activation == "boot" else "switch"
        try:
            run([*colmena_cmd(), "apply", goal])
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(_post_apply_diagnostic(ctx, f"exit {exc.returncode}")) from exc


def cmd_verify(args, config):
    """Read-only post-deployment verification for one NixOS host."""
    host = args.host
    builder_name = getattr(args, "builder", None)
    builder = apply_builder_overrides(builder_config(config, builder_name), args) if builder_name else None
    ctx = SimpleNamespace(config=config, data={"builder": builder})
    scope = f"Colmena configuration on builder '{builder['name']}'" if builder else "local Colmena configuration"
    try:
        node = _colmena_node(ctx, host)
    except Exception as exc:
        print(f"fleet verify: cannot evaluate {scope} for {host} ({exc})", file=sys.stderr)
        raise SystemExit(2) from exc
    expected_generation = node["generation"]
    expected_dbus = node["dbus"]

    unit_probes = " ".join(shlex.quote(unit) for unit in args.unit)
    unit_script = (
        f"for unit in {unit_probes}; do "
        "state=$(systemctl is-active \"$unit\" 2>/dev/null || true); "
        "printf 'unit:%s=%s\\n' \"$unit\" \"$state\"; done; "
        if args.unit
        else ":; "
    )
    dual_stack = getattr(args, "dual_stack", False)
    network_probes = (
        'for family in 4 6; do '
        'if curl -fSs --noproxy "*" -"$family" --max-time 8 https://cache.nixos.org/nix-cache-info >/dev/null; '
        'then printf "ipv%s=ok\\n" "$family"; else printf "ipv%s=fail\\n" "$family"; fi; done; '
        if dual_stack else ""
    )
    script = (
        "set +e; "
        "printf 'generation='; readlink -f /run/current-system 2>/dev/null || echo unknown; "
        "printf 'system_profile='; readlink -f /nix/var/nix/profiles/system 2>/dev/null || echo unknown; "
        f"{_dbus_probe_script()}; "
        "printf 'system_state='; systemctl is-system-running 2>/dev/null || true; "
        "printf 'failed_units='; systemctl --failed --no-legend 2>/dev/null | awk '{print $1}' | paste -sd, -; "
        "if busctl --system list >/dev/null 2>&1; then echo bus=ok; else echo bus=fail; fi; "
        f"{unit_script}"
        f"{network_probes}"
    )

    try:
        deployment = _override_deployment(node["deployment"], getattr(args, "ssh_target", None))
        output = _target_output(ctx, deployment, script).strip()
    except Exception as exc:
        print(f"fleet verify: target state is UNKNOWN ({exc})", file=sys.stderr)
        raise SystemExit(2) from exc

    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    failures = []
    if dual_stack:
        failures.extend(f"IPv{family} outbound HTTPS probe failed" for family in (4, 6) if values.get(f"ipv{family}") != "ok")
    generation = values.get("generation", "unknown")
    system_profile = values.get("system_profile", "unknown")
    if generation != system_profile:
        failures.append("running generation does not match the system profile selected for boot")
    if values.get("running_dbus") == "unknown":
        failures.append("could not identify the running D-Bus implementation")
    if values.get("configured_dbus") != values.get("running_dbus"):
        failures.append(
            "running D-Bus process does not match the active systemd unit "
            f"(running={values.get('running_dbus', 'unknown')}, configured={values.get('configured_dbus', 'unknown')})"
        )
    if values.get("bus") != "ok":
        failures.append("system D-Bus is not responding")
    failed_units = values.get("failed_units", "")
    if failed_units:
        failures.append(f"failed systemd units: {failed_units}")
    for unit in args.unit:
        if values.get(f"unit:{unit}") != "active":
            failures.append(f"required unit is not active: {unit}")

    generation_drift = generation != expected_generation
    config_drift = generation_drift or values.get("running_dbus") != expected_dbus
    if getattr(args, "strict_generation", False) and generation_drift:
        failures.append(f"running generation does not match the {scope}")
    status = "FAILED" if failures else ("OK (runtime healthy; Colmena config differs)" if config_drift else "OK")
    level = "error" if failures else ("warning" if config_drift else "success")
    print(format_status(f"fleet verify: {status}", f"for {host}", level=level, stream=sys.stdout))
    print(output)
    if config_drift:
        hint = (
            "Check whether the synced inventory on this builder changed after deployment."
            if builder
            else "Check that the local inventory matches the deployment. "
                 "If the deployment ran on a builder, verify again with --builder NAME."
        )
        print(
            f"fleet verify: the {scope} expects {expected_generation} with D-Bus={expected_dbus}; "
            f"host is running {generation} with D-Bus={values.get('running_dbus', 'unknown')}. "
            f"{hint}",
            file=sys.stderr,
        )
    if failures:
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        raise SystemExit(1)
