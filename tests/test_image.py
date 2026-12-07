import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import image
import remote_job


class ImageNodeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        remote = self.root / "builder's worktree"
        (remote / "fleet-inventory").mkdir(parents=True)
        self.out_dir = remote / "out"
        self.mapped = self.root / "local/keys/example-host.agekey"
        self.mapped.parent.mkdir(parents=True)
        self.mapped.write_bytes(b"synthetic-host-key\r\n")
        shared = self.root / "local/node-age.txt"
        shared.write_text("synthetic-shared-key\n")
        (self.mapped.parent / "admin.agekey").write_text("synthetic-admin-key\n")

        self.disko = self.root / "fake-disko"
        self.disko.write_text(
            f"#!{sys.executable}\n"
            "import json, stat, sys\n"
            "from pathlib import Path\n"
            "result = [sys.argv[1:3]]\n"
            "if len(sys.argv) > 3:\n"
            "    flag, source, target = sys.argv[3:]\n"
            "    key = Path(source)\n"
            "    result += [flag, source, target, key.read_bytes().hex(), stat.S_IMODE(key.stat().st_mode)]\n"
            "Path('received.json').write_text(json.dumps(result))\n"
        )
        self.disko.chmod(0o700)
        nix = self.root / "fake-nix"
        nix.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(str(self.disko))}\n")
        nix.chmod(0o700)
        self.builder = {"remote_root": str(remote), "memory": 768, "remote_nix": str(nix)}
        self.ctx = SimpleNamespace(
            config={
                "paths": {
                    "secret_key_dir": str(self.mapped.parent),
                    "node_age_key": str(shared),
                    "node_age_keys": {"example-host": str(self.mapped)},
                },
            },
            target="example-host",
            data={
                "builder": self.builder,
                "out_dir": str(self.out_dir),
                "artifact_path": str(self.out_dir / "main.raw"),
            },
        )
        self.capture = remote_job.capture
        self.truncate_input = False
        self.commands = []
        # Run the actual wrapper without contacting an SSH server or needing Linux setsid(1).
        self.setsid = shlex.join([
            sys.executable, "-c", "import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])",
        ])
        self.enterContext(patch.object(remote_job, "ssh_args", return_value=["ssh", "fake-builder"]))
        self.enterContext(patch.object(remote_job, "capture", side_effect=self._fake_ssh))
        self.enterContext(patch.object(image, "detect_fleetkit_mode", return_value="remote"))
        self.enterContext(patch.object(image, "wait_remote_job", side_effect=self._wait))

    def _fake_ssh(self, args, *, stdin=None):
        self.commands.append(args[-1])
        command = ['bash', '-c', f'setsid() {{ exec {self.setsid} "$@"; }}; {args[-1]}']
        if self.truncate_input and stdin is not None:
            stdin = subprocess.DEVNULL
        return self.capture(command, stdin=stdin)

    def _wait(self, builder, job_id, **kwargs):
        return remote_job.wait_remote_job(builder, job_id, poll_interval=0.1, timeout=3)

    def _received(self):
        return json.loads((self.out_dir / "received.json").read_text())

    def test_remote_build_injects_only_the_host_node_identity(self):
        image._stage_remote_build(self.ctx)

        memory, flag, source, target, key, mode = self._received()
        self.assertEqual(memory, ["--build-memory", "768"])
        self.assertEqual(flag, "--post-format-files")
        self.assertEqual(target, "/etc/sops/age/key.txt")
        self.assertEqual(bytes.fromhex(key), self.mapped.read_bytes())
        self.assertEqual(mode, 0o600)
        self.assertTrue(Path(source).is_relative_to(self.builder["remote_root"] + "/.fleet/jobs"))
        self.assertFalse(Path(source).exists())
        for value in (str(self.mapped), "synthetic-host-key", "synthetic-shared-key", "synthetic-admin-key"):
            self.assertNotIn(value, "\n".join(self.commands))

    def test_failed_image_removes_the_remote_key(self):
        with self.disko.open("a") as script:
            script.write("sys.exit(42)\n")

        with self.assertRaisesRegex(RuntimeError, "exit_code=42"):
            image._stage_remote_build(self.ctx)

        self.assertFalse(Path(self._received()[2]).exists())
        self.assertEqual(self.mapped.read_bytes(), b"synthetic-host-key\r\n")

    def test_truncated_transfer_does_not_start_the_image(self):
        self.truncate_input = True

        with self.assertRaises(subprocess.CalledProcessError):
            image._stage_remote_build(self.ctx)

        self.assertFalse(self.out_dir.exists())
        self.assertEqual(remote_job.list_remote_jobs(self.builder), [])
        self.assertEqual(self.mapped.read_bytes(), b"synthetic-host-key\r\n")

    def test_remote_build_with_no_identity(self):
        self.ctx.config["paths"]["node_age_keys"].clear()
        self.ctx.config["paths"]["node_age_key"] = str(self.root / "missing-key")

        image._stage_remote_build(self.ctx)

        self.assertEqual(self._received(), [["--build-memory", "768"]])

    def test_duplicate_launch_leaves_running_job_key_for_forced_cancel(self):
        job = Path(remote_job.start_remote_job(self.builder, "job", "sleep 30", stdin_path=self.mapped))
        try:
            key, = (entry for entry in job.iterdir() if entry.read_bytes() == self.mapped.read_bytes())
            with self.assertRaises(subprocess.CalledProcessError):
                remote_job.start_remote_job(self.builder, "job", "exit 0", stdin_path=self.mapped)

            self.assertEqual(key.read_bytes(), self.mapped.read_bytes())
        finally:
            self.assertTrue(remote_job.cancel_remote_job(self.builder, "job", force=True))
        self.assertFalse(key.exists())


if __name__ == "__main__":
    unittest.main()
