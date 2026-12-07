import base64
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import infect


class InfectTests(unittest.TestCase):
    def test_separate_boot_and_efi_partitions_are_preserved(self):
        probe = infect.parse_probe_output(
            "root_source\t/dev/sda1\nroot_uuid\troot-id\nroot_fs\text4\n"
            "disk\t/dev/sda\nboot_mode\tuefi\n"
            "boot_source\t/dev/sda16\nboot_uuid\tboot-id\nboot_fs\text4\n"
            "esp_mount\t/boot/efi\nesp_source\t/dev/sda15\nesp_uuid\tABCD-1234\nesp_fs\tvfat\n"
        )
        self.assertEqual(infect.infect_filesystems(probe), {
            "/": ("/dev/disk/by-uuid/root-id", "ext4"),
            "/boot": ("/dev/disk/by-uuid/boot-id", "ext4"),
            "/boot/efi": ("/dev/disk/by-uuid/ABCD-1234", "vfat"),
        })

    def test_uefi_without_a_mounted_esp_is_rejected(self):
        probe = dict(boot_mode="uefi", root_source="/dev/sda1", boot_source="/dev/sda16", boot_fs="ext4")
        stderr = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(stderr):
            infect.infect_filesystems(probe)
        self.assertIn("mounted vfat EFI partition", stderr.getvalue())

    def test_incompatible_builder_stops_before_pipeline_runs(self):
        args = SimpleNamespace(
            host="arm-example", builder="default", current_port=None, target_port=None,
            ssh_target="root@203.0.113.10", nix_channel="nixos-26.05", stage="pre-clean",
            stop_after="reboot", no_reboot=False, no_deploy=False, dry_run=False, yes=True,
            non_interactive=True, interactive=False,
            infect_backend="builder",
        )
        builder = {"name": "default", "remote_nix": "/run/current-system/sw/bin/nix"}
        settings = {"system": {"value": "x86_64-linux"}, "extra-platforms": {"value": ["i686-linux"]}}
        stderr = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(infect, "builder_config", return_value=builder),
            patch.object(infect, "host_deployment", return_value={"targetPort": 22}),
            patch.object(infect, "nix_eval_raw", return_value="aarch64-linux"),
            patch.object(infect, "target_run", return_value="aarch64\n") as ssh,
            patch.object(infect, "ssh_args", return_value=["ssh", "builder"]),
            patch.object(infect, "capture", return_value=json.dumps(settings)),
            patch.object(infect, "make_context", return_value=SimpleNamespace(data={}, state_dir=Path(temp))),
            patch.object(infect.StageRunner, "run_pipeline") as pipeline,
            redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit):
                infect.cmd_infect(args, {})
        self.assertEqual(ssh.call_count, 1)
        pipeline.assert_not_called()
        self.assertIn("cannot build aarch64-linux", stderr.getvalue())
        self.assertIn("--infect-backend nixos-infect", stderr.getvalue())

    def test_cleanup_requires_successful_health_check(self):
        args = SimpleNamespace(host="arm-example", no_deploy=False)
        with tempfile.TemporaryDirectory() as temp:
            ctx = SimpleNamespace(args=args, config={}, state_dir=Path(temp), data={
                "user": "root", "target_host": "203.0.113.10", "current_port": 22,
                "target_port": 22, "nix_channel": "nixos-26.05", "builder": {},
            })
            cleanup = next(stage for stage in infect._build_infect_stages(ctx) if stage.name == "post-clean")
            with (
                patch.object(infect, "post_clean_target") as delete,
                self.assertRaises(SystemExit), redirect_stderr(io.StringIO()),
            ):
                cleanup.run(ctx)
            delete.assert_not_called()

    def test_node_identity_uses_the_inventory_host_not_the_ssh_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mapped = root / "node-age/example-host.txt"
            mapped.parent.mkdir()
            mapped.write_text("mapped-key\n")
            shared = root / "node-age.txt"
            shared.write_text("shared-key\n")
            config = {"paths": {
                "node_age_key": str(shared),
                "node_age_keys": {"example-host": str(mapped)},
            }}
            args = SimpleNamespace(timeout=10)
            with (
                patch.object(infect, "target_run") as run,
                patch.object(infect, "target_mark_stage"),
            ):
                infect.install_node_age_key("root", "203.0.113.10", 22, config, args, "example-host")
        self.assertEqual(base64.b64decode(run.call_args.kwargs["input_text"]).decode(), "mapped-key\n")


if __name__ == "__main__":
    unittest.main()
