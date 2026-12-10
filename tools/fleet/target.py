"""Shared SSH-target transport helpers.

Used by `infect` and `install` to normalise `user@host:port` addresses and
execute scripts / upload files over SSH.
"""

import base64
import ipaddress
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from common import die
from known_hosts import clear_local_known_host

SSH_RETRIES = 3


def normalize_ssh_target(value, default_port=22, default_user="root"):
    """Parse ``user@host:port`` into (user, host, port, raw_port).

    If *default_port* is set and the target does not include ``:port``, the
    default is used.  *raw_port* is the original port string (for error
    messages or special handling).
    """
    user, separator, host = value.rpartition("@")
    if not separator:
        user = default_user
    elif not user or "@" in user:
        die(f"invalid ssh target: {value}")
    raw_port = None
    if host.startswith("["):
        host, end, suffix = host[1:].partition("]")
        if not end or (suffix and not suffix.startswith(":")):
            die(f"invalid bracketed SSH target: {value}")
        if suffix:
            raw_port = suffix[1:]
    elif host.count(":") == 1:
        host, raw_port = host.split(":", 1)
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            die(f"invalid SSH IPv6 address: {host}")
    if not host or host.startswith("-") or any(c.isspace() or c in "[]/" for c in host):
        die(f"invalid ssh target: {value}")
    port = default_port
    if raw_port is not None:
        if not raw_port.isdecimal() or not 1 <= int(raw_port) <= 65535:
            die(f"invalid port in ssh target: {raw_port}")
        port = int(raw_port)

    return user, host, port, raw_port


def ssh_base(user, host, port, *, timeout=30, options=()):
    """Return the base SSH command-line for ``user@host:port``."""
    clear_local_known_host(host, port)
    ssh_bin = "/usr/bin/ssh" if Path("/usr/bin/ssh").exists() else "ssh"
    return [
        ssh_bin,
        *options,
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={min(20, max(1, int(timeout)))}",
        "-o", "ConnectionAttempts=1",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-p", str(port),
        f"{user}@{host}",
    ]


def _ssh_retry_delay(attempt):
    return min(2 ** attempt, 10)


def _should_retry_ssh(exc):
    return isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 255


def target_run(
    user, host, port, script, *, timeout=30, command_timeout=None,
    input_text=None, capture_output=False, retries=SSH_RETRIES,
):
    """Execute *script* on the target via SSH with an optional per-attempt deadline."""
    argv = [*ssh_base(user, host, port, timeout=timeout), "set -eu; " + script]
    printable = " ".join(shlex.quote(str(a)) for a in argv)
    print(f"+ {printable}", file=sys.stderr)
    for attempt in range(retries + 1):
        try:
            if capture_output:
                return subprocess.check_output(argv, input=input_text, text=True, timeout=command_timeout)
            subprocess.run(argv, input=input_text, text=True, check=True, timeout=command_timeout)
            return ""
        except subprocess.CalledProcessError as exc:
            if not _should_retry_ssh(exc) or attempt >= retries:
                raise
            delay = _ssh_retry_delay(attempt)
            print(f"[fleet] SSH failed with 255; retry {attempt + 1}/{retries} in {delay}s", file=sys.stderr)
            time.sleep(delay)
    return ""


def target_upload_text(user, host, port, path, text, *, mode="0644", timeout=30):
    """Upload *text* (base64-encoded) to *path* on the target."""
    encoded = base64.b64encode(text.encode()).decode()
    script = (
        f"install -d -m 0755 {shlex.quote(str(Path(path).parent))}; "
        f"base64 -d > {shlex.quote(path)}; "
        f"chmod {shlex.quote(mode)} {shlex.quote(path)}"
    )
    target_run(user, host, port, script, timeout=timeout, input_text=encoded)


def target_read_text(user, host, port, path, *, timeout=30):
    """Read *path* contents from the target."""
    return target_run(user, host, port, f"cat {shlex.quote(path)}", timeout=timeout, capture_output=True)


# ---------------------------------------------------------------------------
# SSH availability helpers (reboot / reconnect)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SSHProbe:
    handshake: str
    authentication: str
    command: str
    detail: str = ""
    output: str = ""

    @property
    def ok(self):
        return self.command == "ok"

    def summary(self):
        status = (
            f"handshake={self.handshake}, auth={self.authentication}, "
            f"command={self.command}"
        )
        return f"{status} ({self.detail})" if self.detail else status


def probe_ssh(user, host, port, script="true", *, timeout=8):
    """Observe a fresh SSH handshake, authentication, and remote command execution."""
    marker = f"fleet-ssh-{uuid4().hex}"
    with tempfile.TemporaryDirectory(prefix="fleet-ssh-") as temp:
        # Keep this client's handshake trace separate from ProxyJump and remote stderr.
        trace_path = Path(temp) / "ssh.log"
        options = (
            "-v", "-E", str(trace_path), "-T", "-o", "ControlPath=none",
            "-o", "ClearAllForwardings=yes",
        )
        argv = [
            *ssh_base(user, host, port, timeout=timeout, options=options),
            f"set -eu; printf '%s\\n' {marker}; {script}",
        ]
        try:
            result = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, errors="replace", timeout=timeout,
            )
            stdout, stderr, returncode = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b"").decode(errors="replace")
            stderr = (exc.stderr or b"").decode(errors="replace")
            returncode = None
        except OSError as exc:
            return SSHProbe("not-observed", "not-reached", "unavailable", str(exc))
        trace = trace_path.read_text(errors="replace") if trace_path.exists() else ""

    lines = stdout.splitlines(keepends=True)
    marker_index = next((i for i, line in enumerate(lines) if line.rstrip("\r\n") == marker), None)
    authenticated = (
        marker_index is not None or "Authenticated to " in trace or "Authentication succeeded" in trace
    )
    if authenticated or "SSH2_MSG_NEWKEYS received" in trace or "Authentications that can continue:" in trace:
        handshake = "complete"
    elif "Remote protocol version " in trace or "Connection established." in trace:
        handshake = "incomplete"
    else:
        handshake = "not-observed"

    if authenticated:
        authentication = "accepted"
    elif "Permission denied (" in trace or "No more authentication methods to try" in trace:
        authentication = "rejected"
    elif handshake == "complete":
        authentication = "incomplete"
    else:
        authentication = "not-reached"

    output = "" if marker_index is None else "".join(lines[marker_index + 1:])
    if returncode is None:
        command = "timeout"
        detail = f"SSH operation exceeded {timeout:g}s"
    elif marker_index is None:
        command = "unavailable"
        messages = [line for line in (trace + "\n" + stderr).splitlines() if not line.startswith("debug")]
        messages.extend(stdout.splitlines())
        detail = " ".join(message.strip() for message in messages if message.strip())[:500]
        detail = detail or f"remote command marker missing, SSH exit {returncode}"
    elif returncode != 0:
        command = "failed"
        detail = f"SSH exit {returncode}"
    else:
        command = "ok"
        detail = ""
    return SSHProbe(handshake, authentication, command, detail, output)


def ssh_probe(user, host, port, *, timeout=8):
    """Return ``True`` if SSH can run a command on the target."""
    return probe_ssh(user, host, port, timeout=timeout).ok


def wait_ssh_down(user, host, port, *, timeout=120, poll_interval=3):
    """Wait until SSH on *port* is **unreachable** (e.g. after ``reboot``).

    Useful after issuing a reboot command: the old SSH session should drop,
    and we wait until the target stops responding before polling for it to
    come back up.  If the host is already down, returns immediately.
    """
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        if not ssh_probe(user, host, port, timeout=min(5, remaining)):
            return
        time.sleep(max(0, min(poll_interval, deadline - time.monotonic())))


def wait_ssh_up(user, host, port, *, timeout=600, poll_interval=5):
    """Wait until SSH on *port* is reachable and responds.

    After a reboot, call :func:`wait_ssh_down` first, then this function.
    """
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        if ssh_probe(user, host, port, timeout=min(8, remaining)):
            return
        time.sleep(max(0, min(poll_interval, deadline - time.monotonic())))
    die(f"timed out waiting for SSH on {user}@{host}:{port}")


def wait_ssh_reboot(user, host, port, *, down_timeout=120, up_timeout=600):
    """Full reboot wait: wait for SSH to go down, then come back up."""
    wait_ssh_down(user, host, port, timeout=down_timeout)
    clear_local_known_host(host, port, force=True)
    wait_ssh_up(user, host, port, timeout=up_timeout)


def _demo():
    assert _should_retry_ssh(subprocess.CalledProcessError(255, ["ssh"]))
    assert not _should_retry_ssh(subprocess.CalledProcessError(1, ["ssh"]))
    assert [_ssh_retry_delay(i) for i in range(4)] == [1, 2, 4, 8]


if __name__ == "__main__":
    _demo()
