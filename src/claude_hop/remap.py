"""Pure path-remapping logic.

Claude Code stores sessions under ``~/.claude/projects/<encoded>/``, where
``<encoded>`` is the project's absolute path with every non-alphanumeric
character replaced by ``-`` (``/home/alice/work/webshop`` becomes
``-home-alice-work-webshop``). The same absolute paths also appear inside the
session JSONL files (``cwd`` fields, file paths in tool calls). Syncing
sessions between machines whose homes differ therefore requires rewriting
both the directory names and the file contents; this module implements that
rewrite as ordered, single-pass string substitution.
"""

from __future__ import annotations

import filecmp
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

_ENCODE_RE = re.compile(r"[^A-Za-z0-9]")

# Boundaries for matching a source path inside raw JSONL text. A match must
# not sit inside a longer path segment on either side: "/home/al" must match
# in '"cwd":"/home/al/x"' but not in "/home/alice/x" or "/backup/home/al/x".
# "/" is the segment separator, so it is a valid neighbour; word characters
# (unicode-aware), ".", and "-" would extend the segment, so they are not.
_RAW_PREFIX = r"(?<![\w.-])"
_RAW_SUFFIX = r"(?![\w.-])"

# Encoded directory names always start with the encoding of the leading "/",
# so a legitimate match can only sit at the start of the name. The suffix
# guard stops "-home-al" from matching inside "-home-alice-x" ("-" is the
# only separator left after encoding).
_ENC_PREFIX = r"\A"
_ENC_SUFFIX = r"(?![A-Za-z0-9])"


def encode_path(path: str | Path) -> str:
    """Encode an absolute path the way Claude Code names project dirs."""
    return _ENCODE_RE.sub("-", str(path))


def _normalize(path: str | Path, what: str) -> str:
    s = str(path)
    if not s.startswith("/"):
        raise ValueError(f"{what} must be an absolute path, got {s!r}")
    s = s.rstrip("/")
    if not s:
        raise ValueError(f"{what} must not be the filesystem root")
    return s


def _compile(
    pairs: Iterable[tuple[str, str]], prefix: str, suffix: str, space: str
) -> tuple[re.Pattern[str] | None, dict[str, str]]:
    table: dict[str, str] = {}
    for src, dst in pairs:
        if src in table and table[src] != dst:
            raise ValueError(
                f"ambiguous {space} mapping: {src!r} maps to both {table[src]!r} and {dst!r}"
            )
        table[src] = dst
    if not table:
        return None, table
    # Longest alternative first: regex alternation is ordered, so the most
    # specific mapping wins at any given position.
    alts = sorted(table, key=len, reverse=True)
    pattern = prefix + "(?:" + "|".join(map(re.escape, alts)) + ")" + suffix
    return re.compile(pattern), table


class PathMapper:
    """Ordered path replacements for raw text and encoded directory names.

    Substitution is a single regex pass: each position in the input is
    rewritten at most once, so the output of one mapping can never be
    re-matched by another (sequential ``str.replace`` chains would).
    """

    def __init__(self, pairs: Iterable[tuple[str | Path, str | Path]]):
        cleaned = [
            (_normalize(src, "mapping source"), _normalize(dst, "mapping target"))
            for src, dst in pairs
        ]
        cleaned.sort(key=lambda p: len(p[0]), reverse=True)
        self.pairs: tuple[tuple[str, str], ...] = tuple(cleaned)
        self._raw_re, self._raw_table = _compile(self.pairs, _RAW_PREFIX, _RAW_SUFFIX, "path")
        enc_pairs = [(encode_path(s), encode_path(d)) for s, d in self.pairs]
        self._enc_re, self._enc_table = _compile(enc_pairs, _ENC_PREFIX, _ENC_SUFFIX, "encoded")

    @classmethod
    def for_push(
        cls,
        local_home: str | Path,
        remote_home: str | Path,
        mappings: Mapping[str, str] | None = None,
    ) -> PathMapper:
        """Mapper for local → remote. Explicit ``mappings`` take priority over
        the generic home remap (longest-source-first ordering guarantees it)."""
        pairs: list[tuple[str | Path, str | Path]] = list((mappings or {}).items())
        pairs.append((local_home, remote_home))
        return cls(pairs)

    @classmethod
    def for_pull(
        cls,
        local_home: str | Path,
        remote_home: str | Path,
        mappings: Mapping[str, str] | None = None,
    ) -> PathMapper:
        """Mapper for remote → local: the push mapper with every pair swapped."""
        return cls.for_push(local_home, remote_home, mappings).inverted()

    def inverted(self) -> PathMapper:
        return PathMapper([(dst, src) for src, dst in self.pairs])

    def remap_text(self, text: str) -> str:
        """Rewrite every path occurrence in raw text (JSONL contents)."""
        if self._raw_re is None:
            return text
        return self._raw_re.sub(lambda m: self._raw_table[m.group(0)], text)

    def remap_dirname(self, name: str) -> str:
        """Rewrite an encoded project directory name."""
        if self._enc_re is None:
            return name
        return self._enc_re.sub(lambda m: self._enc_table[m.group(0)], name)


def remap_tree(
    src_root: Path,
    dest_root: Path,
    mapper: PathMapper,
    only: set[str] | None = None,
) -> None:
    """Copy a projects tree into ``dest_root``, renaming each project
    directory and rewriting path strings inside every ``.jsonl`` file.
    ``only`` limits the copy to the named project directories.

    ``src_root`` is never modified; mtimes are preserved so a later
    ``rsync -u`` merge keeps whichever side is newer.
    """
    dest_root.mkdir(parents=True, exist_ok=True)
    for proj in sorted(p for p in src_root.iterdir() if p.is_dir()):
        if only is not None and proj.name not in only:
            continue
        target = dest_root / mapper.remap_dirname(proj.name)
        target.mkdir(parents=True, exist_ok=True)
        for f in sorted(proj.rglob("*")):
            out = target / f.relative_to(proj)
            if f.is_dir():
                out.mkdir(parents=True, exist_ok=True)
            elif f.suffix == ".jsonl":
                remap_file(f, out, mapper)
            else:
                shutil.copy2(f, out)


# Bump whenever remap_text/remap_dirname/remap_file would produce different
# output for the same input: every cached remapped copy is then redone.
REMAP_FORMAT = 1


@dataclass
class StagedTree:
    """What ``sync_remapped_tree`` left in its dest dir."""

    # rebuilt because the mappings or REMAP_FORMAT changed
    changed: bool
    # every output, relative to the dest dir -> (source project, is a dir)
    entries: dict[str, tuple[str, bool]]
    # outputs that more than one source project provides, with different
    # contents (the last project in sorted order won)
    collisions: list[str]


def _fingerprint_of(mapper: PathMapper) -> dict:
    return {"format": REMAP_FORMAT, "pairs": [list(p) for p in mapper.pairs]}


def staging_outdated(dest_root: Path, mapper: PathMapper) -> bool:
    """Whether ``dest_root`` was made with other mappings or format."""
    previous, _files = _read_manifest(*_manifest_paths(dest_root))
    return previous is not None and previous != _fingerprint_of(mapper)


def _manifest_paths(dest_root: Path) -> tuple[Path, Path]:
    return (
        dest_root.with_name(dest_root.name + ".manifest"),
        dest_root.with_name(dest_root.name + ".mapper"),  # 0.4.x-era stamp
    )


def sync_remapped_tree(
    sources: Mapping[str, Path],
    dest_root: Path,
    mapper: PathMapper,
    *,
    scratch: Path,
    fold: bool,
    rebuild: bool = False,
) -> StagedTree:
    """Keep ``dest_root`` the remapped form of ``sources`` (project dir name
    -> the dir holding it), rewriting only what changed since the last call.

    ``remap_tree`` rebuilds everything; this is its incremental form for a
    staging dir that outlives one run. Only real directories and regular
    files are read or written: symlinks, FIFOs and the like are skipped in
    the sources and removed from ``dest_root``, and no link is followed.
    A manifest beside ``dest_root`` (not in it: it is merged as is)
    records, for every output, which source file produced it and that
    file's size, mtime and inode (rsync replaces a file through a new
    inode). An output is redone when any of those changed, when another
    source now wins its path, or when the output itself was touched.
    Outputs whose source disappeared are dropped. Different mappings or a
    new ``REMAP_FORMAT`` redo everything, as does ``rebuild``. Temp files
    go in ``scratch``, which must be on the same filesystem and outside
    ``dest_root``.

    ``fold`` treats names that differ only in case as the same (set it when
    the cache or the session store is case-insensitive); existing outputs
    are then respelled to match their source. When several projects remap
    to the same directory, the last one in sorted order wins for a file
    both have; files only one of them has are all kept.
    """
    manifest_path, legacy_stamp = _manifest_paths(dest_root)
    fingerprint = _fingerprint_of(mapper)
    previous, files = _read_manifest(manifest_path, legacy_stamp)
    changed = previous is not None and previous != fingerprint
    if changed or rebuild or previous is None:
        files = {}
        _remove_any(dest_root)
    legacy_stamp.unlink(missing_ok=True)
    if not _is_real_dir(dest_root):
        _remove_any(dest_root)
        dest_root.mkdir(parents=True)

    def key(rel: str) -> str:
        return rel.lower() if fold else rel

    # Plan every output first, so a project that shares its target dir with
    # another can't treat the other's files as stale.
    plan: dict[str, tuple[str, str, Path, bool]] = {}  # key -> (project, rel, source, is dir)
    collided: dict[str, str] = {}  # key -> rel
    targets: dict[str, str] = {}
    for name in sorted(sources):
        proj = sources[name]
        if not _is_real_dir(proj):
            continue
        target = mapper.remap_dirname(name)
        target = targets.setdefault(key(target), target)
        plan[key(target)] = (name, target, proj, True)
        blocked: list[str] = []  # dirs whose path another project's file holds
        for sub, is_dir in _walk_real(proj):
            rel = f"{target}/{sub}"
            k = key(rel)
            if any(k.startswith(b + "/") for b in blocked):
                continue
            earlier = plan.get(k)
            if earlier is not None and earlier[3] != is_dir:
                # a file and a dir at one path, from two projects: the first wins
                if is_dir:
                    blocked.append(k)
                continue
            if earlier is not None and not is_dir and not _same_bytes(earlier[2], proj / sub):
                collided[k] = rel
            plan[k] = (name, rel, proj / sub, is_dir)

    if fold:
        _respell(dest_root, [rel for _n, rel, _f, _d in plan.values()])

    written: dict[str, list] = {}
    try:
        for k, (name, rel, f, is_dir) in sorted(plan.items()):
            out = dest_root / rel
            if is_dir:
                if not _is_real_dir(out):
                    _remove_any(out)
                    out.mkdir()
                continue
            if _is_real_dir(out):
                shutil.rmtree(out)
            st = f.stat(follow_symlinks=False)
            src_id = f"{name}/{f.relative_to(sources[name])}"
            entry = [src_id, st.st_size, st.st_mtime_ns, st.st_ino]
            if files.get(k) == entry + _out_stat(out):
                written[k] = files[k]
                continue
            fd, tmp_name = tempfile.mkstemp(dir=scratch)
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                if f.suffix == ".jsonl":
                    remap_file(f, tmp, mapper)
                else:
                    shutil.copy2(f, tmp)
                os.replace(tmp, out)
            finally:
                tmp.unlink(missing_ok=True)
            written[k] = entry + _out_stat(out)
    finally:
        # what is on disk now, even if a later file failed
        _write_manifest(manifest_path, fingerprint, written)

    for dirpath, dirnames, filenames in os.walk(dest_root, topdown=False):
        for entry_name in dirnames + filenames:
            path = Path(dirpath) / entry_name
            planned = plan.get(key(str(path.relative_to(dest_root))))
            if planned is None or planned[3] != _is_real_dir(path):
                _remove_any(path)
    return StagedTree(
        changed=changed,
        entries={rel: (name, is_dir) for name, rel, _f, is_dir in plan.values()},
        collisions=sorted(collided.values()),
    )


def _walk_real(root: Path) -> Iterator[tuple[str, bool]]:
    """(path relative to ``root``, is a dir) for every real directory and
    regular file below ``root``, sorted, without following symlinks."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        prefix = "" if rel_dir == "." else rel_dir + "/"
        kept = []
        for name in dirnames:
            if stat.S_ISDIR(os.lstat(os.path.join(dirpath, name)).st_mode):
                kept.append(name)
        dirnames[:] = kept  # os.walk lists symlinks to dirs here; never enter them
        found = [(prefix + name, True) for name in kept]
        for name in filenames:
            if stat.S_ISREG(os.lstat(os.path.join(dirpath, name)).st_mode):
                found.append((prefix + name, False))
        yield from sorted(found)


def _respell(dest_root: Path, rels: Iterable[str]) -> None:
    """On a case-insensitive filesystem, rename existing entries whose
    spelling differs from the planned one (a remote case-only rename)."""
    children: dict[str, set[str]] = {}
    for rel in rels:
        parent, _, name = rel.rpartition("/")
        children.setdefault(parent, set()).add(name)
    for parent in sorted(children, key=lambda p: (p.count("/"), p) if p else (-1, "")):
        d = dest_root / parent if parent else dest_root
        if not _is_real_dir(d):
            continue
        on_disk = {n.lower(): n for n in os.listdir(d)}
        for name in children[parent]:
            actual = on_disk.get(name.lower())
            if actual is not None and actual != name:
                os.rename(d / actual, d / name)


def _same_bytes(a: Path, b: Path) -> bool:
    return filecmp.cmp(a, b, shallow=False)


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _remove_any(path: Path) -> None:
    """Remove whatever is at ``path`` (never following a symlink)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def _out_stat(out: Path) -> list:
    try:
        o = out.stat(follow_symlinks=False)
    except FileNotFoundError:
        return [None, None]
    if not stat.S_ISREG(o.st_mode):
        return [None, None]
    return [o.st_size, o.st_mtime_ns]


def _valid_files(files: object) -> bool:
    return isinstance(files, dict) and all(
        isinstance(k, str)
        and isinstance(v, list)
        and len(v) == 6
        and isinstance(v[0], str)
        and all(isinstance(n, int) and not isinstance(n, bool) for n in v[1:])
        for k, v in files.items()
    )


def _read_manifest(path: Path, legacy: Path) -> tuple[dict | None, dict[str, list]]:
    """The (format, pairs) a staging dir was made with, and its outputs;
    (None, {}) when there is no usable record."""
    try:
        data = json.loads(path.read_text())
        fingerprint = {"format": data["format"], "pairs": data["pairs"]}
        if (
            isinstance(fingerprint["format"], int)
            and isinstance(fingerprint["pairs"], list)
            and _valid_files(data["files"])
        ):
            return fingerprint, data["files"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:  # 0.4.x-era pull caches kept only a stamp
        data = json.loads(legacy.read_text())
        if isinstance(data["format"], int) and isinstance(data["pairs"], list):
            return {"format": data["format"], "pairs": [list(p) for p in data["pairs"]]}, {}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, {}


def _write_manifest(path: Path, fingerprint: dict, files: dict[str, list]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({**fingerprint, "files": files}))
    os.replace(tmp, path)


def case_insensitive(directory: Path) -> bool:
    """Whether names in ``directory`` that differ only in case collide."""
    fd, probe = tempfile.mkstemp(prefix=".Case-Probe-", dir=directory)
    os.close(fd)
    try:
        return os.path.exists(os.path.join(directory, os.path.basename(probe).swapcase()))
    finally:
        os.unlink(probe)


def remap_file(src: Path, out: Path, mapper: PathMapper) -> None:
    """Copy one text file with path strings rewritten, mtime preserved."""
    data = src.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        # Not valid UTF-8: copying verbatim beats corrupting it with
        # replacement characters. Its paths stay unmapped, but the file
        # survives the round trip byte-identical.
        shutil.copy2(src, out)
        return
    out.write_text(mapper.remap_text(text), encoding="utf-8")
    shutil.copystat(src, out)
