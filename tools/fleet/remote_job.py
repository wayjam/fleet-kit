"""Remote builder long-job management.

Each remote job owns a private directory below ``<remote_root>/.fleet/jobs``:

    <remote_root>/.fleet/jobs/<job_id>/
      state            — ``starting`` / ``running`` / ``succeeded`` / ``failed`` / ``canceled``
      exit-code        — raw remote exit code (only for a completed run)
      started-at       — ISO timestamp
      finished-at      — ISO timestamp (empty while running)
      stdout.log       — captured stdout
      stderr.log       — captured stderr
      pid / pgid       — runner process id and process group
      command-digest   — sha256 of the launched script (reuse guard)
      claimed-at       — ISO timestamp written when the directory was claimed
      artifact-path    — path to the expected artifact (if any)
      artifact-size    — byte size of artifact (if verified)
      artifact-sha256  — sha256 of artifact (if verified)

The job directory itself is the launch lock: ``mkdir`` is atomic, so exactly
one process can claim a job id and run its script. A runner that starts
publishes ``pid``/``pgid`` before ``state=running``; a local caller that finds
an existing directory always reattaches instead of launching the script again.
That makes stage resume and ambiguous starts safe: a possibly-started job is
never activated twice. State files are published with a temporary file plus
``mv`` so a reader never observes a half-written value.

The runner is started with ``setsid`` and its standard streams detached, so it
keeps running when SSH disconnects. The local side can reattach later through
the same job id. Transport failures are reported as
:class:`RemoteJobTransportError`; a remote non-zero exit is ordinary status
data (``state='failed'`` with ``exit_code``), never a transport error.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from builder import ssh_args
from common import capture, die


JobState = Literal["starting", "running", "succeeded", "failed", "canceled", "lost", "start-failed"]
_STATUS_FIELDS = 11

_TERMINAL_STATES = frozenset({"succeeded", "failed", "canceled", "lost", "start-failed"})
_JOB_INPUT_NAME = "stdin"
_DIGEST_NAME = "command-digest"
_CLAIMED_NAME = "claimed-at"
_JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class RemoteJobError(RuntimeError):
    """Base class for failures around a remote job.

    These errors never represent a remote command exit; a remote exit is
    returned as :attr:`RemoteJobStatus.exit_code` instead.
    """

    def __init__(self, message: str, *, job_id: str | None = None) -> None:
        super().__init__(message)
        self.job_id = job_id


class RemoteJobInvalidIdError(RemoteJobError, ValueError):
    """The job id is empty or could escape the configured job directory."""


class RemoteJobTransportError(RemoteJobError):
    """The builder could not be reached or the job status could not be read."""


class RemoteJobNotFoundError(RemoteJobError):
    """No job directory exists for the given id on the builder."""


class RemoteJobStartError(RemoteJobError):
    """The job was definitely not started (launch failed before the script)."""


class RemoteJobAmbiguousError(RemoteJobError):
    """A job directory exists but its runner never published state.

    The script may already have started, so it is never launched again.
    Inspect/cancel the job id or use a new one.
    """


class RemoteJobConflictError(RemoteJobError):
    """The job id already belongs to a different script (command digest)."""


class RemoteJobTimeoutError(RemoteJobError):
    """The local wait timed out while the remote job was still running."""

    def __init__(
        self,
        message: str,
        *,
        job_id: str | None = None,
        status: "RemoteJobStatus | None" = None,
    ) -> None:
        super().__init__(message, job_id=job_id)
        self.status = status


@dataclass
class RemoteJobStatus:
    job_id: str
    state: JobState
    exit_code: int | None
    started_at: str
    finished_at: str | None
    artifact_path: str | None = None
    artifact_size: int | None = None
    artifact_sha256: str | None = None
    pid: int | None = None
    alive: bool | None = None
    command_digest: str | None = None
    stale_claim: bool = False

    @property
    def done(self) -> bool:
        return self.state in _TERMINAL_STATES

    @property
    def succeeded(self) -> bool:
        return self.state == "succeeded"


# ---------------------------------------------------------------------------
# Job directory helpers
# ---------------------------------------------------------------------------


def validate_job_id(job_id: str) -> str:
    """Reject empty ids and any id that could escape the jobs directory."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise RemoteJobInvalidIdError(
            f"invalid remote job id {job_id!r}; use letters, digits, '.', '_' or '-' "
            "(max 128 chars, must not start with a separator)",
            job_id=str(job_id),
        )
    return job_id


def job_remote_dir(builder: dict, job_id: str) -> str:
    """Return the remote path for *job_id* (validated)."""
    validate_job_id(job_id)
    return f"{builder['remote_root']}/.fleet/jobs/{job_id}"


def make_job_id(command: str, target: str) -> str:
    """Generate a deterministic-ish job id."""
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    safe_target = "".join(c if c.isalnum() or c in "-_." else "-" for c in target)
    return f"{command}-{safe_target}-{ts}"


def _script_digest(inner_script: str) -> str:
    return hashlib.sha256(inner_script.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Remote runner script generation
# ---------------------------------------------------------------------------


# POSIX shell helper: publish a small value atomically with owner-only perms.
# The caller defines ``job_dir`` first.
_ATOMIC_PUBLISH = """publish() {
  value=$1
  name=$2
  tmp="$job_dir/.tmp.$$.$name"
  printf '%s' "$value" > "$tmp" || return 1
  mv -f -- "$tmp" "$job_dir/$name"
}
"""


def _remote_runner_script(
    job_dir: str, inner_script: str, artifact_path: str | None, input_size: int | None
) -> str:
    """Generate the bash wrapper that runs *inner_script* and writes status files.

    ``started-at``, ``pid``, ``pgid`` and ``state=running`` are published before
    the inner script runs, so a caller can always prove whether execution began.
    The runner redirects its own streams to ``/dev/null``; the inner script's
    output is written to ``stdout.log`` / ``stderr.log``.
    """
    q = shlex.quote
    artifact = artifact_path or ""

    if input_size is not None:
        receive_input = f"""job_input="$job_dir/{_JOB_INPUT_NAME}"
(umask 077; cat > "$job_input")
exec </dev/null
received=$(wc -c < "$job_input")
if [ "$received" -ne {input_size} ]; then
  printf '%s\\n' 'fleet: incomplete remote job input' > "$job_dir/stderr.log"
  publish "$(date -u +%FT%TZ)" finished-at || true
  publish start-failed state || true
  exit 1
fi
"""
    else:
        receive_input = "exec </dev/null\n"

    artifact_check = ""
    if artifact_path:
        artifact_check = f"""if [ -s {q(artifact_path)} ]; then
  if size=$(stat -c %s {q(artifact_path)} 2>/dev/null); then
    publish "$size" artifact-size || true
  fi
  if sha=$(sha256sum {q(artifact_path)} 2>/dev/null | awk '{{print $1}}') && [ -n "$sha" ]; then
    publish "$sha" artifact-sha256 || true
  fi
fi
"""

    return f"""set -u
job_dir={q(job_dir)}
job_input=""
umask 077
cleanup() {{
  rm -f -- "$job_dir"/.tmp."$$".* 2>/dev/null || true
  if [ -n "$job_input" ]; then
    rm -f -- "$job_input" 2>/dev/null || true
  fi
}}
{_ATOMIC_PUBLISH}trap cleanup EXIT
trap 'exit 143' TERM
{receive_input}
publish "$(date -u +%FT%TZ)" started-at || exit 121
publish "$$" pid || exit 121
publish "$$" pgid || exit 121
publish running state || exit 121
exec >/dev/null 2>&1

set +e
(
  set -euo pipefail
  cd "$job_dir" || exit 1
  {inner_script}
) > "$job_dir/stdout.log" 2> "$job_dir/stderr.log"
exit_code=$?
cleanup
set -e
artifact_path={q(artifact)}
if [ -n "$artifact_path" ]; then
  publish "$artifact_path" artifact-path || true
fi
{artifact_check}publish "$exit_code" exit-code || true
publish "$(date -u +%FT%TZ)" finished-at || true
if [ "$exit_code" -eq 0 ]; then
  publish succeeded state || true
else
  publish failed state || true
fi
exit "$exit_code"
"""


def _remote_launch_script(job_dir: str, runner: str, digest: str, *, resume: bool) -> str:
    """Claim *job_dir* exclusively, then launch the detached runner.

    Exit codes: 0 started, 10 directory already claimed, 11 can't create the
    jobs root, 12 can't publish the claim, 13 setsid failed, 14 runner died
    before publishing state. SSH itself reports 255 for a transport failure.
    """
    q = shlex.quote
    jobs_root = job_dir.rsplit("/", 1)[0]
    retain = 'touch "$job_dir/retain-claim" || exit 12' if resume else ""
    return f"""set -u
job_dir={q(job_dir)}
umask 077
{_ATOMIC_PUBLISH}fail_job() {{
  printf '%s\\n' "$1" > "$job_dir/stderr.log" 2>/dev/null || true
  publish "$(date -u +%FT%TZ)" finished-at || true
  publish start-failed state || true
}}
if [ -e "$job_dir" ] || [ -L "$job_dir" ]; then
  printf '%s\\n' 'fleet-launch: exists'
  exit 10
fi
mkdir -p {q(jobs_root)} || {{ printf '%s\\n' 'fleet-launch: mkdir-failed'; exit 11; }}
if ! mkdir -m 700 "$job_dir" 2>/dev/null; then
  if [ -e "$job_dir" ] || [ -L "$job_dir" ]; then exit 10; fi
  exit 11
fi
{retain}
publish {q(digest)} {_DIGEST_NAME} || {{ fail_job 'fleet: cannot publish job claim'; exit 12; }}
publish "$(date -u +%FT%TZ)" {_CLAIMED_NAME} || true
exec 3<&0
pid=$(setsid bash -c {q(runner)} <&3 3<&- >/dev/null 2>&1 & printf '%s' "$!")
if [ -z "$pid" ]; then
  fail_job 'fleet: cannot start remote job runner'
  printf '%s\\n' 'fleet-launch: failed'
  exit 13
fi
i=0
while [ "$i" -lt 100 ]; do
  if [ -s "$job_dir/state" ]; then break; fi
  if ! kill -0 "$pid" 2>/dev/null; then break; fi
  sleep 0.1
  i=$((i+1))
done
if [ -s "$job_dir/state" ]; then
  if [ "$(cat "$job_dir/state" 2>/dev/null)" = start-failed ]; then
    printf '%s\\n' 'fleet-launch: startup-failed'
    exit 14
  fi
  printf '%s %s\\n' 'fleet-launch: started' "$pid"
  exit 0
fi
if kill -0 "$pid" 2>/dev/null; then
  printf '%s %s\\n' 'fleet-launch: started' "$pid"
  exit 0
fi
if [ ! -s "$job_dir/state" ]; then
  fail_job 'fleet: remote job runner exited before publishing state'
else
  printf '%s %s\\n' 'fleet-launch: started' "$pid"
  exit 0
fi
printf '%s\\n' 'fleet-launch: startup-failed'
exit 14
"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _ssh_argv(builder: dict) -> list[str]:
    argv = ssh_args(builder)
    argv.insert(-1, "-T")
    return argv


def _launch_job(
    builder: dict,
    job_id: str,
    inner_script: str,
    *,
    artifact_path: str | None,
    stdin_path: Path | None,
    resume: bool,
) -> tuple[str, int | None]:
    """Attempt to claim and launch *job_id* exactly once.

    Returns ``("started", pid)`` or ``("exists", None)``. A startup failure that
    happened after the directory was claimed is reported as
    ``("startup-failed", None)`` so the caller can keep the claim (safe resume)
    or clean it up (legacy ``start_remote_job`` callers).
    """
    job_dir = job_remote_dir(builder, job_id)
    digest = _script_digest(inner_script)
    argv = _ssh_argv(builder)
    with (
        stdin_path.open("rb")
        if stdin_path is not None
        else open(os.devnull, "rb") as source
    ):
        input_size = os.fstat(source.fileno()).st_size if stdin_path is not None else None
        runner = _remote_runner_script(job_dir, inner_script, artifact_path, input_size)
        launch = _remote_launch_script(job_dir, runner, digest, resume=resume)
        try:
            output = capture([*argv, launch], stdin=source)
        except subprocess.CalledProcessError as exc:
            text = (exc.output or "").strip()
            if exc.returncode == 10:
                return "exists", None
            if exc.returncode == 14:
                return "startup-failed", None
            if exc.returncode == 255:
                raise RemoteJobTransportError(
                    f"lost the builder connection while starting job '{job_id}'; "
                    "rerun the same job id to reattach or finish the claim",
                    job_id=job_id,
                ) from exc
            raise RemoteJobStartError(
                f"cannot start remote job '{job_id}' (exit {exc.returncode})"
                + (f": {text}" if text else ""),
                job_id=job_id,
            ) from exc
        except OSError as exc:
            raise RemoteJobTransportError(
                f"cannot reach the builder to start job '{job_id}': {exc}",
                job_id=job_id,
            ) from exc

    match = re.search(r"fleet-launch: started\s+(\d+)", output)
    return "started", int(match.group(1)) if match else None


def _claim_job(
    builder: dict,
    job_id: str,
    inner_script: str,
    *,
    artifact_path: str | None,
    stdin_path: Path | None,
    resume: bool,
) -> tuple[str, int | None]:
    """Launch once; on a transport fault, only retry when no claim exists."""
    try:
        return _launch_job(
            builder,
            job_id,
            inner_script,
            artifact_path=artifact_path,
            stdin_path=stdin_path,
            resume=resume,
        )
    except RemoteJobTransportError as exc:
        if not resume:
            raise
        try:
            read_job_status(builder, job_id)
        except RemoteJobNotFoundError:
            pass
        except RemoteJobTransportError as probe_exc:
            raise RemoteJobTransportError(
                f"cannot determine whether job '{job_id}' started; rerun the same "
                "job id (an existing claim is never relaunched)",
                job_id=job_id,
            ) from probe_exc
        else:
            return "exists", None
        try:
            return _launch_job(
                builder,
                job_id,
                inner_script,
                artifact_path=artifact_path,
                stdin_path=stdin_path,
                resume=resume,
            )
        except RemoteJobTransportError as retry_exc:
            raise RemoteJobTransportError(
                f"cannot determine whether job '{job_id}' started; rerun the same "
                "job id (an existing claim is never relaunched)",
                job_id=job_id,
            ) from retry_exc


def _remove_remote_job_dir(builder: dict, job_dir: str) -> None:
    """Remove a job directory that failed before the runner was confirmed."""
    try:
        capture([*ssh_args(builder), f"rm -rf -- {shlex.quote(job_dir)}"])
    except Exception:
        pass


def _assert_job_matches(builder: dict, job_id: str, digest: str) -> None:
    """Refuse to reattach one job id to a different script."""
    try:
        status = read_job_status(builder, job_id)
    except RemoteJobNotFoundError:
        return
    if status.command_digest and status.command_digest != digest:
        raise RemoteJobConflictError(
            f"job '{job_id}' already belongs to a different command; use a new "
            "job id instead of reusing this one",
            job_id=job_id,
        )


def start_remote_job(
    builder: dict,
    job_id: str,
    inner_script: str,
    *,
    artifact_path: str | None = None,
    stdin_path: Path | None = None,
    resume: bool = False,
) -> str:
    """Launch *inner_script* as a backgrounded job on the builder.

    Returns the remote job directory path.  The job runs under ``setsid`` so it
    survives SSH disconnects and can be killed by process group.

    With ``resume=True`` an existing job directory is reattached, never
    relaunched. A different script reusing the same id raises
    :class:`RemoteJobConflictError`. With ``resume=False`` the legacy duplicate
    behavior is preserved: a second launch raises ``CalledProcessError``.
    """
    job_dir = job_remote_dir(builder, job_id)
    digest = _script_digest(inner_script)
    outcome, pid = _claim_job(
        builder,
        job_id,
        inner_script,
        artifact_path=artifact_path,
        stdin_path=stdin_path,
        resume=resume,
    )

    if outcome == "exists":
        if not resume:
            raise subprocess.CalledProcessError(
                10, ["ssh", f"fleet-job-launch {job_id}"], output="fleet-launch: exists"
            )
        _assert_job_matches(builder, job_id, digest)
        print(f"[fleet] reattached to remote job '{job_id}' on builder", file=sys.stderr)
        print(f"[fleet] job dir: {job_dir}", file=sys.stderr)
        return job_dir

    if outcome == "startup-failed":
        if resume:
            raise RemoteJobStartError(
                f"remote job '{job_id}' failed during startup. Job directory: {job_dir}",
                job_id=job_id,
            )
        _remove_remote_job_dir(builder, job_dir)
        raise subprocess.CalledProcessError(
            1, ["ssh", f"fleet-job-launch {job_id}"], output="fleet-launch: startup-failed"
        )

    if outcome != "started":
        raise RemoteJobStartError(
            f"remote job '{job_id}' was not started (launch result: {outcome})",
            job_id=job_id,
        )
    if pid is not None:
        print(f"[fleet] remote job '{job_id}' started on builder (pid={pid})", file=sys.stderr)
    else:
        print(f"[fleet] remote job '{job_id}' started on builder", file=sys.stderr)
    print(f"[fleet] job dir: {job_dir}", file=sys.stderr)
    return job_dir


def _read_remote_file(builder: dict, path: str, default: str = "") -> str:
    """Read a small remote file, returning *default* on any error."""
    try:
        return capture([*ssh_args(builder), f"cat {shlex.quote(path)} 2>/dev/null || true"]).strip()
    except Exception:
        return default


def read_job_status(builder: dict, job_id: str) -> RemoteJobStatus:
    """Read the current status of *job_id* in one SSH call.

    Raises :class:`RemoteJobNotFoundError` when the job directory does not
    exist and :class:`RemoteJobTransportError` when the builder cannot be
    reached. A remote exit is returned as status data.
    """
    job_dir = job_remote_dir(builder, job_id)
    q = shlex.quote
    script = f"""if [ ! -d {q(job_dir)} ] || [ -L {q(job_dir)} ]; then
  printf '%s\\n' 'fleet-status: missing'
  exit 20
fi
pid=$(cat {q(job_dir + "/pid")} 2>/dev/null || true)
alive=0
case "$pid" in
  ''|0|*[!0-9]*) ;;
  *) if kill -0 "$pid" 2>/dev/null; then alive=1; fi ;;
esac
state=$(cat {q(job_dir + "/state")} 2>/dev/null || true)
exit_code=$(cat {q(job_dir + "/exit-code")} 2>/dev/null || true)
started_at=$(cat {q(job_dir + "/started-at")} 2>/dev/null || true)
finished_at=$(cat {q(job_dir + "/finished-at")} 2>/dev/null || true)
artifact_path=$(cat {q(job_dir + "/artifact-path")} 2>/dev/null || true)
artifact_size=$(cat {q(job_dir + "/artifact-size")} 2>/dev/null || true)
artifact_sha=$(cat {q(job_dir + "/artifact-sha256")} 2>/dev/null || true)
digest=$(cat {q(job_dir + "/command-digest")} 2>/dev/null || true)
stale_claim=0
if [ -z "$state" ] && [ -z "$pid" ]; then
  if [ -n "$(find {q(job_dir)} -maxdepth 0 -mmin +0 -print)" ]; then stale_claim=1; fi
fi
printf '%s\\n' "$state" "$exit_code" "$started_at" "$finished_at" "$artifact_path" "$artifact_size" "$artifact_sha" "$pid" "$alive" "$digest" "$stale_claim"
"""
    try:
        output = capture([*ssh_args(builder), script])
    except subprocess.CalledProcessError as exc:
        text = (exc.output or "").strip()
        if exc.returncode == 20 and text == "fleet-status: missing":
            raise RemoteJobNotFoundError(
                f"no remote job '{job_id}' on the builder", job_id=job_id
            ) from exc
        raise RemoteJobTransportError(
            f"cannot read status for job '{job_id}' (exit {exc.returncode})"
            + (f": {text}" if text else ""),
            job_id=job_id,
        ) from exc
    except OSError as exc:
        raise RemoteJobTransportError(
            f"cannot reach the builder for job '{job_id}': {exc}", job_id=job_id
        ) from exc

    lines = output.splitlines()
    if len(lines) < _STATUS_FIELDS:
        raise RemoteJobTransportError(
            f"truncated status for job '{job_id}' (got {len(lines)} of {_STATUS_FIELDS} fields)",
            job_id=job_id,
        )
    (
        raw_state,
        exit_code_raw,
        started_at,
        finished_at_raw,
        artifact_path_raw,
        artifact_size_raw,
        artifact_sha_raw,
        pid_raw,
        alive_raw,
        digest_raw,
        stale_claim,
    ) = (line.strip() for line in lines[:_STATUS_FIELDS])

    exit_code = int(exit_code_raw) if _is_int(exit_code_raw) else None
    pid = int(pid_raw) if pid_raw.isdigit() else None
    alive = (alive_raw == "1") if pid is not None else None
    finished_at = finished_at_raw or None
    artifact_path = artifact_path_raw or None
    artifact_size = int(artifact_size_raw) if artifact_size_raw.isdigit() else None
    artifact_sha256 = artifact_sha_raw or None
    command_digest = digest_raw or None

    state = _resolve_state(raw_state, exit_code, pid, alive)
    return RemoteJobStatus(
        job_id=job_id,
        state=state,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        artifact_path=artifact_path,
        artifact_size=artifact_size,
        artifact_sha256=artifact_sha256,
        pid=pid,
        alive=alive,
        command_digest=command_digest,
        stale_claim=stale_claim == "1",
    )


def _is_int(value: str) -> bool:
    return bool(value) and value.lstrip("-").isdigit()


def _resolve_state(
    raw_state: str, exit_code: int | None, pid: int | None, alive: bool | None
) -> JobState:
    """Turn observable files into a definitive state.

    A ``running`` state whose process is gone is never reported as running: if
    the runner published an exit code it is derived from that, otherwise the
    job is ``lost`` (done, but not relaunched).
    """
    if raw_state in _TERMINAL_STATES:
        return raw_state
    if not raw_state:
        if pid is not None and not alive:
            if exit_code is not None:
                return "succeeded" if exit_code == 0 else "failed"
            return "lost"
        return "starting"
    if raw_state == "running":
        if pid is not None and not alive:
            if exit_code is not None:
                return "succeeded" if exit_code == 0 else "failed"
            return "lost"
        return "running"
    if raw_state == "starting":
        return "starting"
    return "lost"


def poll_remote_job(builder: dict, job_id: str, *, strict: bool = False) -> RemoteJobStatus:
    """Read the current status of *job_id*.

    Lenient by default for historical callers: a missing directory or a
    transport fault is reported as ``starting``. Pass ``strict=True`` (or call
    :func:`read_job_status`) to distinguish missing/unreachable from running.
    """
    try:
        return read_job_status(builder, job_id)
    except (RemoteJobNotFoundError, RemoteJobTransportError) as exc:
        if strict:
            raise
        return RemoteJobStatus(
            job_id=job_id,
            state="starting",
            exit_code=None,
            started_at="",
            finished_at=None,
        )


def list_remote_jobs_status(builder: dict) -> list[tuple[str, str, int | None]]:
    """List all jobs with their state and exit code in a single SSH call.

    Returns a list of ``(job_id, state, exit_code)`` tuples.
    """
    jobs_root = f"{builder['remote_root']}/.fleet/jobs"
    script = (
        f"for d in {shlex.quote(jobs_root)}/*/; do "
        f'  [ -d "$d" ] || continue; '
        f'  job_id=$(basename "$d"); '
        f'  state=$(cat "$d/state" 2>/dev/null || echo "unknown"); '
        f'  exit_code=$(cat "$d/exit-code" 2>/dev/null || echo "-"); '
        f'  printf \'%s\\t%s\\t%s\\n\' "$job_id" "$state" "$exit_code"; '
        f"done"
    )
    try:
        result = capture([*ssh_args(builder), script])
    except Exception:
        return []

    jobs = []
    for line in result.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].strip():
            ec_raw = parts[2].strip()
            ec = int(ec_raw) if _is_int(ec_raw) else None
            jobs.append((parts[0].strip(), parts[1].strip(), ec))
    return jobs


def _print_log_tail(builder: dict, job_id: str, which: str, *, lines: int, prefix: str) -> str:
    log = fetch_job_log_tail(builder, job_id, which=which, lines=lines).rstrip()
    if not log:
        return ""
    print(f"[fleet] {prefix} ({which}, last {lines} lines):", file=sys.stderr)
    for line in log.splitlines():
        print(f"  | {line}", file=sys.stderr)
    return log


def wait_remote_job(
    builder: dict,
    job_id: str,
    *,
    poll_interval: float = 30,
    timeout: float | None = None,
    strict: bool = False,
    start_grace: float = 30,
) -> RemoteJobStatus:
    """Poll *job_id* until it finishes or *timeout* is reached.

    A transport outage is retried until the deadline when the wait is bounded.
    An unbounded strict wait raises :class:`RemoteJobTransportError` promptly
    so the caller can reconnect. A missing directory raises
    :class:`RemoteJobNotFoundError`, an unconfirmed claim raises
    :class:`RemoteJobAmbiguousError`, and a still-running deadline raises
    :class:`RemoteJobTimeoutError`. Remote command exits are returned as status.
    """
    job_dir = job_remote_dir(builder, job_id)
    started = time.monotonic()
    deadline = started + timeout if timeout else None
    last_stderr_tail = ""

    while True:
        try:
            status = read_job_status(builder, job_id)
        except RemoteJobTransportError as exc:
            if strict and deadline is None:
                raise
            if deadline is not None and time.monotonic() >= deadline:
                raise RemoteJobTransportError(
                    f"timed out after {timeout:g}s waiting for job '{job_id}' and "
                    "could not read its status; the job may still be running",
                    job_id=job_id,
                ) from exc
            print(f"[fleet] cannot read job '{job_id}' status: {exc}", file=sys.stderr)
            print("[fleet] retrying; the remote job is not treated as failed.", file=sys.stderr)
            time.sleep(poll_interval if deadline is None else min(poll_interval, max(0, deadline - time.monotonic())))
            continue

        if status.state == "start-failed":
            _print_log_tail(builder, job_id, "stderr", lines=80, prefix="remote job startup failed")
            raise RemoteJobStartError(
                f"remote job '{job_id}' failed during startup. Job directory: {job_dir}",
                job_id=job_id,
            )
        if status.done:
            elapsed_msg = f" (exit_code={status.exit_code})" if status.exit_code is not None else ""
            print(f"[fleet] remote job '{job_id}' {status.state}{elapsed_msg}.", file=sys.stderr)
            print(f"[fleet] job dir: {job_dir}", file=sys.stderr)
            if status.artifact_size is not None:
                print(
                    f"[fleet] artifact: {status.artifact_path} ({status.artifact_size} bytes)",
                    file=sys.stderr,
                )
            if not status.succeeded:
                _print_log_tail(builder, job_id, "stderr", lines=80, prefix="remote job failed")
                _print_log_tail(builder, job_id, "stdout", lines=40, prefix="remote job failed")
            return status

        now = time.monotonic()
        if status.state == "starting" and status.pid is None and (status.stale_claim or now - started >= start_grace):
            raise RemoteJobAmbiguousError(
                f"job '{job_id}' was claimed but never published a runner state; "
                "refusing to relaunch it. Inspect or cancel the job id, then use a new id.",
                job_id=job_id,
            )

        if status.state == "starting":
            print(f"[fleet] remote job '{job_id}' starting ...", file=sys.stderr)
        else:
            print(f"[fleet] remote job '{job_id}' still running ...", file=sys.stderr)
        stderr_tail = fetch_job_log_tail(builder, job_id, which="stderr", lines=20).rstrip()
        if stderr_tail and stderr_tail != last_stderr_tail:
            last_stderr_tail = stderr_tail
            print(f"[fleet] remote job '{job_id}' recent stderr:", file=sys.stderr)
            for line in stderr_tail.splitlines():
                print(f"  | {line}", file=sys.stderr)

        if deadline is not None and now >= deadline:
            _print_log_tail(builder, job_id, "stderr", lines=80, prefix="remote job timed out")
            _print_log_tail(builder, job_id, "stdout", lines=40, prefix="remote job timed out")
            raise RemoteJobTimeoutError(
                f"timed out after {timeout:g}s waiting for remote job '{job_id}'",
                job_id=job_id,
                status=status,
            )
        time.sleep(poll_interval if deadline is None else min(poll_interval, max(0, deadline - time.monotonic())))


def run_job(
    builder: dict,
    job_id: str,
    script: str,
    *,
    artifact_path: str | None = None,
    stdin_path: Path | None = None,
    poll_interval: float = 30,
    timeout: float | None = None,
    start_grace: float = 30,
) -> RemoteJobStatus:
    """Start *job_id* if needed, reattach if it already exists, and wait.

    The job directory is the exclusive claim: an existing or ambiguous job is
    never launched again. Transport faults are retried; a remote non-zero exit
    is returned as status data.
    """
    start_remote_job(
        builder,
        job_id,
        script,
        artifact_path=artifact_path,
        stdin_path=stdin_path,
        resume=True,
    )
    return wait_remote_job(
        builder,
        job_id,
        poll_interval=poll_interval,
        timeout=timeout,
        strict=True,
        start_grace=start_grace,
    )


def report_job(builder: dict, job_id: str, *, log_lines: int = 80) -> RemoteJobStatus:
    """Print the user-facing status of *job_id* and return it.

    A missing job or an unreachable builder prints a short explanation and
    re-raises :class:`RemoteJobNotFoundError` / :class:`RemoteJobTransportError`.
    A stale job (claimed but never started) is reported as ``stale``.
    """
    try:
        status = read_job_status(builder, job_id)
    except RemoteJobInvalidIdError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise
    except RemoteJobNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise
    except RemoteJobTransportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("[fleet] the remote job outcome is unknown.", file=sys.stderr)
        raise

    stale = status.state == "starting" and status.stale_claim
    display_state = "stale" if stale else status.state
    print(f"job:     {status.job_id}", file=sys.stderr)
    print(f"state:   {display_state}", file=sys.stderr)
    print(f"exit:    {status.exit_code}", file=sys.stderr)
    print(f"started: {status.started_at}", file=sys.stderr)
    if status.finished_at:
        print(f"finished:{status.finished_at}", file=sys.stderr)
    elif stale:
        print("finished: unknown", file=sys.stderr)
    elif status.state in ("starting", "running"):
        print("finished: (still running)", file=sys.stderr)
    else:
        print("finished: unknown", file=sys.stderr)
    if status.pid is not None:
        liveness = " (process alive)" if status.alive else " (process gone)"
        print(f"pid:     {status.pid}{liveness}", file=sys.stderr)
    if stale:
        print(
            "[fleet] the claim has no recorded runner. Check the job before starting another apply.",
            file=sys.stderr,
        )
    elif status.state == "lost":
        print(
            "[fleet] the runner disappeared without publishing an exit code; "
            "the command may have partially run. Do not blindly retry it.",
            file=sys.stderr,
        )
    if status.artifact_path:
        print(f"artifact:{status.artifact_path}", file=sys.stderr)
        if status.artifact_size is not None:
            print(f"size:    {status.artifact_size} bytes", file=sys.stderr)
        if status.artifact_sha256:
            print(f"sha256:  {status.artifact_sha256}", file=sys.stderr)
    print(f"dir:     {job_remote_dir(builder, job_id)}", file=sys.stderr)

    if status.state in ("failed", "canceled", "lost", "start-failed"):
        _print_log_tail(builder, job_id, "stderr", lines=log_lines, prefix="job error")
        _print_log_tail(builder, job_id, "stdout", lines=log_lines, prefix="job output")
    return status


def fetch_job_log_tail(builder: dict, job_id: str, which: str = "stderr", *, lines: int = 50) -> str:
    """Return the last *lines* of the remote job's stdout or stderr log."""
    if which not in ("stdout", "stderr"):
        die("which must be 'stdout' or 'stderr'")
    job_dir = job_remote_dir(builder, job_id)
    log_path = f"{job_dir}/{which}.log"
    try:
        return capture([*ssh_args(builder), f"tail -n {int(lines)} {shlex.quote(log_path)} 2>/dev/null || true"])
    except Exception:
        return ""


def verify_remote_artifact(builder: dict, artifact_path: str) -> None:
    """Verify that *artifact_path* exists and is non-empty on the builder.

    Dies with a clear message if the artifact is missing or empty.
    """
    check_script = f"""set -eu
test -s {shlex.quote(artifact_path)} || {{ echo "artifact missing or empty: {artifact_path}" >&2; exit 1; }}
size=$(stat -c %s {shlex.quote(artifact_path)})
sha=$(sha256sum {shlex.quote(artifact_path)} | awk '{{print $1}}')
echo "artifact verified: {artifact_path}"
echo "size: $size bytes"
echo "sha256: $sha"
"""
    output = capture([*ssh_args(builder), check_script])
    if output.strip():
        for line in output.splitlines():
            print(f"[fleet] {line}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Cancel / list / cleanup
# ---------------------------------------------------------------------------


def cancel_remote_job(builder: dict, job_id: str, *, force: bool = False) -> bool:
    """Terminate a remote job by process group.

    Sends SIGTERM (or SIGKILL if *force*), waits, then marks state as
    ``canceled``.  Returns ``True`` if the job was terminated. A job that
    already published a terminal state or an exit code is left untouched.
    """
    job_dir = job_remote_dir(builder, job_id)

    state = _read_remote_file(builder, f"{job_dir}/state", "")
    if state in _TERMINAL_STATES:
        print(f"[fleet] job '{job_id}' already {state}; not canceling.", file=sys.stderr)
        return False

    pgid_raw = _read_remote_file(builder, f"{job_dir}/pgid", "")
    pid_raw = _read_remote_file(builder, f"{job_dir}/pid", "")
    if _is_int(pgid_raw):
        target = pgid_raw
        group = True
    elif _is_int(pid_raw):
        target = pid_raw
        group = False
    else:
        target = ""
        group = False
    if target:
        sig = "KILL" if force else "TERM"
        kill_cmd = f"kill -{sig} -{target}" if group else f"kill -{sig} {target}"
        capture([*ssh_args(builder), f"{kill_cmd} 2>/dev/null || true"])

        if not force:
            time.sleep(3)
            state = _read_remote_file(builder, f"{job_dir}/state", "")
            if state not in _TERMINAL_STATES and not _read_remote_file(
                builder, f"{job_dir}/exit-code", ""
            ):
                kill_cmd = f"kill -KILL -{target}" if group else f"kill -KILL {target}"
                capture([*ssh_args(builder), f"{kill_cmd} 2>/dev/null || true"])
                time.sleep(1)
    else:
        print(f"[fleet] no pid/pgid file for running job '{job_id}'", file=sys.stderr)

    state = _read_remote_file(builder, f"{job_dir}/state", "")
    exit_raw = _read_remote_file(builder, f"{job_dir}/exit-code", "")
    if state in _TERMINAL_STATES or _is_int(exit_raw):
        print(f"[fleet] job '{job_id}' finished before it could be canceled.", file=sys.stderr)
        return False

    job_path = shlex.quote(job_dir)
    capture([
        *ssh_args(builder),
        f"umask 077; "
        f"tmp={job_path}/.tmp.cancel.$$; "
        f"printf '%s' 'canceled' > \"$tmp\" && mv -f -- \"$tmp\" {job_path}/state && "
        f"printf '%s' \"$(date -u +%FT%TZ)\" > \"$tmp.finished\" && "
        f"mv -f -- \"$tmp.finished\" {job_path}/finished-at; "
        f"rm -f -- {job_path}/{_JOB_INPUT_NAME} || true",
    ])
    print(f"[fleet] job '{job_id}' canceled.", file=sys.stderr)
    return True


def list_remote_jobs(builder: dict) -> list[str]:
    """Return a list of job IDs on the builder."""
    jobs_root = f"{builder['remote_root']}/.fleet/jobs"
    result = capture([*ssh_args(builder), f"ls -1 {shlex.quote(jobs_root)} 2>/dev/null || true"])
    return [line.strip() for line in result.splitlines() if line.strip()]


def cleanup_remote_jobs(builder: dict, *, older_than_days: int = 7) -> int:
    """Remove old terminal jobs whose claims do not support resume.

    Returns the number of directories removed.
    """
    jobs_root = f"{builder['remote_root']}/.fleet/jobs"
    remove_finished = """for job do
  [ ! -e "$job/retain-claim" ] || continue
  case "$(cat "$job/state" 2>/dev/null)" in
    succeeded|failed|canceled|start-failed)
      rm -rf -- "$job" && printf '%s\\n' "$job" ;;
  esac
done"""
    script = (
        f"find {shlex.quote(jobs_root)} -maxdepth 1 -mindepth 1 -type d "
        f"-mtime +{int(older_than_days)} -exec sh -c {shlex.quote(remove_finished)} sh {{}} + "
        "2>/dev/null || true"
    )
    result = capture([*ssh_args(builder), script])
    count = len([l for l in result.splitlines() if l.strip()])
    print(f"[fleet] cleaned up {count} job(s) older than {older_than_days} day(s).", file=sys.stderr)
    return count
