import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import install
import target


class SSHProbeTests(unittest.TestCase):
    def probe(self, trace="", *, stdout="", stderr="", returncode=255, timeout=False):
        def run(argv, **kwargs):
            self.assertEqual(kwargs["timeout"], 2)
            Path(argv[argv.index("-E") + 1]).write_text(trace)
            if timeout:
                raise subprocess.TimeoutExpired(argv, 2)
            marker = argv[-1].split("; ")[1].split()[-1]
            return subprocess.CompletedProcess(argv, returncode, stdout.replace("{marker}", marker), stderr)

        with patch.object(target, "clear_local_known_host"), patch.object(target.subprocess, "run", run):
            return target.probe_ssh("root", "203.0.113.40", 22, timeout=2)

    def test_open_tcp_alone_does_not_imply_a_handshake(self):
        result = self.probe("debug1: Connection established.\n", timeout=True)
        self.assertEqual((result.handshake, result.authentication, result.command), ("incomplete", "not-reached", "timeout"))

    def test_jump_host_authentication_does_not_count_for_the_target(self):
        result = self.probe(stderr='Authenticated to jump.example.org using "publickey".')
        self.assertEqual(result.authentication, "not-reached")

    def test_key_rejection_is_distinct_from_a_failed_handshake(self):
        result = self.probe("debug1: SSH2_MSG_NEWKEYS received\nroot@example.org: Permission denied (publickey).\n")
        self.assertEqual((result.handshake, result.authentication), ("complete", "rejected"))

    def test_forced_command_is_rejected_even_if_it_returns_zero(self):
        result = self.probe('Authenticated to example.org using "publickey".\n', stdout="Login as the provider user\n", returncode=0)
        self.assertEqual((result.handshake, result.authentication), ("complete", "accepted"))
        self.assertFalse(result.ok)
        self.assertIn("Login as the provider user", result.detail)

    def test_probe_retains_facts_after_the_command_marker(self):
        result = self.probe(stdout="banner\n{marker}\nuid=0\n", returncode=0)
        self.assertTrue(result.ok)
        self.assertEqual(result.output, "uid=0\n")


class InstallAccessTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.ctx = SimpleNamespace(
            data={
                "user": "ubuntu",
                "host": "203.0.113.40",
                "port": 22,
                "post_kexec_ssh_port": 22,
                "final_ssh_port": 2234,
                "system": "aarch64-linux",
            },
            args=SimpleNamespace(prepare_target=True),
            state_dir=Path(workspace.name),
            log_dir=Path(workspace.name),
        )
        self.installer = target.SSHProbe(
            "complete", "accepted", "ok", output="uid=0\nos=nixos\nvariant=installer\nboot_id=installer-boot\n"
        )

    @patch.object(install, "target_run")
    def test_provider_ubuntu_preparation_uses_noninteractive_sudo(self, target_run):
        self.ctx.data["target_facts"] = {"uid": "1000", "os": "ubuntu", "kexec": "no"}
        install._stage_prepare_target(self.ctx)
        self.assertEqual(target_run.call_args.args[:3], ("ubuntu", "203.0.113.40", 22))
        self.assertIn("exec sudo -n -k -- sh -c", target_run.call_args.args[3])

    @patch.object(install, "probe_ssh")
    @patch.object(install, "_run_nixos_anywhere")
    def test_disko_cannot_run_on_provider_even_when_root_ssh_works(self, run, probe):
        probe.return_value = target.SSHProbe("complete", "accepted", "ok", output="uid=0\nos=ubuntu\n")
        with self.assertRaisesRegex(RuntimeError, "booted NixOS installer"):
            install._stage_disko(self.ctx)
        run.assert_not_called()
        self.assertEqual(probe.call_args_list[0].args[:3], ("root", "203.0.113.40", 22))
        log = (self.ctx.log_dir / "disko-failure-state.txt").read_text()
        for endpoint, user, port in (("initial", "ubuntu", 22), ("installer", "root", 22), ("final", "root", 2234)):
            self.assertIn(f"{endpoint} SSH {user}@203.0.113.40:{port}", log)

    @patch.object(install, "_wait_for_final_ssh")
    @patch.object(install, "_require_installer")
    @patch.object(install, "_run_nixos_anywhere")
    def test_reboot_disconnect_and_resume_do_not_request_another_reboot(self, run, require_installer, wait):
        require_installer.return_value = self.installer
        run.side_effect = [None, subprocess.CalledProcessError(255, ["ssh"])]
        install._stage_install(self.ctx)
        install._stage_install(self.ctx)
        self.assertEqual(run.call_args_list, [
            call(self.ctx, endpoint="installer", phases="install", extra_files=True),
            call(self.ctx, endpoint="installer", phases="reboot", extra_files=False),
        ])
        self.assertEqual(wait.call_args_list, [call(self.ctx, previous_boot_id="installer-boot")] * 2)


class NodeAgeIdentityTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def write_key(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    def extra_key(self, config, host, *, expect_failure=False):
        args = SimpleNamespace(
            build_on="auto", kexec_syscall=None, copy_host_keys=False, print_build_logs=False,
        )
        ctx = SimpleNamespace(
            config=config,
            target=host,
            data={
                "user": "root",
                "host": "203.0.113.40",
                "port": 22,
                "post_kexec_ssh_port": 22,
                "final_ssh_port": 2234,
                "system": "x86_64-linux",
                "current_stage": "install",
            },
            args=args,
            log_dir=self.root,
        )
        captured = {}

        def run_logged(cmd, log_path):
            extra = Path(cmd[cmd.index("--extra-files") + 1])
            captured["key"] = (extra / "etc/sops/age/key.txt").read_text()

        with patch.object(install, "run_logged", run_logged):
            if expect_failure:
                with self.assertRaises(SystemExit):
                    install._run_nixos_anywhere(ctx, endpoint="installer", phases="install", extra_files=True)
                self.assertNotIn("key", captured)
                return None
            install._run_nixos_anywhere(ctx, endpoint="installer", phases="install", extra_files=True)
        return captured["key"]

    def test_mapped_host_installs_its_own_node_identity(self):
        mapped = self.write_key("node-age/example-host.txt", "host-key\n")
        shared = self.write_key("node-age.txt", "shared-key\n")
        config = {"paths": {
            "node_age_key": str(shared),
            "node_age_keys": {"example-host": str(mapped)},
        }}
        self.assertEqual(self.extra_key(config, "example-host"), "host-key\n")

    def test_unmapped_host_keeps_using_the_shared_node_identity(self):
        shared = self.write_key("node-age.txt", "shared-key\n")
        config = {"paths": {"node_age_key": str(shared)}}
        self.assertEqual(self.extra_key(config, "example-host"), "shared-key\n")

    def test_missing_mapped_identity_fails_instead_of_using_the_shared_key(self):
        shared = self.write_key("node-age.txt", "shared-key\n")
        config = {"paths": {
            "node_age_key": str(shared),
            "node_age_keys": {"example-host": str(self.root / "node-age/example-host.txt")},
        }}
        self.extra_key(config, "example-host", expect_failure=True)
