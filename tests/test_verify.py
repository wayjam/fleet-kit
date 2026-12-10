import json
import shlex
import subprocess
import unittest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import deploy


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(
            host="example-arm", unit=["komari-agent.service"], builder="", strict_generation=False
        )
        self.config = {}
        self.node = {
            "generation": "/nix/store/target-system",
            "dbus": "broker",
            "deployment": {"targetHost": "203.0.113.20", "targetUser": None, "targetPort": None},
        }
        self.evaluate = Mock(return_value=json.dumps(self.node))
        self.target_probe = Mock()
        self.stdout = StringIO()
        self.stderr = StringIO()
        for patcher in (
            patch.object(deploy, "capture", self.evaluate),
            patch.object(deploy.subprocess, "run", self.target_probe),
            patch("sys.stdout", self.stdout),
            patch("sys.stderr", self.stderr),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def probe(self, *, generation="/nix/store/target-system", profile=None,
              running_dbus="broker", configured_dbus="broker",
              unit_state="active"):
        profile = profile or generation
        output = (
            f"generation={generation}\n"
            f"system_profile={profile}\n"
            f"running_dbus={running_dbus}\n"
            "running_dbus_exe=/nix/store/dbus-broker-launch\n"
            f"configured_dbus={configured_dbus}\n"
            "configured_dbus_exe=/nix/store/dbus-broker-launch\n"
            "system_state=running\n"
            "failed_units=\n"
            "bus=ok\n"
            f"unit:komari-agent.service={unit_state}"
        )
        self.target_probe.return_value = SimpleNamespace(returncode=0, stdout=output)

    def test_reports_healthy_host_from_local_colmena(self):
        self.args.strict_generation = True
        self.probe()
        deploy.cmd_verify(self.args, self.config)

        self.assertIn("fleet verify: OK for example-arm", self.stdout.getvalue())
        self.evaluate.assert_called_once()
        *prefix, expression = self.evaluate.call_args.args[0]
        self.assertEqual(prefix, ["nix", "run", ".#colmena", "--", "--impure", "--config", "flake.nix", "eval", "-E"])
        self.assertIn('nodes."example-arm".config', expression)
        self.assertIn("toString c.system.build.toplevel", expression)
        probe_command = self.target_probe.call_args.args[0]
        self.assertEqual(probe_command[-2], "203.0.113.20")
        self.assertNotIn("-p", probe_command)

    def test_local_colmena_drift_is_warning_when_runtime_is_healthy(self):
        self.probe(generation="/nix/store/old-system")
        deploy.cmd_verify(self.args, self.config)

        self.assertIn("OK (runtime healthy; Colmena config differs)", self.stdout.getvalue())
        self.assertIn("local Colmena configuration expects /nix/store/target-system", self.stderr.getvalue())
        self.assertIn("verify again with --builder NAME", self.stderr.getvalue())

    def assert_verification_exit(self, expected_code):
        with self.assertRaises(SystemExit) as raised:
            deploy.cmd_verify(self.args, self.config)
        self.assertEqual(raised.exception.code, expected_code)

    def test_strict_generation_fails_on_colmena_drift(self):
        self.args.strict_generation = True
        self.probe(generation="/nix/store/old-system")
        self.assert_verification_exit(1)

        self.assertIn("FAILED", self.stdout.getvalue())
        self.assertIn("running generation does not match the local Colmena configuration", self.stderr.getvalue())
        self.assertIn("host is running /nix/store/old-system", self.stderr.getvalue())

    def test_strict_builder_verify_evaluates_synced_inventory_and_probes_from_builder(self):
        self.args.builder = "example-builder"
        self.args.remote_root = "/srv/fleet sync"
        self.args.remote_nix = "/opt/nix tools/bin/nix"
        self.args.strict_generation = True
        self.config = {
            "builders": {"example-builder": {"host": "builder.example", "remote_root": "/srv/default"}},
            "repos": {"inventory_name": "example-inventory"},
        }
        self.node["deployment"] = {
            "targetHost": "target.internal", "targetUser": "operator", "targetPort": 2234,
        }
        self.evaluate.return_value = json.dumps(self.node)
        self.probe()
        connection = ["ssh", "fleet-builder-example-builder"]
        with patch.object(deploy, "ssh_args", return_value=connection) as builder_ssh:
            deploy.cmd_verify(self.args, self.config)

        self.assertIn("fleet verify: OK for example-arm", self.stdout.getvalue())
        self.evaluate.assert_called_once()
        *eval_connection, script = self.evaluate.call_args.args[0]
        self.assertEqual(eval_connection, connection)
        setup = "set -eu; cd '/srv/fleet sync/example-inventory'; remote_nix='/opt/nix tools/bin/nix'; "
        self.assertTrue(script.startswith(setup))
        *prefix, expression = shlex.split(script[len(setup):])
        self.assertEqual(prefix, [
            "$remote_nix", "run", ".#colmena", "--", "--impure", "--config", "flake.nix", "eval", "-E",
        ])
        self.assertIn('nodes."example-arm".config', expression)
        self.target_probe.assert_called_once()
        *probe_connection, probe = self.target_probe.call_args.args[0]
        self.assertEqual(probe_connection, connection)
        self.assertEqual(shlex.split(probe)[-8:-4], ["-p", "2234", "--", "operator@target.internal"])
        self.assertEqual(builder_ssh.call_count, 2)
        self.assertEqual(builder_ssh.call_args_list[0], builder_ssh.call_args_list[1])

    def test_builder_evaluation_failure_has_no_local_fallback(self):
        self.args.builder = "builder.example"
        self.evaluate.side_effect = subprocess.CalledProcessError(1, "colmena eval")
        with patch.object(deploy, "ssh_args", return_value=["ssh", "builder.example"]):
            self.assert_verification_exit(2)

        self.evaluate.assert_called_once()
        self.target_probe.assert_not_called()
        self.assertIn("cannot evaluate Colmena configuration on builder 'builder.example'", self.stderr.getvalue())

    def test_fails_when_running_generation_differs_from_boot_profile(self):
        self.probe(generation="/nix/store/old-system", profile="/nix/store/target-system")
        self.assert_verification_exit(1)
        self.assertIn("running generation does not match the system profile", self.stderr.getvalue())

    def test_fails_when_running_dbus_differs_from_active_unit(self):
        self.probe(running_dbus="dbus", configured_dbus="broker")
        self.assert_verification_exit(1)
        self.assertIn("running D-Bus process does not match the active systemd unit", self.stderr.getvalue())

    def test_fails_when_required_unit_is_inactive(self):
        self.probe(unit_state="inactive")
        self.assert_verification_exit(1)
        self.assertIn("required unit is not active: komari-agent.service", self.stderr.getvalue())

    def test_dual_stack_fails_when_ipv6_egress_fails(self):
        self.args.dual_stack = True
        self.probe()
        self.target_probe.return_value.stdout += "\nipv4=ok\nipv6=fail\n"
        self.assert_verification_exit(1)
        self.assertIn("IPv6 outbound HTTPS probe failed", self.stderr.getvalue())

    def test_verify_uses_temporary_ip_with_strict_generation(self):
        self.args.ssh_target = "[2001:db8::a]:2200"
        self.args.strict_generation = True
        self.probe()
        deploy.cmd_verify(self.args, self.config)
        self.assertIn("2001:db8::a", " ".join(self.target_probe.call_args.args[0]))
        self.assertIn("fleet verify: OK", self.stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
