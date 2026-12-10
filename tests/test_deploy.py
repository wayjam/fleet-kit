import subprocess
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import deploy


class TargetSshPreflightTests(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(
            data={
                "deploy_target": "aws-us1",
                "builder": {"name": "default"},
            }
        )

    @patch.object(deploy, "ssh_args", return_value=["ssh", "builder"])
    @patch.object(deploy.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=""))
    def test_override_probes_bracketed_ipv6_from_builder(self, run, _ssh_args):
        self.ctx.data["ssh_override"] = deploy._override_deployment(
            {"targetUser": "root", "targetPort": 2234}, "operator@[2001:db8::a]:2200",
        )
        deploy._stage_target_ssh_preflight(self.ctx)
        command = run.call_args.args[0][-1]
        self.assertIn("-p 2200", command)
        self.assertIn("operator@2001:db8::a", command)
        self.assertTrue(command.endswith("true || exit 1"))

    @patch.object(deploy, "ssh_args", return_value=["ssh", "builder"])
    def test_distinguishes_outer_ssh_status_from_inner_target_failure(self, _ssh_args):
        deployment = {"targetHost": "203.0.113.20"}
        for code, path in ((255, "controller → builder"), (1, "builder 'default' → target")):
            with self.subTest(code=code), patch.object(
                deploy.subprocess, "run", return_value=SimpleNamespace(returncode=code, stderr="Connection timed out"),
            ):
                with self.assertRaisesRegex(RuntimeError, path):
                    deploy._target_output(self.ctx, deployment, "true")


class DbusPreflightTests(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(
            data={"deploy_target": "aws-sg1"},
            args=SimpleNamespace(activation="switch"),
        )
        self.deployment = {"targetHost": "203.0.113.20", "targetPort": 2234, "targetUser": "root"}

    @patch.object(deploy, "eval_host_raw", return_value="broker")
    @patch.object(deploy, "_target_output", return_value="running_dbus=dbus\nrunning_dbus_exe=/nix/store/dbus-daemon")
    def test_blocks_online_implementation_transition(self, _probe, _eval):
        with self.assertRaisesRegex(RuntimeError, "--activation boot"):
            deploy._stage_dbus_preflight(self.ctx, self.deployment)

    @patch.object(deploy, "eval_host_raw", return_value="broker")
    @patch.object(deploy, "_target_output", return_value="running_dbus=dbus\nrunning_dbus_exe=/nix/store/dbus-daemon")
    def test_boot_activation_allows_transition_with_manual_reboot_warning(self, _probe, _eval):
        self.ctx.args.activation = "boot"
        with patch("sys.stderr", new_callable=StringIO) as stderr:
            deploy._stage_dbus_preflight(self.ctx, self.deployment)
        self.assertIn("reboot the host manually", stderr.getvalue())

    @patch.object(deploy, "eval_host_raw", return_value="broker")
    @patch.object(deploy, "_target_output", return_value="running_dbus=broker\nrunning_dbus_exe=/nix/store/dbus-broker-launch")
    def test_matching_implementation_allows_online_switch(self, _probe, _eval):
        deploy._stage_dbus_preflight(self.ctx, self.deployment)

    @patch.object(deploy, "eval_host_raw", return_value="broker")
    @patch.object(deploy, "_target_output", return_value="running_dbus=unknown\nrunning_dbus_exe=unknown")
    def test_unknown_process_is_not_misclassified_as_transition(self, _probe, _eval):
        with self.assertRaisesRegex(RuntimeError, "cannot identify the running D-Bus"):
            deploy._stage_dbus_preflight(self.ctx, self.deployment)


class PostApplyDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(data={"deploy_target": "aws-sg1"})
        self.node = {
            "dbus": "broker",
            "generation": "/nix/store/target-system",
            "deployment": {"targetHost": "203.0.113.20"},
        }

    @patch.object(deploy, "_colmena_node")
    @patch.object(
        deploy,
        "_target_output",
        return_value="generation=/nix/store/target-system\nsystem_profile=/nix/store/target-system\nrunning_dbus=dbus\nfailed_units=\nbus=ok",
    )
    def test_reports_reboot_required_only_if_target_generation_active(self, probe, node):
        node.return_value = self.node
        result = deploy._post_apply_diagnostic(self.ctx, "exit 4")
        self.assertIn("controlled reboot required", result)
        node.assert_called_once_with(self.ctx, "aws-sg1")
        self.assertEqual(probe.call_args.args[1], self.node["deployment"])

    @patch.object(deploy, "_colmena_node")
    @patch.object(
        deploy,
        "_target_output",
        return_value="generation=/nix/store/old-system\nsystem_profile=/nix/store/old-system\nrunning_dbus=dbus\nfailed_units=\nbus=ok",
    )
    def test_does_not_recommend_reboot_when_target_generation_not_active(self, _probe, node):
        node.return_value = self.node
        result = deploy._post_apply_diagnostic(self.ctx, "exit 4")
        self.assertIn("target generation is not active", result)


class ApplyGuardTests(unittest.TestCase):
    def test_dbus_preflight_failure_cannot_be_continued_interactively(self):
        stage = deploy._dbus_preflight_stage("dbus-preflight", "check D-Bus", lambda _ctx: None)
        self.assertFalse(stage.continueable)
        self.assertFalse(stage.skippable)

    @patch.object(deploy, "start_remote_job")
    @patch.object(deploy, "_stage_dbus_preflight", side_effect=RuntimeError("D-Bus transition blocked"))
    def test_resuming_directly_at_apply_cannot_bypass_dbus_preflight(self, _preflight, start_job):
        ctx = SimpleNamespace(
            data={
                "deploy_target": "aws-sg1",
                "builder": {"remote_root": "/root", "name": "default"},
            },
            config={"repos": {"inventory_name": "fleet-private"}},
            args=SimpleNamespace(activation="switch"),
        )
        with self.assertRaisesRegex(RuntimeError, "D-Bus transition blocked"):
            deploy._stage_apply_remote(ctx)
        start_job.assert_not_called()

    def test_detached_apply_reuses_job_after_controller_disconnect(self):
        with tempfile.TemporaryDirectory() as directory:
            ctx = SimpleNamespace(
                data={"deploy_target": "example", "builder": {"name": "default", "remote_root": "/root", "remote_nix": "auto"}, "dbus_preflight_ok": True},
                config={}, args=SimpleNamespace(activation="switch"), state_dir=Path(directory),
            )
            with patch.object(deploy, "start_remote_job") as start, patch.object(
                deploy, "wait_remote_job", side_effect=[RuntimeError("builder disconnected"), SimpleNamespace(state="succeeded", succeeded=True)],
            ), patch.object(deploy, "_stage_dbus_preflight") as preflight:
                with self.assertRaisesRegex(RuntimeError, "builder disconnected"):
                    deploy._stage_apply_remote(ctx)
                ctx.data["apply_job"] = deploy.json.loads((ctx.state_dir / "apply-job.json").read_text())
                ctx.data.pop("dbus_preflight_ok")
                deploy._stage_apply_remote(ctx)
                start.assert_called_once()
                self.assertEqual(ctx.data["job_id"], start.call_args.args[1])
                preflight.assert_not_called()


if __name__ == "__main__":
    unittest.main()
