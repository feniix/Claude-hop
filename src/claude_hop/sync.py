"""Push/pull orchestration and the safety invariants.

Invariants enforced here, not in the CLI:
- ``~/.claude/projects`` is never mutated in place — remapping happens in a
  staging temp dir, and the only writes to real session dirs go through
  ``rsync -u`` (newer file wins, never deletes).
- Refuse to sync while Claude Code is running (it flushes sessions to disk
  on exit), unless ``force=True``.
- The first pull that would merge into existing local sessions offers a
  tarball backup first (via the ``confirm`` callback).
- A pull never replaces a file with a directory (or the reverse), nor
  writes through a symlink, in the session store: such paths are left
  alone and reported.
- One pull at a time writes to a session store, and one uses each cache.
  The Claude Code check is a process check: it can't coordinate with a
  writer it doesn't see, so it runs again just before anything is written.
"""

from __future__ import annotations

import dataclasses
import difflib
import fcntl
import hashlib
import itertools
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claude_hop.config import Config, Remote, resolve_remote
from claude_hop.projects import (
    GitState,
    OutsideReport,
    cluster_prefixes,
    find_outside_home,
    find_outside_home_in,
    git_warnings,
)
from claude_hop.remap import (
    PathMapper,
    case_insensitive,
    encode_path,
    remap_file,
    remap_tree,
    sync_remapped_tree,
)
from claude_hop.transport import Transport

_PULL_MARKER = ".claude-hop-pulled"

RUNNING_MSG = (
    "Claude Code appears to be running — it flushes sessions to disk on exit, "
    "so the latest work would be missed. Quit it first, or pass --force."
)


class SyncError(Exception):
    """A sync could not proceed."""


def claude_running() -> bool:
    """Best-effort check for a running `claude` CLI process."""
    try:
        out = subprocess.run(
            ["pgrep", "-fl", "claude"], capture_output=True, text=True
        ).stdout
    except FileNotFoundError:
        return False
    return any(
        re.search(r"(^|/)claude(\s|$)", line.split(maxsplit=1)[-1])
        for line in out.splitlines()
    )


@dataclass
class ChangeSummary:
    new: int = 0
    updated: int = 0


@dataclass
class SyncReport:
    changes: list[str]  # rsync --itemize-changes lines
    dry_run: bool
    backup: Path | None = None
    skipped: list[str] = field(default_factory=list)  # dest was newer (--verbose)
    git: list[tuple[str, GitState]] = field(default_factory=list)  # advisory
    # left alone: a file on one side is a dir (or a link) on the other
    conflicts: list[str] = field(default_factory=list)
    # same mtime as the remote's but different content (remapped with old mappings)
    stale: list[str] = field(default_factory=list)
    cache: Path | None = None  # the pull cache a dry run updated
    summary: dict[str, ChangeSummary] = field(init=False)

    def __post_init__(self) -> None:
        self.summary = summarize_changes(self.changes)

    @property
    def total_files(self) -> int:
        return sum(s.new + s.updated for s in self.summary.values())


def summarize_changes(changes: list[str]) -> dict[str, ChangeSummary]:
    """Group rsync itemized file changes by top-level project directory."""
    per_project: dict[str, ChangeSummary] = {}
    for line in changes:
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            continue
        flags, path = parts
        if len(flags) < 2 or flags[1] != "f":  # only files, not dirs/links
            continue
        project = path.split("/", 1)[0]
        summary = per_project.setdefault(project, ChangeSummary())
        if "+" in flags:  # e.g. ">f+++++++++" = file did not exist on target
            summary.new += 1
        else:
            summary.updated += 1
    return per_project


def pull_cache_root(local_home: Path) -> Path:
    """The directory holding every remote's pull cache."""
    base = os.environ.get("XDG_CACHE_HOME", "")
    if not os.path.isabs(base):  # the XDG spec says to ignore relative values
        base = str(local_home / ".cache")
    return Path(base) / "claude-hop" / "pull"


def pull_cache_dir(remote: Remote, local_home: Path) -> Path:
    """Where pulls from ``remote`` keep the remote's sessions between runs.

    Keyed by host and home, not the remote's name: renaming a remote keeps
    its cache, and pointing it at another machine never reuses the old one.
    """
    key = hashlib.sha256(f"{remote.host}\0{remote.home}".encode()).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", remote.host or "local")
    return pull_cache_root(local_home) / f"{safe}-{key}"


_CACHE_NAME = re.compile(r"[A-Za-z0-9._-]+-[0-9a-f]{12}")


def _cache_lock(cache: Path) -> Path:
    """The lock beside a cache, so deleting the cache never drops it."""
    return cache.with_name(cache.name + ".lock")


def unused_pull_caches(cfg: Config, local_home: Path) -> list[Path]:
    """Pull caches no remote in ``cfg`` uses (another config may)."""
    root = pull_cache_root(local_home)
    if not root.is_dir():
        return []
    used = {pull_cache_dir(r, local_home) for r in cfg.remotes.values()}
    return sorted(
        p
        for p in root.iterdir()
        if _CACHE_NAME.fullmatch(p.name) and p.is_dir() and not p.is_symlink() and p not in used
    )


def remove_pull_cache(cfg: Config, removed: Remote, local_home: Path) -> Path | None:
    """Delete the pull cache of a remote just removed from ``cfg``, unless
    a remote left in ``cfg`` uses the same one; returns it if deleted."""
    cache = pull_cache_dir(removed, local_home)
    if any(pull_cache_dir(r, local_home) == cache for r in cfg.remotes.values()):
        return None
    if not cache.is_dir() or cache.is_symlink():
        return None
    with _locked(_cache_lock(cache), f"a pull is using {cache}; delete it once that finishes"):
        shutil.rmtree(cache)
    return cache


_CACHEDIR_TAG = (
    "Signature: 8a477f597d28d172789f06886806bc55\n"
    "# This directory holds claude-hop's pull caches; deleting it is safe.\n"
    "# See https://bford.info/cachedir/\n"
)


def _prepare_cache(cache: Path) -> str | None:
    """Create ``cache`` inside a private (0700) claude-hop cache dir that
    backup tools skip: it holds copies of session transcripts. Returns a
    warning when Time Machine could not be told to skip it."""
    top = cache.parent.parent  # .../claude-hop
    top.mkdir(parents=True, exist_ok=True)
    os.chmod(top, 0o700)
    tag = top / "CACHEDIR.TAG"
    if not tag.exists():
        tag.write_text(_CACHEDIR_TAG)
    cache.mkdir(parents=True, exist_ok=True)
    if sys.platform != "darwin":
        return None
    # Time Machine ignores CACHEDIR.TAG. This is what `tmutil addexclusion`
    # sets, without its ~10s round trip; set on every pull, so a failed or
    # removed exclusion is put back.
    try:
        r = subprocess.run(
            ["xattr", "-w", "com.apple.metadata:com_apple_backup_excludeItem",
             "com.apple.backupd", str(top)],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return f"could not exclude {top} from Time Machine: xattr not found"
    if r.returncode != 0:
        return f"could not exclude {top} from Time Machine: {r.stderr.strip()}"
    return None


def _case_clashes(names: Iterable[str]) -> set[str]:
    """Names that differ from another only in case."""
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(name.lower(), []).append(name)
    return {n for group in groups.values() if len(group) > 1 for n in group}


def _real_dir(path: Path) -> None:
    """Make ``path`` a real directory: anything else there (a file, or a
    symlink that could lead a mirror outside the cache) is removed first."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        path.mkdir()
        return
    if stat.S_ISDIR(st.st_mode):
        return
    path.unlink()
    path.mkdir()


def _remove(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _check_project_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise SyncError(f"not a project directory name: {name!r}")


def _cased_slot(cased: Path, name: str) -> Path:
    """Where a case-clashing project lives: its own dir, named after a hash
    of its exact name, so no other spelling can share it."""
    return cased / hashlib.sha256(name.encode()).hexdigest()[:16] / name


def _cased_entries(cased: Path) -> Iterator[tuple[Path, str | None]]:
    """Each slot in ``cased`` and the project it holds (None if broken)."""
    if not cased.is_dir():
        return
    for slot in cased.iterdir():
        inner = os.listdir(slot) if slot.is_dir() and not slot.is_symlink() else []
        name = inner[0] if len(inner) == 1 else None
        if name is not None and _cased_slot(cased, name).parent.name != slot.name:
            name = None
        yield slot, name


def _fetch(
    transport: Transport, cache: Path, names: list[str] | None, *, verify: bool = False
) -> dict[str, Path]:
    """Mirror the remote's projects (or just ``names``) into ``cache``;
    returns every cached project: its remote dir name -> its local dir.

    Projects live in ``raw/<name>``. On a case-insensitive cache, remote
    dirs whose names differ only in case can't share ``raw``: each goes in
    its own ``raw-cased/<hash of name>/<name>``, so each stays an exact
    mirror and keeps its own name for remapping. Clashes are found from the remote's
    full listing, even when only some projects are pulled. ``verify``
    compares contents instead of size and mtime.
    """
    raw, cased = cache / "raw", cache / "raw-cased"
    _real_dir(raw)
    listing: list[str] = []
    if case_insensitive(cache):
        listing = transport.list_remote_dir(transport.remote_projects)
    clashes = _case_clashes(listing)
    on_disk = {e.lower(): e for e in os.listdir(raw)}
    for name in listing:  # a dir renamed only in case on the remote
        old = on_disk.get(name.lower())
        if name not in clashes and old is not None and old != name:
            os.rename(raw / old, raw / name)
    if names is None:
        transport.rsync(
            transport.remote_projects_arg + "/",
            f"{raw}/",
            mirror=True,
            checksum=verify,
            excludes=[f"/{_rsync_literal(n)}" for n in sorted(clashes)],
        )
        fetch = sorted(clashes)

        def keep(n: str) -> bool:
            return n in clashes
    else:
        wanted = {n.lower() for n in names}
        fetch = sorted({*names, *(c for c in clashes if c.lower() in wanted)})

        def keep(n: str) -> bool:
            return n in clashes or n.lower() not in wanted
    for slot, original in list(_cased_entries(cased)):
        if original is None or not keep(original):
            _remove(slot)
    for name in fetch:
        _check_project_name(name)
        if name in clashes:
            _remove(raw / name)  # the merged copy kept before they clashed
            target = _cased_slot(cased, name)
            _real_dir(cased)
            _real_dir(target.parent)
        else:
            target = raw / name
        _real_dir(target)
        transport.rsync(
            transport.remote_arg(f"{transport.remote_projects}/{name}") + "/",
            f"{target}/",
            mirror=True,
            checksum=verify,
        )
    return _cached_projects(cache)


def _cached_projects(cache: Path) -> dict[str, Path]:
    projects: dict[str, Path] = {}
    raw, cased = cache / "raw", cache / "raw-cased"
    for entry in os.scandir(raw):
        if entry.is_dir(follow_symlinks=False):
            projects[entry.name] = Path(entry.path)
    for slot, name in _cased_entries(cased):
        if name is not None and not (slot / name).is_symlink() and (slot / name).is_dir():
            projects[name] = slot / name
    return projects


def _rsync_literal(path: str) -> str:
    """An rsync filter pattern matching exactly ``path``. A backslash
    escapes only in patterns that hold a wildcard character."""
    if any(c in path for c in "*?["):
        return re.sub(r"([\\*?\[])", r"\\\1", path)
    return path


def _type_conflicts(staging: Path, dest: Path, parts: Sequence[str]) -> list[str]:
    """Paths (relative to ``dest``) where merging ``staging`` would replace
    a file with a dir or the reverse, or write through a symlink: rsync
    does either without ``--delete``, losing the local copy."""
    found: list[str] = []

    def visit(rel: str) -> None:
        try:
            st = os.lstat(dest / rel)
        except FileNotFoundError:
            return  # nothing local there, nor below it
        staged_dir = (staging / rel).is_dir()
        if stat.S_ISLNK(st.st_mode) or stat.S_ISDIR(st.st_mode) != staged_dir:
            found.append(rel)
            return
        if staged_dir:
            for child in sorted(os.listdir(staging / rel)):
                visit(f"{rel}/{child}")

    for part in parts:
        if part:
            visit(part[:-1])
        else:
            for child in sorted(os.listdir(staging)):
                visit(child)
    return found


@contextmanager
def _locked(path: Path, busy: str) -> Iterator[int]:
    """Exclusive lock held for the block; yields its descriptor, which
    child processes can inherit to hold the lock too. ``busy`` is the
    error when another process holds it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError(busy) from None
        yield fd
    finally:
        os.close(fd)


def _noop(_msg: str) -> None:
    pass


def _outside_home_error(
    report: OutsideReport, remote: Remote, local_home: Path, *, pull: bool
) -> SyncError:
    """Refusal message with a ready-to-paste mapping snippet built from
    VALIDATED paths only; unvalidated projects are listed, never suggested."""
    verb = "pull" if pull else "push"
    lines = [
        f"{len(report.names)} project(s) are outside the home directory — "
        f"the generic home remap can't place them for {remote.name!r}:"
    ]
    for name in sorted(report.validated):
        lines.append(f"  {name}")
    for name in report.undetermined:
        lines.append(f"  {name}  (path could not be determined)")
    for name in report.ambiguous:
        lines.append(f"  {name}  (session cwd doesn't match the directory name — resolve manually)")
    if report.validated:
        lines += ["", "add a mapping, e.g.:", ""]
        lines.append(f"[remotes.{remote.name}.mappings]")
        for prefix in cluster_prefixes(report.validated.values()):
            base = os.path.basename(prefix)
            if pull:  # validated paths are remote-side: map a local prefix to them
                lines.append(f'"{str(local_home).rstrip("/")}/{base}" = "{prefix}"')
            else:  # validated paths are local: land them under the remote home
                lines.append(f'"{prefix}" = "{remote.home.rstrip("/")}/{base}"')
        lines.append("")
    lines.append(f"or re-run with --force to {verb} them unchanged.")
    return SyncError("\n".join(lines))


def _skipped_newer(
    transport: Transport, src: str, dst: str, excludes: Sequence[str] = ()
) -> list[str]:
    """Files a just-finished -u merge skipped because dst was newer.

    Run AFTER the real transfer: a dry-run with the same flags minus -u
    would now transfer exactly the files -u refused (everything else was
    just synced and compares equal)."""
    skipped = []
    for line in transport.rsync(src, dst, dry_run=True, newer_wins=False, excludes=excludes):
        parts = line.split(maxsplit=1)
        if len(parts) == 2 and len(parts[0]) >= 2 and parts[0][1] == "f":
            skipped.append(parts[1])
    return skipped


def _projects_dir(local_home: Path) -> Path:
    return local_home / ".claude" / "projects"


def resolve_projects(selectors: Sequence[str]) -> list[str]:
    """Turn CLI project selectors into encoded project directory names.

    A selector starting with "-" is an encoded name as shown by ``status``;
    anything else is a filesystem path. Relative paths resolve against the
    current directory; symlinks are kept as typed, because Claude Code keys
    sessions by the literal cwd. Order is preserved, duplicates dropped.
    """
    names: dict[str, None] = {}
    for sel in selectors:
        sel = sel.strip()
        if not sel:
            continue
        if sel.startswith("-"):
            names.setdefault(sel)
            continue
        path = sel if os.path.isabs(sel) else os.path.join(os.getcwd(), sel)
        names.setdefault(encode_path(os.path.normpath(path)))
    return list(names)


def _unknown_projects_error(missing: list[str], known: set[str]) -> SyncError:
    parts = []
    for name in missing:
        close = difflib.get_close_matches(name, known, n=1)
        parts.append(name + (f" (did you mean {close[0]}?)" if close else ""))
    return SyncError(
        "unknown local project(s): " + "; ".join(parts) + " — run claude-hop status for the list"
    )


def push(
    cfg: Config,
    *,
    remote: str | None = None,
    local_home: str | Path | None = None,
    projects: Sequence[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
    verbose: bool = False,
    check_git: bool = False,
    log: Callable[[str], None] = _noop,
) -> SyncReport:
    """Remap local sessions into a staging dir and merge them onto the remote.

    ``remote`` names the target (resolved via config.resolve_remote).
    ``projects`` limits the push to the selected projects (paths or encoded
    names); the optional [sync] extras are skipped when a selection is given.
    """
    target = resolve_remote(cfg, remote)
    local_home = Path(local_home) if local_home else Path.home()
    src = _projects_dir(local_home)
    if not src.is_dir() or not any(src.iterdir()):
        raise SyncError(f"no local sessions at {src}")
    only: set[str] | None = None
    if projects:
        only = set(resolve_projects(projects))
        known = {p.name for p in src.iterdir() if p.is_dir()}
        missing = sorted(only - known)
        if missing:
            raise _unknown_projects_error(missing, known)
    if not force and claude_running():
        raise SyncError(RUNNING_MSG)
    mapper = PathMapper.for_push(local_home, target.home, cfg.merged_mappings(target.name))
    if not force:
        outside = find_outside_home(src, local_home, mapper, only)
        if outside:
            raise _outside_home_error(outside, target, local_home, pull=False)
    transport = Transport(target.host, target.home)
    with tempfile.TemporaryDirectory(prefix="claude-hop-") as tmp:
        staging = Path(tmp) / "projects"
        log("remapping sessions into staging…")
        remap_tree(src, staging, mapper, only=only)
        if not dry_run:
            transport.ensure_remote_projects()
        log("syncing to remote…")
        changes = transport.rsync(
            f"{staging}/", transport.remote_projects_arg + "/", dry_run=dry_run
        )
        skipped: list[str] = []
        if verbose and not dry_run:
            skipped = _skipped_newer(transport, f"{staging}/", transport.remote_projects_arg + "/")
        if only is None:
            changes += _push_extras(cfg, transport, local_home, mapper, Path(tmp), dry_run, log)
    git_notes: list[tuple[str, GitState]] = []
    if check_git and not dry_run:
        git_notes = git_warnings(src, only)
    return SyncReport(changes=changes, dry_run=dry_run, skipped=skipped, git=git_notes)


def pull(
    cfg: Config,
    *,
    remote: str | None = None,
    local_home: str | Path | None = None,
    projects: Sequence[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
    allow_running: bool | None = None,
    refresh: bool = False,
    verbose: bool = False,
    confirm: Callable[[str], bool] = lambda _msg: True,
    log: Callable[[str], None] = _noop,
) -> SyncReport:
    """Fetch remote sessions, remap them for this machine, and merge them in.

    ``remote`` names the source (resolved via config.resolve_remote).
    ``projects`` limits the pull to the selected projects, named by their
    *local* path or encoded name — the selector is translated through the
    mapping and matched against the remote's project list, so a project
    that doesn't exist locally yet is valid. The [sync] extras are skipped
    when a selection is given.

    ``force`` skips the outside-home check and, unless ``allow_running``
    says otherwise, the Claude Code check. ``refresh`` compares the cache
    and the local sessions by content rather than size and mtime, and
    redoes every remapped copy: it repairs what that quick check can miss.
    A dry run updates an existing pull cache (``SyncReport.cache``) but
    never creates one.
    """
    if allow_running is None:
        allow_running = force
    target = resolve_remote(cfg, remote)
    mappings = cfg.merged_mappings(target.name)
    local_home = Path(local_home) if local_home else Path.home()
    dest = _projects_dir(local_home)
    if not allow_running and claude_running():
        raise SyncError(RUNNING_MSG)
    transport = Transport(target.host, target.home)
    remote_names: list[str] | None = None
    if projects:
        push_mapper = PathMapper.for_push(local_home, target.home, mappings)
        remote_names = list(
            dict.fromkeys(push_mapper.remap_dirname(n) for n in resolve_projects(projects))
        )
        for n in remote_names:
            _check_project_name(n)
        missing = [
            n
            for n in remote_names
            if not transport.remote_exists(f"{transport.remote_projects}/{n}")
        ]
        if missing:
            raise SyncError("not found on the remote: " + ", ".join(missing))
    elif not transport.remote_projects_exists():
        raise SyncError(f"no sessions on the remote ({transport.remote_projects} is missing)")
    mapper = PathMapper.for_pull(local_home, target.home, mappings)
    backup: Path | None = None
    cache = pull_cache_dir(target, local_home)
    with ExitStack() as stack:
        locks: list[int] = []
        if not dry_run:
            store_lock = local_home / ".claude" / ".claude-hop.lock"
            store_lock.parent.mkdir(parents=True, exist_ok=True)
            locks.append(stack.enter_context(_locked(
                store_lock, f"another pull is writing to {dest}; wait for it to finish"
            )))
        persistent = not (dry_run and not (cache / "raw").is_dir())
        if persistent:
            warning = _prepare_cache(cache)
            if warning:
                log(warning)
            locks.append(stack.enter_context(_locked(
                _cache_lock(cache), f"another pull is using {cache}; wait for it to finish"
            )))
            for leftover in cache.glob("tmp-*"):  # from an interrupted run
                shutil.rmtree(leftover, ignore_errors=True)
        else:  # a dry run leaves no copy of the remote's sessions behind
            cache = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="claude-hop-")))
        # an rsync outliving a killed pull keeps holding the locks
        transport = dataclasses.replace(transport, pass_fds=tuple(locks))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="tmp-", dir=cache)))
        # raw and staging persist between runs, so each pull transfers and
        # remaps only what changed on the remote since the last one.
        staging = cache / "projects"
        log(f"fetching remote sessions (cache: {cache})…" if persistent
            else "fetching remote sessions…")
        sources = _fetch(transport, cache, remote_names, verify=refresh)
        only = None if remote_names is None else set(remote_names)
        if not force:
            selected = sources if only is None else {
                n: p for n, p in sources.items() if n in only
            }
            outside = find_outside_home_in(selected, local_home, mapper)
            if outside:
                raise _outside_home_error(outside, target, local_home, pull=True)
        log("remapping paths…")
        remapped_anew = sync_remapped_tree(
            sources, staging, mapper, scratch=tmp, rebuild=refresh
        )

        if not dry_run and not allow_running and claude_running():
            raise SyncError(RUNNING_MSG)  # it may have started since the first check
        marker = local_home / ".claude" / _PULL_MARKER
        first_pull = not marker.exists()
        if (
            not dry_run
            and first_pull
            and dest.is_dir()
            and any(dest.iterdir())
            and confirm(f"First pull into existing sessions at {dest} — back them up first?")
        ):
            log("backing up local sessions…")
            backup = _make_backup(dest, local_home)

        if not dry_run:
            dest.mkdir(parents=True, exist_ok=True)
        log("merging into local sessions…")
        changes: list[str] = []
        skipped: list[str] = []
        stale: list[str] = []
        # the cache holds every project ever pulled: a selected pull
        # merges just the selected ones, one project dir at a time
        parts = [""] if only is None else [
            f"{m}/" for m in dict.fromkeys(mapper.remap_dirname(n) for n in sorted(only))
        ]
        conflicts = _type_conflicts(staging, dest, parts)
        for part in parts:
            if part and part[:-1] in conflicts:
                continue  # the project itself is a file or a link locally
            excludes = [
                "/" + _rsync_literal(c[len(part):]) for c in conflicts if c.startswith(part)
            ]
            src, dst = f"{staging}/{part}", f"{dest}/{part}"
            merged = transport.rsync(
                src, dst, dry_run=dry_run, checksum=refresh, excludes=excludes
            )
            newer = (
                _skipped_newer(transport, src, dst, excludes) if verbose and not dry_run else []
            )
            differing: list[str] = []
            if remapped_anew and not refresh and not dry_run:
                # same size and mtime, so the merge kept the old remap
                differing = [
                    line.split(maxsplit=1)[1]
                    for line in transport.rsync(
                        src, dst, dry_run=True, checksum=True, excludes=excludes
                    )
                    if len(line.split(maxsplit=1)) == 2 and line[1:2] == "f"
                ]
            if part:  # rsync reports paths relative to the project dir
                merged = _relabel(merged, part[:-1])
                newer = [f"{part}{path}" for path in newer]
                differing = [f"{part}{path}" for path in differing]
            changes += merged
            skipped += newer
            stale += differing
        if remote_names is None:
            changes += _pull_extras(cfg, transport, local_home, mapper, tmp, dry_run, log)
        if not dry_run:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
    return SyncReport(
        changes=changes,
        dry_run=dry_run,
        backup=backup,
        skipped=skipped,
        conflicts=conflicts,
        stale=stale,
        cache=cache if dry_run and persistent else None,
    )


def _relabel(lines: list[str], prefix: str) -> list[str]:
    """Prefix itemized rsync paths so summaries group them sensibly."""
    out = []
    for line in lines:
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            out.append(f"{parts[0]} {prefix}/{parts[1]}")
    return out


def _push_extras(
    cfg: Config,
    transport: Transport,
    local_home: Path,
    mapper: PathMapper,
    tmp: Path,
    dry_run: bool,
    log: Callable[[str], None],
) -> list[str]:
    """Optional [sync] items: history (remapped) and agents/skills (verbatim)."""
    changes: list[str] = []
    claude_dir = local_home / ".claude"
    history = claude_dir / "history.jsonl"
    if cfg.include_history and history.is_file():
        log("syncing history…")
        staged = tmp / "history.jsonl"
        remap_file(history, staged, mapper)
        changes += transport.rsync(
            str(staged),
            transport.remote_arg(transport.remote_claude_path("history.jsonl")),
            dry_run=dry_run,
        )
    for flag, name in ((cfg.include_agents, "agents"), (cfg.include_skills, "skills")):
        src = claude_dir / name
        if flag and src.is_dir():
            log(f"syncing {name}…")
            changes += _relabel(
                transport.rsync(
                    f"{src}/",
                    transport.remote_arg(transport.remote_claude_path(name)) + "/",
                    dry_run=dry_run,
                ),
                name,
            )
    return changes


def _pull_extras(
    cfg: Config,
    transport: Transport,
    local_home: Path,
    mapper: PathMapper,
    tmp: Path,
    dry_run: bool,
    log: Callable[[str], None],
) -> list[str]:
    changes: list[str] = []
    claude_dir = local_home / ".claude"
    remote_history = transport.remote_claude_path("history.jsonl")
    if cfg.include_history and transport.remote_exists(remote_history):
        log("fetching history…")
        raw = tmp / "history.raw.jsonl"
        staged = tmp / "history.jsonl"
        transport.rsync(transport.remote_arg(remote_history), str(raw))
        remap_file(raw, staged, mapper)
        if not dry_run:
            claude_dir.mkdir(parents=True, exist_ok=True)
        changes += transport.rsync(
            str(staged), str(claude_dir / "history.jsonl"), dry_run=dry_run
        )
    for flag, name in ((cfg.include_agents, "agents"), (cfg.include_skills, "skills")):
        remote_dir = transport.remote_claude_path(name)
        if flag and transport.remote_exists(remote_dir):
            log(f"fetching {name}…")
            changes += _relabel(
                transport.rsync(
                    transport.remote_arg(remote_dir) + "/",
                    f"{claude_dir / name}/",
                    dry_run=dry_run,
                ),
                name,
            )
    return changes


def _make_backup(projects: Path, local_home: Path) -> Path:
    backups = local_home / ".claude" / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for n in itertools.count():
        path = backups / f"claude-hop-projects-{stamp}{f'-{n}' if n else ''}.tar.gz"
        try:  # "x": never overwrite an earlier backup
            with open(path, "xb") as fh, tarfile.open(fileobj=fh, mode="w:gz") as tar:
                tar.add(projects, arcname="projects")
        except FileExistsError:
            continue
        return path
    raise AssertionError("unreachable")
