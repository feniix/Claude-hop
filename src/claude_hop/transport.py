"""Thin command layer over rsync and ssh.

``host = ""`` selects local-path mode: the "remote" home is a directory on
this machine, and rsync runs purely locally. Integration tests use this;
it also works for syncing to a mounted disk.

Safety: rsync into a session directory always runs with ``-u`` (newer file
wins) and never with ``--delete`` — a sync can only add or update, never
remove. Only claude-hop's own pull cache is mirrored with ``--delete``.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


class TransportError(Exception):
    """rsync/ssh invocation failed or is impossible."""


# probe verdicts
PROBE_OK = "reachable"
PROBE_NO_AUTH = "no-auth"
PROBE_TIMEOUT = "timeout"
PROBE_DNS = "dns"
PROBE_UNREACHABLE = "unreachable"

# BatchMode so a probe can never sit on an invisible password prompt;
# accept-new so first contact reaches the auth layer instead of dying at
# host-key verification.
BATCH_SSH_OPTS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=accept-new",
]


@dataclass(frozen=True)
class ProbeResult:
    verdict: str
    detail: str


def probe_ssh(host: str, *, timeout: int = 8) -> ProbeResult:
    """Reach the host over SSH without ever prompting, and say what
    actually happened — auth failure is not a timeout."""
    cmd = ["ssh", *BATCH_SSH_OPTS, "-o", f"ConnectTimeout={timeout}", host, "true"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 15)
    except subprocess.TimeoutExpired:
        return ProbeResult(PROBE_TIMEOUT, f"connection to {host!r} timed out")
    except FileNotFoundError:
        return ProbeResult(PROBE_UNREACHABLE, "ssh not found on this machine")
    if r.returncode == 0:
        return ProbeResult(PROBE_OK, f"{host!r} reachable")
    return classify_ssh_error(host, r.stderr)


def classify_ssh_error(host: str, stderr: str) -> ProbeResult:
    """Map ssh's stderr to a verdict with the fix that actually applies."""
    lowered = stderr.lower()
    if "permission denied" in lowered or "too many authentication failures" in lowered:
        return ProbeResult(
            PROBE_NO_AUTH,
            f"host reachable, but key-based auth isn't set up — run: ssh-copy-id {host}",
        )
    if "timed out" in lowered:
        return ProbeResult(PROBE_TIMEOUT, f"connection to {host!r} timed out")
    if "could not resolve hostname" in lowered or "name or service not known" in lowered:
        return ProbeResult(PROBE_DNS, f"could not resolve host {host!r}")
    last = stderr.strip().splitlines()[-1] if stderr.strip() else f"cannot reach {host!r}"
    return ProbeResult(PROBE_UNREACHABLE, last)


@dataclass(frozen=True)
class Transport:
    host: str  # SSH host or alias; "" = local-path mode
    remote_home: str
    # descriptors every rsync inherits: a pull passes its locks, so an rsync
    # still running after its parent was killed keeps holding them
    pass_fds: tuple[int, ...] = ()

    @property
    def remote_projects(self) -> str:
        return f"{self.remote_home}/.claude/projects"

    @property
    def remote_projects_arg(self) -> str:
        """The remote projects dir as an rsync source/target argument."""
        return self._remote_arg(self.remote_projects)

    def _remote_arg(self, path: str) -> str:
        if not self.host:
            return path
        # the remote path is expanded by the remote shell — quote it
        return f"{self.host}:{shlex.quote(path)}"

    def run_ssh(self, command: str, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if not self.host:
            raise TransportError("not an SSH remote (local-path mode)")
        try:
            return subprocess.run(
                ["ssh", self.host, command],
                capture_output=True,
                text=True,
                errors="surrogateescape",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise TransportError(f"ssh to {self.host!r} timed out after {timeout}s") from e
        except FileNotFoundError as e:
            raise TransportError("ssh not found on this machine") from e

    def remote_claude_path(self, name: str) -> str:
        """Absolute remote path of ~/.claude/<name>."""
        return f"{self.remote_home}/.claude/{name}"

    def remote_arg(self, path: str) -> str:
        return self._remote_arg(path)

    def survey(self, *, tree: bool) -> tuple[tuple[int, ...] | None, list[str] | None]:
        """The remote rsync's version (None if not GNU rsync) and, with
        ``tree``, every path under the remote projects dir (relative, links
        not followed) — one round trip."""
        if not self.host:
            entries = None
            if tree:
                entries = []
                for dirpath, dirnames, filenames in os.walk(self.remote_projects):
                    rel = os.path.relpath(dirpath, self.remote_projects)
                    for name in dirnames + filenames:
                        entries.append(name if rel == "." else f"{rel}/{name}")
            return local_rsync_version(), entries
        command = "rsync --version 2>/dev/null | head -n 1; printf '\\0'"
        if tree:
            command += f"; cd {shlex.quote(self.remote_projects)} && find . -mindepth 1 -print0"
        r = self.run_ssh(command, timeout=300)
        if r.returncode != 0:
            raise TransportError(
                f"could not list {self.remote_projects} on {self.host}: {r.stderr.strip()}"
            )
        version, _, rest = r.stdout.partition("\0")
        entries = [e[2:] for e in rest.split("\0") if e.startswith("./")] if tree else None
        return parse_rsync_version(version), entries

    def is_real_dir(self, path: str) -> bool:
        """Whether ``path`` is a directory itself, not a symlink to one."""
        if not self.host:
            try:
                return stat.S_ISDIR(os.lstat(path).st_mode)
            except FileNotFoundError:
                return False
        q = shlex.quote(path)
        return self.run_ssh(f"test -d {q} && test ! -L {q}").returncode == 0

    def remote_exists(self, path: str) -> bool:
        if not self.host:
            return Path(path).exists()
        return self.run_ssh(f"test -e {shlex.quote(path)}").returncode == 0

    def remote_projects_exists(self) -> bool:
        if not self.host:
            return Path(self.remote_projects).is_dir()
        return self.run_ssh(f"test -d {shlex.quote(self.remote_projects)}").returncode == 0

    def ensure_remote_projects(self) -> None:
        if not self.host:
            try:
                Path(self.remote_projects).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise TransportError(f"could not create {self.remote_projects}: {e}") from e
            return
        r = self.run_ssh(f"mkdir -p {shlex.quote(self.remote_projects)}")
        if r.returncode != 0:
            raise TransportError(
                f"could not create {self.remote_projects} on {self.host}: {r.stderr.strip()}"
            )

    def rsync(
        self,
        src: str,
        dst: str,
        *,
        dry_run: bool = False,
        newer_wins: bool = True,
        mirror: bool = False,
        checksum: bool = False,
        ns_times: bool = False,
        files_from: Path | None = None,
        excludes: Sequence[str] = (),
    ) -> list[str]:
        """Merge-copy src into dst; returns rsync's itemized change lines.

        ``-u`` keeps whichever file is newer; nothing is ever deleted.
        ``newer_wins=False`` drops ``-u`` — used only for the --verbose
        dry-run that surfaces files a real merge skipped.
        ``mirror=True`` makes dst an exact copy of src (``--delete``, no
        ``-u``): symlinks are copied as links, never followed, and devices,
        FIFOs and sockets are left out. It is only for claude-hop's own pull
        cache, never a session directory. ``checksum=True`` compares file
        contents instead of size and mtime; ``ns_times=True`` compares mtimes
        to the nanosecond (rsync >= 3.1.3 receiving). ``files_from`` is a
        file of NUL-separated paths (relative to src) to copy instead of the
        whole tree. ``excludes`` are extra rsync exclude patterns (which also
        protect matching files in dst from ``--delete``).
        """
        cmd = ["rsync", "-a", "--itemize-changes", "--exclude", "*.tmp"]
        for pattern in excludes:
            cmd += ["--exclude", pattern]
        if mirror:
            cmd += ["--delete", "--no-specials", "--no-devices", "--chmod=Du+rwx,Fu+rw"]
        elif newer_wins:
            cmd.append("-u")
        if checksum:
            cmd.append("--checksum")
        if ns_times:
            cmd.append("--modify-window=-1")
        if files_from is not None:
            cmd += ["--from0", f"--files-from={files_from}"]
        if dry_run:
            cmd.append("--dry-run")
        cmd += [src, dst]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, pass_fds=self.pass_fds)
        except FileNotFoundError as e:
            raise TransportError("rsync not found on this machine — install it first") from e
        if r.returncode != 0:
            detail = r.stderr.strip() or r.stdout.strip()
            raise TransportError(f"rsync failed (exit {r.returncode}): {detail}")
        return [line for line in r.stdout.splitlines() if line.strip()]


def local_rsync_available() -> bool:
    return shutil.which("rsync") is not None


def parse_rsync_version(line: str) -> tuple[int, ...] | None:
    """GNU rsync's version from ``rsync --version``'s first line; None for
    anything else (openrsync, which macOS ships, says so on that line)."""
    m = re.match(r"\s*rsync\s+version\s+v?(\d+)\.(\d+)\.(\d+)", line)
    return tuple(int(g) for g in m.groups()) if m else None


@functools.cache
def local_rsync_version() -> tuple[int, ...] | None:
    try:
        r = subprocess.run(["rsync", "--version"], capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return parse_rsync_version(r.stdout.splitlines()[0] if r.stdout else "")
