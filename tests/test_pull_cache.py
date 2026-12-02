"""The pull cache: remote sessions and their remapped copies persist between
pulls, so a pull transfers and rewrites only what changed."""

import json
import os
import stat
import tarfile
import tempfile
import time
from pathlib import Path

import pytest

from claude_hop import remap, sync
from claude_hop.config import Remote
from claude_hop.remap import PathMapper, encode_path, sync_remapped_tree
from claude_hop.transport import Transport
from conftest import local_cfg, make_session, requires_rsync, session_cwd

pytestmark = requires_rsync


def local_out(local, rel, name="s1.jsonl"):
    return local / ".claude" / "projects" / encode_path(f"{local}/{rel}") / name


def no(_msg):
    return False


def count_remaps(monkeypatch):
    calls = []
    real = remap.remap_file

    def spy(src, out, mapper):
        calls.append(src.name)
        real(src, out, mapper)

    monkeypatch.setattr(remap, "remap_file", spy)
    return calls


def record_rsync(monkeypatch):
    """Every rsync a pull runs: (src, dst, kwargs, inodes of the descriptors
    it inherits, itemized lines)."""
    calls = []
    real = Transport.rsync

    def spy(self, src, dst, **kw):
        inherited = {os.fstat(fd).st_ino for fd in self.pass_fds}
        lines = real(self, src, dst, **kw)
        calls.append((src, dst, kw, inherited, lines))
        return lines

    monkeypatch.setattr(Transport, "rsync", spy)
    return calls


def remap_dir(raw, dest, mapper, **kw):
    """sync_remapped_tree over every project dir in ``raw``."""
    scratch = dest.parent / "scratch"
    scratch.mkdir(exist_ok=True)
    sources = {p.name: p for p in raw.iterdir() if p.is_dir()}
    return sync_remapped_tree(sources, dest, mapper, scratch=scratch, **kw)


def cache_of(remote, local):
    return sync.pull_cache_dir(local_cfg(remote).remotes["default"], local)


CASE_INSENSITIVE_TMP = remap.case_insensitive(Path(tempfile.gettempdir()))


# --- where the cache lives ------------------------------------------------


def test_cache_lives_under_xdg_cache_home(tmp_path, monkeypatch):
    remote = Remote(name="mac", host="user@mac book", home="/Users/a")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    path = sync.pull_cache_dir(remote, tmp_path / "home")
    assert path.parent == tmp_path / "xdg" / "claude-hop" / "pull"
    assert path.name.startswith("user_mac_book-")


def test_relative_xdg_cache_home_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    root = sync.pull_cache_root(tmp_path)
    assert root == tmp_path / ".cache" / "claude-hop" / "pull"


def test_cache_key_is_host_and_home_not_name(tmp_path):
    a = sync.pull_cache_dir(Remote(name="r", host="h1", home="/home/a"), tmp_path)
    renamed = sync.pull_cache_dir(Remote(name="other", host="h1", home="/home/a"), tmp_path)
    b = sync.pull_cache_dir(Remote(name="r", host="h2", home="/home/a"), tmp_path)
    c = sync.pull_cache_dir(Remote(name="r", host="h1", home="/home/b"), tmp_path)
    assert a == renamed
    assert len({a, b, c}) == 3


def test_cache_is_private_and_tagged(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    top = local / ".cache" / "claude-hop"
    assert stat.S_IMODE(top.stat().st_mode) == 0o700
    assert (top / "CACHEDIR.TAG").read_text().startswith(
        "Signature: 8a477f597d28d172789f06886806bc55"
    )


def test_failed_time_machine_exclusion_is_reported(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a")
    monkeypatch.setattr(sync.sys, "platform", "darwin")
    real_run = sync.subprocess.run

    def run(cmd, *a, **kw):
        if cmd[0] == "xattr":
            return sync.subprocess.CompletedProcess(cmd, 1, "", "Operation not permitted")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(sync.subprocess, "run", run)
    logged = []
    sync.pull(local_cfg(remote), local_home=local, confirm=no, log=logged.append)
    assert any("Time Machine" in m and "Operation not permitted" in m for m in logged)


# --- incremental transfer and remap ------------------------------------------


def test_second_pull_transfers_and_remaps_only_changed_files(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a", "one.jsonl")
    make_session(remote, "work/a", "two.jsonl")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)

    calls = count_remaps(monkeypatch)
    rsyncs = record_rsync(monkeypatch)
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    assert calls == []
    fetched = [line for _s, _d, kw, _f, lines in rsyncs if kw.get("mirror") for line in lines]
    assert not [line for line in fetched if line[1] == "f"]  # no file crossed the wire

    changed = make_session(remote, "work/a", "two.jsonl", extra="more\n")
    os.utime(changed, (changed.stat().st_atime + 10, changed.stat().st_mtime + 10))
    rsyncs.clear()
    report = sync.pull(local_cfg(remote), local_home=local, confirm=no)
    assert calls == ["two.jsonl"]
    fetched = [line for _s, _d, kw, _f, lines in rsyncs if kw.get("mirror") for line in lines]
    assert [line.split()[1] for line in fetched if line[1] == "f"] == [
        f"{encode_path(f'{remote}/work/a')}/two.jsonl"
    ]
    assert report.total_files == 1
    assert local_out(local, "work/a", "two.jsonl").read_text().endswith("more\n")


def test_rewrite_keeping_mtime_is_still_remapped(tmp_path):
    """rsync can replace a file and keep its mtime; the new inode and ctime
    catch it."""
    src = tmp_path / "raw" / "-r-work"
    src.mkdir(parents=True)
    f = src / "s.jsonl"
    f.write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l")])
    remap_dir(tmp_path / "raw", dest, mapper)
    mtime = f.stat().st_mtime_ns
    time.sleep(0.05)  # older kernels keep ctime at coarse (jiffy) granularity
    f.write_text('{"cwd":"/r/work","v":2}\n')
    os.utime(f, ns=(mtime, mtime))
    remap_dir(tmp_path / "raw", dest, mapper)
    assert (dest / "-l-work" / "s.jsonl").read_text() == '{"cwd":"/l/work","v":2}\n'


def test_touched_output_is_redone(tmp_path):
    src = tmp_path / "raw" / "-r-work"
    src.mkdir(parents=True)
    (src / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l")])
    remap_dir(tmp_path / "raw", dest, mapper)
    (dest / "-l-work" / "s.jsonl").write_text("tampered\n")
    remap_dir(tmp_path / "raw", dest, mapper)
    assert (dest / "-l-work" / "s.jsonl").read_text() == '{"cwd":"/l/work"}\n'


def test_mapping_change_rebuilds_staging(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    assert remap_dir(tmp_path / "raw", dest, PathMapper([("/r", "/l")])) is False
    assert remap_dir(tmp_path / "raw", dest, PathMapper([("/r", "/m")])) is True
    assert sorted(p.name for p in dest.iterdir()) == ["-m-work"]
    assert (dest / "-m-work" / "s.jsonl").read_text() == '{"cwd":"/m/work"}\n'
    assert not list(dest.glob(".*"))  # the manifest is never merged


def test_remap_format_change_redoes_cached_copies(tmp_path, monkeypatch):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    remap_dir(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    calls = count_remaps(monkeypatch)
    monkeypatch.setattr(remap, "REMAP_FORMAT", remap.REMAP_FORMAT + 1)
    remap_dir(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    assert calls == ["s.jsonl"]


def test_old_cache_stamp_is_upgraded_without_a_rebuild_flag(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    (dest / "-l-work").mkdir(parents=True)
    mapper = PathMapper([("/r", "/l")])
    (tmp_path / "staging.mapper").write_text(
        json.dumps({"format": remap.REMAP_FORMAT, "pairs": mapper.pairs})
    )
    assert remap_dir(tmp_path / "raw", dest, mapper) is False  # same mappings
    assert not (tmp_path / "staging.mapper").exists()
    assert (dest / "-l-work" / "s.jsonl").read_text() == '{"cwd":"/l/work"}\n'


def test_remote_deletion_leaves_cache_but_never_local(homes, not_running):
    local, remote = homes
    gone = make_session(remote, "work/a", "gone.jsonl")
    make_session(remote, "work/a", "kept.jsonl")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    gone.unlink()
    sync.pull(local_cfg(remote), local_home=local, confirm=no)

    staged = cache_of(remote, local) / "projects" / encode_path(f"{local}/work/a")
    assert sorted(p.name for p in staged.iterdir()) == ["kept.jsonl"]
    # merge still never deletes: the copy pulled earlier stays
    assert local_out(local, "work/a", "gone.jsonl").exists()


def test_stray_top_level_files_are_not_merged(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l")])
    remap_dir(tmp_path / "raw", dest, mapper)  # a valid, warm staging dir
    (dest / ".Case-Probe-left-behind").write_text("")
    remap_dir(tmp_path / "raw", dest, mapper)
    assert [p.name for p in dest.iterdir()] == ["-l-work"]


def test_entry_changing_type_is_handled(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    (raw / "thing").mkdir(parents=True)
    (raw / "thing" / "x.txt").write_text("x")
    (raw / "other.txt").write_text("file")
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l")])
    remap_dir(tmp_path / "raw", dest, mapper)
    (raw / "thing" / "x.txt").unlink()
    (raw / "thing").rmdir()
    (raw / "thing").write_text("now a file")
    (raw / "other.txt").unlink()
    (raw / "other.txt").mkdir()
    remap_dir(tmp_path / "raw", dest, mapper)
    assert (dest / "-l-work" / "thing").read_text() == "now a file"
    assert (dest / "-l-work" / "other.txt").is_dir()


def test_symlinks_are_not_staged(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    (raw / "link.txt").symlink_to("/r/elsewhere/file")
    (raw / "dangling.jsonl").symlink_to("/r/missing.jsonl")
    dest = tmp_path / "staging"
    remap_dir(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    assert [p.name for p in (dest / "-l-work").iterdir()] == ["s.jsonl"]


def test_temp_names_never_clash_with_session_files(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    (raw / ".s.jsonl.claude-hop-tmp").write_text("a real file\n")
    long_name = "x" * 245 + ".jsonl"  # 251 bytes: valid, but not with a suffix added
    (raw / long_name).write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    remap_dir(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    out = dest / "-l-work"
    assert (out / ".s.jsonl.claude-hop-tmp").read_text() == "a real file\n"
    assert (out / "s.jsonl").read_text() == '{"cwd":"/l/work"}\n'
    assert (out / long_name).read_text() == '{"cwd":"/l/work"}\n'
    assert not list((tmp_path / "scratch").iterdir())


# --- colliding projects ------------------------------------------------------


def collide(remote, local):
    """Two remote project dirs that remap to the same local one."""
    mapping = {f"{local}/proj": "/mnt/c/proj"}
    a = remote / ".claude" / "projects" / encode_path("/mnt/c/proj")
    a.mkdir(parents=True)
    (a / "a.jsonl").write_text('{"cwd":"/mnt/c/proj"}\n')
    make_session(remote, "proj", "b.jsonl")
    return local_cfg(remote, mapping)


def test_colliding_projects_keep_all_their_files(homes, not_running, monkeypatch):
    local, remote = homes
    cfg = collide(remote, local)
    sync.pull(cfg, local_home=local, confirm=no)
    for name in ("a.jsonl", "b.jsonl"):
        assert local_out(local, "proj", name).exists()
    calls = count_remaps(monkeypatch)
    sync.pull(cfg, local_home=local, confirm=no)
    assert calls == []  # nothing ping-pongs between the two sources


def test_selected_pull_of_colliding_projects(homes, not_running):
    local, remote = homes
    cfg = collide(remote, local)
    report = sync.pull(
        cfg,
        local_home=local,
        projects=[encode_path("/mnt/c/proj"), encode_path(f"{remote}/proj")],
    )
    assert report.total_files == 2
    for name in ("a.jsonl", "b.jsonl"):
        assert local_out(local, "proj", name).exists()


def test_colliding_file_follows_its_winner(tmp_path):
    """The same file in two colliding projects, same mtime: once the winner's
    copy is gone, the other project's copy replaces it."""
    raw = tmp_path / "raw"
    for proj, text in (("-r-a", "from r\n"), ("-s-a", "from s\n")):
        (raw / proj).mkdir(parents=True)
        f = raw / proj / "same.txt"
        f.write_text(text)
        os.utime(f, (1_600_000_000, 1_600_000_000))
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l"), ("/s", "/l")])
    remap_dir(raw, dest, mapper)
    assert (dest / "-l-a" / "same.txt").read_text() == "from s\n"  # last in sorted order
    (raw / "-s-a" / "same.txt").unlink()
    remap_dir(raw, dest, mapper)
    assert (dest / "-l-a" / "same.txt").read_text() == "from r\n"


def test_file_and_dir_at_one_path_in_colliding_projects(tmp_path):
    raw = tmp_path / "raw"
    (raw / "-r-a").mkdir(parents=True)
    (raw / "-r-a" / "thing").write_text("a file")
    (raw / "-s-a" / "thing").mkdir(parents=True)
    (raw / "-s-a" / "thing" / "x.txt").write_text("in a dir")
    dest = tmp_path / "staging"
    remap_dir(raw, dest, PathMapper([("/r", "/l"), ("/s", "/l")]))
    assert (dest / "-l-a" / "thing").read_text() == "a file"  # first project wins


# --- selected pulls, refusals, locks -----------------------------------------


def test_selected_pull_merges_only_selected_projects(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    make_session(remote, "work/b")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    for rel in ("work/a", "work/b"):
        local_out(local, rel).unlink()

    report = sync.pull(
        local_cfg(remote),
        local_home=local,
        projects=[encode_path(f"{local}/work/a")],
    )
    assert local_out(local, "work/a").exists()
    assert not local_out(local, "work/b").exists()  # cached, but not selected
    assert report.total_files == 1
    assert session_cwd(local_out(local, "work/a")) == f"{local}/work/a"


def test_selected_pull_of_outside_home_project_refuses(homes, not_running):
    local, remote = homes
    d = remote / ".claude" / "projects" / encode_path("/mnt/c/proj")
    d.mkdir(parents=True)
    (d / "s1.jsonl").write_text('{"cwd":"/mnt/c/proj"}\n')
    with pytest.raises(sync.SyncError, match="outside the home directory") as err:
        sync.pull(local_cfg(remote), local_home=local, projects=[encode_path("/mnt/c/proj")])
    # the suggested snippet names the remote, not the project dir
    assert "[remotes.default.mappings]" in str(err.value)


def test_concurrent_pull_with_one_cache_is_refused(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    cache = cache_of(remote, local)
    with sync._locked(sync._cache_lock(cache), "busy"), pytest.raises(
        sync.SyncError, match="another pull is using"
    ):
        sync.pull(local_cfg(remote), local_home=local, dry_run=True)


def test_pulls_from_two_remotes_into_one_store_are_serialized(homes, not_running, tmp_path):
    local, remote = homes
    make_session(remote, "work/a")
    lock = local / ".claude" / ".claude-hop.lock"
    with sync._locked(lock, "busy"), pytest.raises(
        sync.SyncError, match="another pull is writing to"
    ):
        sync.pull(local_cfg(remote, name="other"), local_home=local, confirm=no)


def test_rsync_holds_the_locks(homes, not_running, monkeypatch):
    """A killed pull's rsync keeps writing; it must keep the locks too."""
    local, remote = homes
    make_session(remote, "work/a")
    rsyncs = record_rsync(monkeypatch)
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    lock_inodes = {
        (local / ".claude" / ".claude-hop.lock").stat().st_ino,
        sync._cache_lock(cache_of(remote, local)).stat().st_ino,
    }
    assert rsyncs
    for _src, _dst, _kw, inherited, _lines in rsyncs:
        assert inherited == lock_inodes


def test_claude_starting_mid_pull_stops_it_before_writing(homes, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a")
    answers = iter([False, True])
    monkeypatch.setattr(sync, "claude_running", lambda: next(answers))
    with pytest.raises(sync.SyncError, match="running"):
        sync.pull(local_cfg(remote), local_home=local, confirm=no)
    assert not local_out(local, "work/a").exists()


def test_interrupted_fetch_recovers(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a", "one.jsonl")
    make_session(remote, "work/a", "two.jsonl")
    real = Transport.rsync

    def killed(self, src, dst, **kw):
        if kw.get("mirror"):  # copy part of it, then die
            real(self, src, dst, **{**kw, "excludes": [*kw.get("excludes", ()), "two.jsonl"]})
            raise KeyboardInterrupt
        return real(self, src, dst, **kw)

    monkeypatch.setattr(Transport, "rsync", killed)
    with pytest.raises(KeyboardInterrupt):
        sync.pull(local_cfg(remote), local_home=local, confirm=no)
    monkeypatch.setattr(Transport, "rsync", real)
    cache = cache_of(remote, local)
    (cache / "tmp-from-a-killed-run").mkdir()
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    for name in ("one.jsonl", "two.jsonl"):
        assert session_cwd(local_out(local, "work/a", name)) == f"{local}/work/a"
    assert not list(cache.glob("tmp-*"))


def test_backups_never_overwrite_each_other(tmp_path, monkeypatch):
    projects = tmp_path / ".claude" / "projects"
    projects.mkdir(parents=True)
    (projects / "f").write_text("first")
    first = sync._make_backup(projects, tmp_path)
    (projects / "f").write_text("second")
    second = sync._make_backup(projects, tmp_path)  # same second
    assert first != second
    with tarfile.open(first) as tar:
        assert tar.extractfile("projects/f").read() == b"first"


@pytest.mark.parametrize("selected", [False, True])
def test_verbose_pull_reports_skipped_newer(homes, not_running, selected):
    local, remote = homes
    for name in ("kept file.jsonl", "plain.jsonl"):
        f = make_session(remote, "work/a", name)
        os.utime(f, (1_600_000_000, 1_600_000_000))
        mine = make_session(local, "work/a", name, extra="local is newer\n")
        os.utime(mine, (1_700_000_000, 1_700_000_000))
    projects = [encode_path(f"{local}/work/a")] if selected else None
    report = sync.pull(
        local_cfg(remote), local_home=local, verbose=True, projects=projects, confirm=no
    )
    project = encode_path(f"{local}/work/a")
    assert sorted(report.skipped) == [f"{project}/kept file.jsonl", f"{project}/plain.jsonl"]


# --- what the cache can't see by size and mtime: --refresh -------------------


def test_same_size_same_mtime_rewrite_needs_refresh(homes, not_running):
    local, remote = homes
    f = make_session(remote, "work/a", extra="old\n")
    os.utime(f, (1_600_000_000, 1_600_000_000))
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    local_out(local, "work/a").unlink()
    f.write_text(f.read_text().replace("old", "new"))
    os.utime(f, (1_600_000_000, 1_600_000_000))

    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    assert local_out(local, "work/a").read_text().endswith("old\n")  # quick check misses it
    sync.pull(local_cfg(remote), local_home=local, confirm=no, refresh=True)
    assert local_out(local, "work/a").read_text().endswith("new\n")


def test_same_length_mapping_change_is_reported_then_repaired(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a", extra='{"file":"/srv/data/x"}\n')
    old = {f"{local}/oldxx": "/srv/data"}
    new = {f"{local}/newxx": "/srv/data"}
    sync.pull(local_cfg(remote, old), local_home=local, confirm=no)
    assert "oldxx" in local_out(local, "work/a").read_text()

    report = sync.pull(local_cfg(remote, new), local_home=local, confirm=no)
    project = encode_path(f"{local}/work/a")
    assert report.stale == [f"{project}/s1.jsonl"]
    assert "oldxx" in local_out(local, "work/a").read_text()  # never silently overwritten

    report = sync.pull(local_cfg(remote, new), local_home=local, confirm=no, refresh=True)
    assert "newxx" in local_out(local, "work/a").read_text()
    assert report.stale == []


# --- never write outside the cache, never lose a local file ------------------


def test_remote_symlinks_are_not_cached(homes, not_running):
    local, remote = homes
    f = make_session(remote, "work/a")
    (f.parent / "link.jsonl").symlink_to(f)
    projects = remote / ".claude" / "projects"
    (projects / encode_path(f"{remote}/work/linked")).symlink_to(f.parent)
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    raw = cache_of(remote, local) / "raw"
    assert not [p for p in raw.rglob("*") if p.is_symlink()]


def test_symlink_in_cache_is_never_followed(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    name = encode_path(f"{remote}/work/a")
    victim = local / "victim"
    victim.mkdir()
    (victim / "precious").write_text("keep me")
    raw = cache_of(remote, local) / "raw"
    raw.mkdir(parents=True)
    (raw / name).symlink_to(victim)  # left by an older version
    sync.pull(local_cfg(remote), local_home=local, projects=[name])
    assert (victim / "precious").read_text() == "keep me"
    assert not (raw / name).is_symlink()
    assert local_out(local, "work/a").exists()


@pytest.mark.parametrize("selected", [False, True])
def test_local_file_where_remote_has_dir_is_kept(homes, not_running, selected):
    local, remote = homes
    f = make_session(remote, "work/a")
    (f.parent / "node").mkdir()
    (f.parent / "node" / "inner.txt").write_text("remote")
    mine = make_session(local, "work/a", "node", extra="local, newer\n")
    report = sync.pull(
        local_cfg(remote),
        local_home=local,
        confirm=no,
        projects=[encode_path(f"{local}/work/a")] if selected else None,
    )
    assert mine.read_text().endswith("local, newer\n")
    assert report.conflicts == [f"{encode_path(f'{local}/work/a')}/node"]
    assert local_out(local, "work/a").exists()  # the rest still merged


def test_local_dir_where_remote_has_file_is_kept(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a", "node")
    mine = local_out(local, "work/a", "node")
    mine.mkdir(parents=True)
    (mine / "inner.txt").write_text("local")
    report = sync.pull(local_cfg(remote), local_home=local, confirm=no)
    assert (mine / "inner.txt").read_text() == "local"
    assert report.conflicts == [f"{encode_path(f'{local}/work/a')}/node"]


def test_symlinked_local_project_is_not_written_through(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    elsewhere = local / "elsewhere"
    elsewhere.mkdir()
    project = local / ".claude" / "projects" / encode_path(f"{local}/work/a")
    project.symlink_to(elsewhere)
    name = encode_path(f"{local}/work/a")
    for projects in (None, [name]):
        report = sync.pull(local_cfg(remote), local_home=local, confirm=no, projects=projects)
        assert report.conflicts == [name]
        assert not list(elsewhere.iterdir())


def test_read_only_remote_tree_and_type_change_at_top(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    projects = remote / ".claude" / "projects"
    stray = projects / encode_path(f"{remote}/work/b")
    stray.write_text("a file where a project will be")
    os.chmod(projects, 0o555)
    try:
        sync.pull(local_cfg(remote), local_home=local, confirm=no)
        sync.pull(local_cfg(remote), local_home=local, confirm=no)  # cache root was 0555
        os.chmod(projects, 0o755)
        stray.unlink()
        make_session(remote, "work/b")
        sync.pull(local_cfg(remote), local_home=local, projects=[encode_path(f"{local}/work/b")])
    finally:
        os.chmod(projects, 0o755)
    assert local_out(local, "work/b").exists()


# --- dry runs ----------------------------------------------------------------


def test_dry_run_creates_no_cache(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    report = sync.pull(local_cfg(remote), local_home=local, dry_run=True)
    assert report.total_files == 1
    assert report.cache is None
    assert not cache_of(remote, local).exists()


def test_dry_run_updates_an_existing_cache_and_says_so(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    make_session(remote, "work/b")
    report = sync.pull(local_cfg(remote), local_home=local, dry_run=True)
    cache = cache_of(remote, local)
    assert report.cache == cache
    assert (cache / "raw" / encode_path(f"{remote}/work/b")).is_dir()
    assert not local_out(local, "work/b").exists()


# --- case-insensitive caches -------------------------------------------------


class FakeTransport:
    remote_projects = "/remote/.claude/projects"
    remote_projects_arg = "host:/remote/.claude/projects"

    def __init__(self, listing):
        self.listing = listing
        self.calls = []

    def list_remote_dir(self, path):
        return self.listing

    def remote_arg(self, path):
        return f"host:{path}"

    def rsync(self, src, dst, **kw):
        self.calls.append((src, dst, kw))
        return []


def test_fetch_keeps_case_clashing_dirs_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "case_insensitive", lambda d: True)
    t = FakeTransport(["-h-Proj", "-h-proj", "-h-other"])
    sources = sync._fetch(t, tmp_path, None)
    (src, dst, kw), *rest = t.calls
    assert (src, dst) == ("host:/remote/.claude/projects/", f"{tmp_path / 'raw'}/")
    assert kw["mirror"] is True
    assert kw["excludes"] == ["/-h-Proj", "/-h-proj"]
    cased = tmp_path / "raw-cased"
    assert [(s, d, k["mirror"]) for s, d, k in rest] == [
        (f"host:/remote/.claude/projects/{n}/", f"{sync._cased_slot(cased, n)}/", True)
        for n in ("-h-Proj", "-h-proj")
    ]
    assert set(sources) == {"-h-Proj", "-h-proj"}  # -h-other: the fake copied nothing


def test_fetch_mirrors_everything_on_case_sensitive_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "case_insensitive", lambda d: False)
    t = FakeTransport(["-h-Proj", "-h-proj"])
    sync._fetch(t, tmp_path, ["-h-Proj", "-h-proj"])
    raw = tmp_path / "raw"
    assert [d for _, d, _ in t.calls] == [f"{raw / n}/" for n in ("-h-Proj", "-h-proj")]


def test_fetch_follows_a_case_only_rename(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "case_insensitive", lambda d: True)
    (tmp_path / "raw" / "-h-proj").mkdir(parents=True)
    sync._fetch(FakeTransport(["-h-Proj"]), tmp_path, None)
    assert os.listdir(tmp_path / "raw") == ["-h-Proj"]


@pytest.mark.skipif(not CASE_INSENSITIVE_TMP, reason="needs a case-insensitive filesystem")
def test_case_clashing_projects_stay_exact_mirrors(homes, not_running, monkeypatch, tmp_path):
    """Real rsync on a case-insensitive cache, with the two remote dirs kept
    in separate places (they can't share one dir on this filesystem)."""
    local, remote = homes
    upper = encode_path(f"{remote}/work/Proj")
    lower = encode_path(f"{remote}/work/proj")
    homes_of = {upper: tmp_path / "srcU" / upper, lower: tmp_path / "srcL" / lower}
    for name, d in homes_of.items():
        d.mkdir(parents=True)
        (d / f"{'U' if name == upper else 'L'}.jsonl").write_text(json.dumps({"cwd": "x"}) + "\n")
    make_session(remote, "work/other")

    class Split(Transport):
        def list_remote_dir(self, path):
            return sorted([upper, lower, *os.listdir(path)])

        def remote_arg(self, path):
            name = path.rsplit("/", 1)[-1]
            return str(homes_of[name]) if name in homes_of else super().remote_arg(path)

    monkeypatch.setattr(sync, "Transport", Split)
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    staged = cache_of(remote, local) / "projects" / encode_path(f"{local}/work/proj")
    assert sorted(p.name for p in staged.iterdir()) == ["L.jsonl", "U.jsonl"]

    (homes_of[lower] / "L.jsonl").unlink()
    sync.pull(cfg, local_home=local, confirm=no)
    assert sorted(p.name for p in staged.iterdir()) == ["U.jsonl"]
