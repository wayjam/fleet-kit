import contextlib
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import remote_job


class RemoteJobTestCase(unittest.TestCase):
    """Run remote_job against a local temp directory instead of SSH."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.builder = {"remote_root": str(self.root / "builder root"), "memory": 768}
        self.jobs_root = Path(self.builder["remote_root"]) / ".fleet" / "jobs"
        self.real_capture = remote_job.capture
        self.commands = []
        self.fail_status_transport = False
        self.drop_launch_ack = False
        self.truncate_input = False
        self.setsid = shlex.join([
            sys.executable,
            "-c",
            "import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])",
        ])
        self.enterContext(
            patch.object(remote_job, "ssh_args", return_value=["ssh", "fake-builder"])
        )
        self.enterContext(patch.object(remote_job, "capture", side_effect=self._fake_ssh))

    def _fake_ssh(self, args, *, stdin=None):
        self.commands.append(args[-1])
        if self.fail_status_transport and "fleet-status:" in args[-1]:
            raise subprocess.CalledProcessError(255, args, output="")
        command = ["bash", "-c", f'setsid() {{ exec {self.setsid} "$@"; }}; {args[-1]}']
        if self.truncate_input and stdin is not None:
            stdin = subprocess.DEVNULL
        output = self.real_capture(command, stdin=stdin)
        if self.drop_launch_ack and "fleet-launch:" in args[-1]:
            self.drop_launch_ack = False
            raise subprocess.CalledProcessError(255, args, output=output)
        return output

    def job_dir(self, job_id):
        return self.jobs_root / job_id

    def activated(self, job_id):
        path = self.job_dir(job_id) / "activations"
        return path.read_text().count("run") if path.exists() else 0


class RunJobTests(RemoteJobTestCase):
    def test_start_once_and_persist_exit_and_logs(self):
        job_id = "apply-example"
        script = "echo run >> activations; echo out; echo err >&2; exit 0"

        status = remote_job.run_job(
            self.builder, job_id, script, poll_interval=0.02, timeout=10
        )

        self.assertTrue(status.succeeded)
        self.assertEqual(status.exit_code, 0)
        self.assertEqual((self.job_dir(job_id) / "stdout.log").read_text(), "out\n")
        self.assertEqual((self.job_dir(job_id) / "stderr.log").read_text(), "err\n")
        self.assertEqual(self.activated(job_id), 1)

        again = remote_job.run_job(
            self.builder, job_id, script, poll_interval=0.02, timeout=10
        )
        self.assertTrue(again.succeeded)
        self.assertEqual(self.activated(job_id), 1)

    def test_remote_nonzero_exit_is_status_not_transport_error(self):
        job_id = "apply-fails"
        script = "echo boom >&2; exit 255"

        status = remote_job.run_job(
            self.builder, job_id, script, poll_interval=0.02, timeout=10
        )

        self.assertEqual(status.state, "failed")
        self.assertEqual(status.exit_code, 255)
        self.assertTrue(status.done)
        self.assertIn("boom", (self.job_dir(job_id) / "stderr.log").read_text())

    def test_lost_launch_acknowledgement_reattaches_without_activating_again(self):
        job_id = "apply-ack-lost"
        self.drop_launch_ack = True
        status = remote_job.run_job(
            self.builder, job_id, "echo run >> activations", poll_interval=0.02, timeout=5
        )
        self.assertTrue(status.succeeded)
        self.assertEqual(self.activated(job_id), 1)

    def test_cleanup_preserves_the_claim_for_a_resumable_job(self):
        job_id = "apply-retained"
        script = "echo run >> activations"
        remote_job.run_job(self.builder, job_id, script, poll_interval=0.02, timeout=5)
        os.utime(self.job_dir(job_id), (0, 0))

        self.assertEqual(remote_job.cleanup_remote_jobs(self.builder), 0)
        remote_job.run_job(self.builder, job_id, script, poll_interval=0.02, timeout=5)
        self.assertEqual(self.activated(job_id), 1)

    def test_resume_reattaches_to_running_job_instead_of_relaunching(self):
        job_id = "apply-running"
        script = "echo run >> activations; sleep 0.4; exit 0"

        remote_job.start_remote_job(self.builder, job_id, script)
        remote_job.start_remote_job(self.builder, job_id, script, resume=True)
        status = remote_job.wait_remote_job(
            self.builder, job_id, poll_interval=0.02, timeout=10, strict=True
        )

        self.assertTrue(status.succeeded)
        self.assertEqual(self.activated(job_id), 1)

    def test_legacy_duplicate_launch_still_raises(self):
        job_id = "legacy-duplicate"
        remote_job.start_remote_job(self.builder, job_id, "sleep 5")

        with self.assertRaises(subprocess.CalledProcessError):
            remote_job.start_remote_job(self.builder, job_id, "exit 0")

        self.assertTrue(remote_job.cancel_remote_job(self.builder, job_id, force=True))

    def test_cancel_does_not_overwrite_a_finished_job(self):
        job_id = "apply-finished"
        remote_job.run_job(
            self.builder,
            job_id,
            "echo run >> activations; exit 0",
            poll_interval=0.02,
            timeout=10,
        )

        self.assertFalse(remote_job.cancel_remote_job(self.builder, job_id, force=True))
        self.assertEqual((self.job_dir(job_id) / "state").read_text(), "succeeded")
        self.assertEqual((self.job_dir(job_id) / "exit-code").read_text(), "0")

    def test_reusing_job_id_for_a_different_script_conflicts(self):
        job_id = "apply-conflict"
        remote_job.run_job(
            self.builder,
            job_id,
            "echo run >> activations; exit 0",
            poll_interval=0.02,
            timeout=10,
        )

        with self.assertRaises(remote_job.RemoteJobConflictError):
            remote_job.run_job(
                self.builder,
                job_id,
                "echo run >> activations; exit 0 # different command",
                poll_interval=0.02,
                timeout=10,
            )

        self.assertEqual(self.activated(job_id), 1)

    def test_concurrent_run_same_job_id_activates_once(self):
        job_id = "apply-concurrent"
        script = "echo run >> activations; sleep 0.3; exit 0"
        barrier = threading.Barrier(3)
        results = []
        errors = []

        def worker():
            try:
                barrier.wait()
                results.append(
                    remote_job.run_job(
                        self.builder, job_id, script, poll_interval=0.02, timeout=10
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

        self.assertFalse(errors)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(status.succeeded for status in results))
        self.assertEqual(self.activated(job_id), 1)


class FailureModeTests(RemoteJobTestCase):
    def test_transport_outage_is_retried_and_never_reported_as_remote_exit(self):
        job_id = "apply-transport"
        remote_job.start_remote_job(self.builder, job_id, "sleep 0.6; exit 0")
        self.fail_status_transport = True

        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(remote_job.RemoteJobTransportError):
                remote_job.wait_remote_job(
                    self.builder, job_id, poll_interval=0.02, timeout=0.25, strict=True
                )

        self.fail_status_transport = False
        status = remote_job.wait_remote_job(
            self.builder, job_id, poll_interval=0.02, timeout=10, strict=True
        )
        self.assertTrue(status.succeeded)

    def test_timeout_is_distinct_from_a_failed_remote_exit(self):
        job_id = "apply-timeout"
        remote_job.start_remote_job(self.builder, job_id, "sleep 2; exit 0")

        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(remote_job.RemoteJobTimeoutError) as caught:
                remote_job.wait_remote_job(
                    self.builder, job_id, poll_interval=0.02, timeout=0.2, strict=True
                )

        self.assertEqual(caught.exception.status.state, "running")
        remote_job.cancel_remote_job(self.builder, job_id, force=True)

    def test_missing_job_is_not_reported_as_running(self):
        with self.assertRaises(remote_job.RemoteJobNotFoundError):
            remote_job.wait_remote_job(
                self.builder, "never-started", poll_interval=0.02, timeout=1, strict=True
            )

        stderr = StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(remote_job.RemoteJobNotFoundError):
                remote_job.report_job(self.builder, "never-started")
        self.assertIn("no remote job", stderr.getvalue())

    def test_claimed_without_runner_is_reported_stale_not_running(self):
        job_id = "apply-stale"
        job_dir = self.job_dir(job_id)
        job_dir.mkdir(parents=True)
        os.utime(job_dir, (0, 0))

        stderr = StringIO()
        with contextlib.redirect_stderr(stderr):
            status = remote_job.report_job(self.builder, job_id)

        self.assertEqual(status.state, "starting")
        self.assertIn("state:   stale", stderr.getvalue())
        self.assertIn("no recorded runner", stderr.getvalue())

    def test_ambiguous_claim_is_never_relaunched(self):
        job_id = "apply-ambiguous"
        job_dir = self.job_dir(job_id)
        job_dir.mkdir(parents=True)
        os.chmod(job_dir, 0o700)

        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(remote_job.RemoteJobAmbiguousError):
                remote_job.run_job(
                    self.builder,
                    job_id,
                    "echo run >> activations",
                    poll_interval=0.02,
                    timeout=5,
                    start_grace=0.1,
                )

        self.assertEqual(self.activated(job_id), 0)

    def test_lost_runner_is_done_but_never_relaunched(self):
        job_id = "apply-lost"
        job_dir = self.job_dir(job_id)
        job_dir.mkdir(parents=True)
        (job_dir / "state").write_text("running")
        (job_dir / "started-at").write_text("2026-01-01T00:00:00Z")
        (job_dir / "pid").write_text("999999")

        stderr = StringIO()
        with contextlib.redirect_stderr(stderr):
            status = remote_job.report_job(self.builder, job_id)

        self.assertEqual(status.state, "lost")
        self.assertTrue(status.done)
        self.assertIn("partially run", stderr.getvalue())

        with contextlib.redirect_stderr(StringIO()):
            again = remote_job.run_job(
                self.builder,
                job_id,
                "echo run >> activations",
                poll_interval=0.02,
                timeout=5,
            )
        self.assertEqual(again.state, "lost")
        self.assertEqual(self.activated(job_id), 0)

    def test_truncated_input_fails_startup_and_removes_legacy_claim(self):
        job_id = "image-truncated"
        key = self.root / "key.txt"
        key.write_bytes(b"synthetic-key\n")
        self.truncate_input = True

        with contextlib.redirect_stderr(StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                remote_job.start_remote_job(
                    self.builder, job_id, "exit 0", stdin_path=key
                )

        self.assertFalse(self.job_dir(job_id).exists())


class JobIdTests(RemoteJobTestCase):
    def test_job_id_cannot_escape_the_jobs_root(self):
        for job_id in ("", ".", "..", "../escape", "a/b", "-option"):
            with self.subTest(job_id=job_id):
                with self.assertRaises(remote_job.RemoteJobInvalidIdError):
                    remote_job.job_remote_dir(self.builder, job_id)

    def test_uuid_job_id_is_accepted(self):
        job_id = "4d3f7a2e-8b1c-4f6d-9a0e-1c2b3d4e5f60"
        self.assertEqual(
            remote_job.job_remote_dir(self.builder, job_id),
            f"{self.builder['remote_root']}/.fleet/jobs/{job_id}",
        )


if __name__ == "__main__":
    unittest.main()
