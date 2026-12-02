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

import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping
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


def sync_remapped_tree(
    sources: Mapping[str, Path],
    dest_root: Path,
    mapper: PathMapper,
    *,
    scratch: Path,
    rebuild: bool = False,
) -> bool:
    """Keep ``dest_root`` the remapped form of ``sources`` (project dir name
    -> the dir holding it), rewriting only what changed since the last call.

    ``remap_tree`` rebuilds everything; this is its incremental form for a
    staging dir that outlives one run. A manifest beside ``dest_root`` (not
    in it: it is merged as is) records, for every output, which source file
    produced it and that file's size, mtime, ctime and inode. An output is
    redone when any of those changed, when another source now wins its path,
    or when the output itself was touched. Outputs whose source disappeared
    are dropped. Different mappings or a new ``REMAP_FORMAT`` redo
    everything, as does ``rebuild``. Temp files go in ``scratch``, which
    must be on the same filesystem and outside ``dest_root``.

    When several projects remap to the same directory, the last one in
    sorted order wins for a file both have; files only one of them has are
    all kept. On a case-insensitive filesystem, names that differ only in
    case count as the same. Symlinks are skipped.

    Returns whether an existing copy made with other mappings (or another
    format) was discarded.
    """
    manifest_path = dest_root.with_name(dest_root.name + ".manifest")
    legacy_stamp = dest_root.with_name(dest_root.name + ".mapper")
    fingerprint = {"format": REMAP_FORMAT, "pairs": [list(p) for p in mapper.pairs]}
    previous, files = _read_manifest(manifest_path, legacy_stamp)
    changed = previous is not None and previous != fingerprint
    if changed or rebuild or previous is None:
        files = {}
        if dest_root.exists():
            shutil.rmtree(dest_root)
    legacy_stamp.unlink(missing_ok=True)
    dest_root.mkdir(parents=True, exist_ok=True)
    fold = case_insensitive(scratch)  # probe outside the merged tree
    for stray in dest_root.iterdir():
        if not stray.is_dir() or stray.is_symlink():
            stray.unlink()  # only project dirs belong at the top: it is merged as is

    def key(path: Path) -> str:
        rel = str(path.relative_to(dest_root))
        return rel.lower() if fold else rel

    # Plan every output first, so a project that shares its target dir with
    # another can't treat the other's files as stale.
    plan: dict[str, tuple[str, Path, Path]] = {}  # key -> (source id, source, output)
    targets: dict[str, Path] = {}
    for name in sorted(sources):
        proj = sources[name]
        if proj.is_symlink() or not proj.is_dir():
            continue
        target = dest_root / mapper.remap_dirname(name)
        target = targets.setdefault(key(target), target)
        plan[key(target)] = (name, proj, target)
        blocked: list[str] = []  # dirs whose path another project's file holds
        for f in sorted(proj.rglob("*")):
            if f.is_symlink():
                continue  # sessions hold none; a remote link means nothing here
            out = target / f.relative_to(proj)
            k = key(out)
            if any(k.startswith(b + "/") for b in blocked):
                continue
            if k in plan and plan[k][1].is_dir() != f.is_dir():
                # a file and a dir at one path, from two projects: the first wins
                if f.is_dir():
                    blocked.append(k)
                continue
            plan[k] = (f"{name}/{f.relative_to(proj)}", f, out)

    written: dict[str, list] = {}
    try:
        for k, (src_id, f, out) in sorted(plan.items()):
            if f.is_dir():
                if out.is_symlink() or (out.exists() and not out.is_dir()):
                    out.unlink()
                out.mkdir(parents=True, exist_ok=True)
                continue
            if out.is_dir() and not out.is_symlink():
                shutil.rmtree(out)
            entry = _fingerprint(src_id, f)
            if files.get(k) == entry + _out_stat(out):
                written[k] = files[k]
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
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

    for target in targets.values():
        for stale in sorted(target.rglob("*"), reverse=True):
            if key(stale) not in plan:
                if stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale)
                else:
                    stale.unlink()
    for leftover in dest_root.iterdir():
        if key(leftover) not in targets:
            shutil.rmtree(leftover)
    return changed


def _fingerprint(src_id: str, src: Path) -> list:
    s = src.stat(follow_symlinks=False)
    return [src_id, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino]


def _out_stat(out: Path) -> list:
    try:
        o = out.stat(follow_symlinks=False)
    except FileNotFoundError:
        return [None, None]
    return [o.st_size, o.st_mtime_ns]


def _read_manifest(path: Path, legacy: Path) -> tuple[dict | None, dict[str, list]]:
    """The (format, pairs) a staging dir was made with, and its outputs."""
    try:
        data = json.loads(path.read_text())
        return {"format": data["format"], "pairs": data["pairs"]}, data["files"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:  # 0.4.x pull caches kept only a stamp
        data = json.loads(legacy.read_text())
        return {"format": data["format"], "pairs": [list(p) for p in data["pairs"]]}, {}
    except (OSError, ValueError, KeyError, TypeError):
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
