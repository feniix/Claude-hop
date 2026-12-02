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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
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
    staging_outdated,
    sync_remapped_tree,
)
from claude_hop.transport import Transport, local_rsync_version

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
    # local files more than one remote project provides, with different contents
    collisions: list[str] = field(default_factory=list)
    # remote paths not pulled: they differ from a sibling only in case
    unrepresentable: list[str] = field(default_factory=list)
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


def _prepare_cache(cache: Path, sessions: Path) -> str | None:
    """Create ``cache`` inside a private (0700) claude-hop cache dir that
    backup tools skip: it holds copies of session transcripts. Returns a
    warning when Time Machine could not be told to skip it.

    The dirs claude-hop owns there must be real dirs, and the cache must not
    overlap the session store: the cache is mirrored with ``--delete``."""
    top = cache.parent.parent  # .../claude-hop
    for managed in (top, cache.parent, cache):
        if managed.is_symlink():
            raise SyncError(f"{managed} is a symlink; remove it so claude-hop can make its cache")
    real_cache = cache.parent.resolve() / cache.name
    real_sessions = sessions.resolve()
    if real_cache.is_relative_to(real_sessions) or real_sessions.is_relative_to(real_cache):
        raise SyncError(f"the pull cache {cache} overlaps the session store {sessions}")
    top.mkdir(parents=True, exist_ok=True)
    os.chmod(top, 0o700)
    tag = top / "CACHEDIR.TAG"
    if not tag.exists():
        tag.write_text(_CACHEDIR_TAG)
    cache.parent.mkdir(exist_ok=True)
    cache.mkdir(exist_ok=True)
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


def _nested_clashes(tree: Iterable[str]) -> dict[str, list[str]]:
    """Per project, the paths inside it (relative to it) whose names differ
    from a sibling's only in case: a case-insensitive filesystem can't hold
    both, so neither is pulled."""
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for path in tree:
        project, _, rel = path.partition("/")
        if rel:
            groups.setdefault((project, rel.lower()), []).append((project, rel))
    clashing: dict[str, list[str]] = {}
    for group in groups.values():
        if len(group) > 1:
            for project, rel in group:
                clashing.setdefault(project, []).append(rel)
    return {p: _outermost(sorted(rels)) for p, rels in clashing.items()}


def _outermost(paths: list[str]) -> list[str]:
    """``paths`` without those inside another one (sorted input)."""
    kept: list[str] = []
    for path in paths:
        if not any(path.startswith(k + "/") for k in kept):
            kept.append(path)
    return kept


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


def _remove_inside(root: Path, rel: str) -> None:
    """Remove ``root/rel`` unless a component on the way is not a real
    directory (it would lead out of ``root``)."""
    parts = rel.split("/")
    d = root
    for part in parts[:-1]:
        d = d / part
        try:
            if not stat.S_ISDIR(os.lstat(d).st_mode):
                return
        except FileNotFoundError:
            return
    _remove(d / parts[-1])


def _own_tree(root: Path) -> None:
    """Make every dir in ``root`` writable and every file readable by its
    owner. rsync copies the remote's modes, and openrsync (macOS's rsync)
    ignores ``--chmod``: a read-only remote dir would wedge the cache."""
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [".", *dirnames, *filenames]:
            path = os.path.join(dirpath, name)
            st = os.lstat(path)
            need = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
            if stat.S_ISLNK(st.st_mode) or st.st_mode & need == need:
                continue
            os.chmod(path, stat.S_IMODE(st.st_mode) | need)


def _check_project_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise SyncError(f"not a project directory name: {name!r}")


def _cased_slot(cased: Path, name: str) -> Path:
    """Where a case-clashing project lives: its own dir, named after a hash
    of its exact name, so no other spelling can share it."""
    return cased / hashlib.sha256(name.encode()).hexdigest()[:16] / name


def _cased_entries(cased: Path) -> Iterator[tuple[Path, str | None]]:
    """Each slot in ``cased`` and the project it holds (None if broken)."""
    if not cased.is_dir() or cased.is_symlink():
        return
    for slot in cased.iterdir():
        inner = os.listdir(slot) if slot.is_dir() and not slot.is_symlink() else []
        name = inner[0] if len(inner) == 1 else None
        if name is not None and _cased_slot(cased, name).parent.name != slot.name:
            name = None
        yield slot, name


@dataclass
class _Fetched:
    projects: dict[str, Path]  # every cached project: remote dir name -> local dir
    unrepresentable: list[str]  # remote paths left out: they differ only in case


def _fetch(
    transport: Transport,
    cache: Path,
    names: list[str] | None,
    *,
    tree: list[str] | None,
    verify: bool = False,
    ns_times: bool = False,
) -> _Fetched:
    """Mirror the remote's projects (or just ``names``) into ``cache``.

    Projects live in ``raw/<name>``. ``tree`` is the remote's full listing,
    given when the cache or the session store is case-insensitive. Then
    remote dirs whose names differ only in case each go in their own
    ``raw-cased/<hash of name>/<name>``, so each stays an exact mirror and
    keeps its own name for remapping; and paths inside a project that differ
    from a sibling only in case are left out (and reported), since neither
    filesystem could hold both. ``verify`` compares contents instead of size
    and mtime; ``ns_times`` compares mtimes to the nanosecond.
    """
    raw, cased = cache / "raw", cache / "raw-cased"
    _real_dir(raw)
    _own_tree(raw)
    top = sorted({p.split("/", 1)[0] for p in tree}) if tree is not None else []
    clashes = _case_clashes(top)
    nested = _nested_clashes(tree) if tree is not None else {}
    on_disk = {e.lower(): e for e in os.listdir(raw)}
    for name in top:  # a dir renamed only in case on the remote
        old = on_disk.get(name.lower())
        if name not in clashes and old is not None and old != name:
            os.rename(raw / old, raw / name)
    opts = {"mirror": True, "checksum": verify, "ns_times": ns_times}
    if names is None:
        excludes = [f"/{_rsync_literal(n)}" for n in sorted(clashes)]
        excludes += [
            f"/{_rsync_literal(f'{p}/{rel}')}"
            for p, rels in sorted(nested.items())
            if p not in clashes
            for rel in rels
        ]
        transport.rsync(
            transport.remote_projects_arg + "/", f"{raw}/", excludes=excludes, **opts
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
        _own_tree(target)
        transport.rsync(
            transport.remote_arg(f"{transport.remote_projects}/{name}") + "/",
            f"{target}/",
            excludes=[f"/{_rsync_literal(rel)}" for rel in nested.get(name, [])],
            **opts,
        )
    projects = _cached_projects(cache)
    unrepresentable = []
    for project, rels in sorted(nested.items()):
        if project in projects:
            for rel in rels:  # cached before the clash appeared
                _remove_inside(projects[project], rel)
            unrepresentable += [f"{project}/{rel}" for rel in rels]
    _own_tree(raw)
    if cased.is_dir():
        _own_tree(cased)
    return _Fetched(projects, unrepresentable)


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


@dataclass
class _MergePlan:
    paths: list[str]  # to hand rsync, relative to the session store
    conflicts: list[str]  # a file on one side, a dir or a link on the other
    newer: list[str]  # the local copy is newer, to the nanosecond


def _merge_plan(staging: Path, dest: Path, entries: Mapping[str, bool]) -> _MergePlan:
    """Decide what the merge may write. rsync without ``--delete`` still
    replaces a file with a dir (or the reverse) and writes through a
    symlink, losing the local copy, so such paths are left out. And
    ``rsync -u`` compares mtimes to the second at best: a local file newer
    by a fraction of a second would be overwritten, so those are left out
    here, comparing nanoseconds.

    ``entries`` maps each staged path (relative to ``staging``) to whether
    it is a dir."""
    states: dict[str, str] = {}

    def local(rel: str) -> str:  # missing | dir | file | other | blocked
        if rel not in states:
            parent = rel.rpartition("/")[0]
            above = local(parent) if parent else "dir"
            if above == "missing":
                states[rel] = "missing"
            elif above != "dir":
                states[rel] = "blocked"
            else:
                try:
                    mode = os.lstat(dest / rel).st_mode
                except FileNotFoundError:
                    states[rel] = "missing"
                else:
                    states[rel] = (
                        "dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"
                    )
        return states[rel]

    plan = _MergePlan([], [], [])
    conflicts: set[str] = set()
    for rel in sorted(entries):
        is_dir = entries[rel]
        state = local(rel)
        if state == "blocked":
            parts = rel.split("/")
            for i in range(1, len(parts)):  # report the ancestor in the way
                ancestor = "/".join(parts[:i])
                if local(ancestor) not in ("dir", "missing"):
                    conflicts.add(ancestor)
                    break
            continue
        if state == "missing":
            plan.paths.append(rel)
        elif is_dir:
            if state == "dir":
                plan.paths.append(rel)
            else:
                conflicts.add(rel)
        elif state != "file":
            conflicts.add(rel)
        elif os.lstat(dest / rel).st_mtime_ns > os.lstat(staging / rel).st_mtime_ns:
            plan.newer.append(rel)
        else:
            plan.paths.append(rel)
    plan.conflicts = sorted(conflicts)
    return plan


def _write_list(path: Path, paths: Iterable[str]) -> Path:
    path.write_bytes(b"".join(os.fsencode(p) + b"\0" for p in paths))
    return path


@contextmanager
def _locked(path: Path, busy: str) -> Iterator[int]:
    """Exclusive lock held for the block; yields its descriptor, which
    child processes can inherit to hold the lock too. ``busy`` is the
    error when another process holds it."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise SyncError(f"could not open the lock {path}: {e}") from None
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
        # a symlinked project would be followed: its target's sessions aren't its own
        missing = [
            n
            for n in remote_names
            if not transport.is_real_dir(f"{transport.remote_projects}/{n}")
        ]
        if missing:
            raise SyncError(
                "not found on the remote (or not a directory): " + ", ".join(missing)
            )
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
            warning = _prepare_cache(cache, dest)
            if warning:
                log(warning)
            locks.append(stack.enter_context(_locked(
                _cache_lock(cache), f"another pull is using {cache}; wait for it to finish"
            )))
            for leftover in cache.glob("tmp-*"):  # from an interrupted run
                _remove(leftover)
        else:  # a dry run leaves no copy of the remote's sessions behind
            cache = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="claude-hop-")))
        # an rsync outliving a killed pull keeps holding the locks
        transport = dataclasses.replace(transport, pass_fds=tuple(locks))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="tmp-", dir=cache)))
        fold = case_insensitive(cache) or case_insensitive(_nearest_dir(dest))
        remote_rsync, tree = transport.survey(tree=fold)
        local_rsync = local_rsync_version()
        # nanosecond mtimes cross only between GNU rsyncs that carry them
        ns_fetch = (local_rsync or (0,)) >= (3, 1, 3) and (remote_rsync or (0,)) >= (3, 1, 0)
        ns_merge = (local_rsync or (0,)) >= (3, 1, 3)

        # raw and staging persist between runs, so each pull transfers and
        # remaps only what changed on the remote since the last one.
        staging = cache / "projects"
        log(f"fetching remote sessions (cache: {cache})…" if persistent
            else "fetching remote sessions…")
        fetched = _fetch(
            transport, cache, remote_names, tree=tree, verify=refresh, ns_times=ns_fetch
        )
        sources = fetched.projects
        only = None if remote_names is None else set(remote_names)
        if not force:
            selected = sources if only is None else {
                n: p for n, p in sources.items() if n in only
            }
            outside = find_outside_home_in(selected, local_home, mapper)
            if outside:
                raise _outside_home_error(outside, target, local_home, pull=True)
        # a mapping change can leave old paths in local copies rsync won't
        # see as changed; check them on the next real pull, however it ends
        pending = cache / "check-local-copies"
        if persistent and staging_outdated(staging, mapper):
            pending.touch()
        log("remapping paths…")
        staged = sync_remapped_tree(
            sources, staging, mapper, scratch=tmp, fold=fold, rebuild=refresh
        )
        # a selected pull merges only what the selected projects provide,
        # even where they share a local dir with projects it didn't fetch
        entries = {
            rel: is_dir
            for rel, (origin, is_dir) in staged.entries.items()
            if only is None or origin in only
        }
        merged_dirs = None if only is None else {mapper.remap_dirname(n).lower() for n in only}
        collisions = [
            rel
            for rel in staged.collisions
            if merged_dirs is None or rel.split("/", 1)[0].lower() in merged_dirs
        ]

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
        if not dry_run and not allow_running and claude_running():
            # it may have started during the fetch, the prompt or the backup
            raise SyncError(RUNNING_MSG)

        if not dry_run:
            dest.mkdir(parents=True, exist_ok=True)
        log("merging into local sessions…")
        plan = _merge_plan(staging, dest, entries)
        listing = _write_list(tmp / "merge-list", plan.paths)
        merge = {"files_from": listing, "excludes": (), "ns_times": ns_merge}
        changes = transport.rsync(
            f"{staging}/", f"{dest}/", dry_run=dry_run, checksum=refresh, **merge
        )
        stale: list[str] = []
        if not dry_run and persistent:
            if pending.exists() and not refresh:
                # same size and mtime as before the mapping change, so the
                # merge kept the old remap: report, never overwrite unasked
                stale = [
                    line.split(maxsplit=1)[1]
                    for line in transport.rsync(
                        f"{staging}/", f"{dest}/", dry_run=True, checksum=True, **merge
                    )
                    if line[1:2] == "f" and len(line.split(maxsplit=1)) == 2
                ]
            if not stale:
                pending.unlink(missing_ok=True)
        if remote_names is None:
            changes += _pull_extras(cfg, transport, local_home, mapper, tmp, dry_run, log)
        if not dry_run:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
    return SyncReport(
        changes=changes,
        dry_run=dry_run,
        backup=backup,
        skipped=plan.newer if verbose else [],
        conflicts=plan.conflicts,
        stale=stale,
        collisions=collisions,
        unrepresentable=fetched.unrepresentable,
        cache=cache if dry_run and persistent else None,
    )


def _nearest_dir(path: Path) -> Path:
    """``path`` or its closest existing ancestor."""
    while not path.is_dir():
        path = path.parent
    return path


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
