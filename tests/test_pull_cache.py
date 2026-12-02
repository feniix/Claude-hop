"""The pull cache: remote sessions and their remapped copies persist between
pulls, so a pull transfers and rewrites only what changed."""

import os
import stat
import time

import pytest

from claude_hop import remap, sync
from claude_hop.config import Remote
from claude_hop.remap import PathMapper, encode_path, sync_remapped_tree
from conftest import local_cfg, make_session, requires_rsync, session_cwd

pytestmark = requires_rsync


def local_out(local, rel, name="s1.jsonl"):
    return local / ".claude" / "projects" / encode_path(f"{local}/{rel}") / name


def count_remaps(monkeypatch):
    calls = []
    real = remap.remap_file

    def spy(src, out, mapper):
        calls.append(src.name)
        real(src, out, mapper)

    monkeypatch.setattr(remap, "remap_file", spy)
    return calls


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
    sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)
    top = local / ".cache" / "claude-hop"
    assert stat.S_IMODE(top.stat().st_mode) == 0o700
    assert (top / "CACHEDIR.TAG").read_text().startswith(
        "Signature: 8a477f597d28d172789f06886806bc55"
    )


def test_second_pull_remaps_only_changed_files(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a", "one.jsonl")
    make_session(remote, "work/a", "two.jsonl")
    sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)

    calls = count_remaps(monkeypatch)
    sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)
    assert calls == []

    changed = make_session(remote, "work/a", "two.jsonl", extra="more\n")
    os.utime(changed, (changed.stat().st_atime + 10, changed.stat().st_mtime + 10))
    report = sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)
    assert calls == ["two.jsonl"]
    assert report.total_files == 1
    assert local_out(local, "work/a", "two.jsonl").read_text().endswith("more\n")


def test_rewrite_keeping_mtime_is_still_remapped(tmp_path):
    """rsync can replace a file and keep its mtime; the new ctime catches it."""
    src = tmp_path / "raw" / "-r-work"
    src.mkdir(parents=True)
    f = src / "s.jsonl"
    f.write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l")])
    sync_remapped_tree(tmp_path / "raw", dest, mapper)
    mtime = f.stat().st_mtime_ns
    time.sleep(0.05)  # older kernels keep ctime at coarse (jiffy) granularity
    f.write_text('{"cwd":"/r/work","v":2}\n')
    os.utime(f, ns=(mtime, mtime))
    sync_remapped_tree(tmp_path / "raw", dest, mapper)
    assert (dest / "-l-work" / "s.jsonl").read_text() == '{"cwd":"/l/work","v":2}\n'


def test_mapping_change_rebuilds_staging(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    sync_remapped_tree(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    sync_remapped_tree(tmp_path / "raw", dest, PathMapper([("/r", "/m")]))
    assert sorted(p.name for p in dest.iterdir()) == ["-m-work"]
    assert (dest / "-m-work" / "s.jsonl").read_text() == '{"cwd":"/m/work"}\n'
    assert not (dest / ".mapper").exists()  # the stamp is never merged


def test_remote_deletion_leaves_cache_but_never_local(homes, not_running):
    local, remote = homes
    gone = make_session(remote, "work/a", "gone.jsonl")
    make_session(remote, "work/a", "kept.jsonl")
    sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)
    gone.unlink()
    sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)

    cache = sync.pull_cache_dir(local_cfg(remote).remotes["default"], local)
    staged = cache / "projects" / encode_path(f"{local}/work/a")
    assert sorted(p.name for p in staged.iterdir()) == ["kept.jsonl"]
    # merge still never deletes: the copy pulled earlier stays
    assert local_out(local, "work/a", "gone.jsonl").exists()


def test_selected_pull_merges_only_selected_projects(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    make_session(remote, "work/b")
    sync.pull(local_cfg(remote), local_home=local, confirm=lambda m: False)
    for rel in ("work/a", "work/b"):
        f = local_out(local, rel)
        f.unlink()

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


def test_concurrent_pull_is_refused(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    cfg = local_cfg(remote)
    cache = sync.pull_cache_dir(cfg.remotes["default"], local)
    cache.mkdir(parents=True)
    with sync._locked(cache / ".lock"), pytest.raises(sync.SyncError, match="another pull"):
        sync.pull(cfg, local_home=local)


def test_interrupted_run_leftovers_are_cleared(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    cfg = local_cfg(remote)
    cache = sync.pull_cache_dir(cfg.remotes["default"], local)
    (cache / "tmp-old" / "projects").mkdir(parents=True)
    sync.pull(cfg, local_home=local, confirm=lambda m: False)
    assert not (cache / "tmp-old").exists()


def test_remap_format_change_redoes_cached_copies(tmp_path, monkeypatch):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    dest = tmp_path / "staging"
    sync_remapped_tree(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    calls = count_remaps(monkeypatch)
    monkeypatch.setattr(remap, "REMAP_FORMAT", remap.REMAP_FORMAT + 1)
    sync_remapped_tree(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    assert calls == ["s.jsonl"]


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
    sync.pull(cfg, local_home=local, confirm=lambda m: False)
    for name in ("a.jsonl", "b.jsonl"):
        assert local_out(local, "proj", name).exists()
    calls = count_remaps(monkeypatch)
    sync.pull(cfg, local_home=local, confirm=lambda m: False)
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


def test_entry_changing_type_is_handled(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    (raw / "thing").mkdir(parents=True)
    (raw / "thing" / "x.txt").write_text("x")
    (raw / "other.txt").write_text("file")
    dest = tmp_path / "staging"
    mapper = PathMapper([("/r", "/l")])
    sync_remapped_tree(tmp_path / "raw", dest, mapper)
    (raw / "thing" / "x.txt").unlink()
    (raw / "thing").rmdir()
    (raw / "thing").write_text("now a file")
    (raw / "other.txt").unlink()
    (raw / "other.txt").mkdir()
    sync_remapped_tree(tmp_path / "raw", dest, mapper)
    assert (dest / "-l-work" / "thing").read_text() == "now a file"
    assert (dest / "-l-work" / "other.txt").is_dir()


def test_stray_top_level_files_are_not_merged(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    dest = tmp_path / "staging"
    dest.mkdir()
    (dest / ".Case-Probe-left-behind").write_text("")
    sync_remapped_tree(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    assert [p.name for p in dest.iterdir()] == ["-l-work"]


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
        self.calls.append((src, kw))
        return []


def test_fetch_merges_case_clashing_dirs_instead_of_mirroring(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "case_insensitive", lambda d: True)
    t = FakeTransport(["-h-Proj", "-h-proj", "-h-other"])
    sync._fetch(t, tmp_path, None)
    (src, kw), *rest = t.calls
    assert src == "host:/remote/.claude/projects/"
    assert kw == {"mirror": True, "excludes": ["/-h-Proj/", "/-h-proj/"]}
    assert [(s, k["mirror"]) for s, k in rest] == [
        ("host:/remote/.claude/projects/-h-Proj/", False),
        ("host:/remote/.claude/projects/-h-proj/", False),
    ]


def test_fetch_mirrors_everything_on_case_sensitive_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "case_insensitive", lambda d: False)
    t = FakeTransport(["-h-Proj", "-h-proj"])
    sync._fetch(t, tmp_path, ["-h-Proj", "-h-proj"])
    assert [k["mirror"] for _, k in t.calls] == [True, True]


def test_unused_caches_are_found_and_removed(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=lambda m: False)
    cache = sync.pull_cache_dir(cfg.remotes["default"], local)
    assert sync.unused_pull_caches(cfg, local) == []
    cfg.remotes.clear()
    assert sync.remove_unused_pull_caches(cfg, local) == [cache]
    assert not cache.exists()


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
        local_cfg(remote), local_home=local, verbose=True, projects=projects,
        confirm=lambda m: False,
    )
    project = encode_path(f"{local}/work/a")
    assert sorted(report.skipped) == [f"{project}/kept file.jsonl", f"{project}/plain.jsonl"]


def test_selected_fetch_merges_a_case_clash_with_an_unselected_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "case_insensitive", lambda d: True)
    t = FakeTransport(["-h-Proj", "-h-proj", "-h-other"])
    (tmp_path / "-h-Proj").mkdir()  # the shared dir, as an earlier pull left it
    only = sync._fetch(t, tmp_path, ["-h-proj"])
    assert [(s, k["mirror"]) for s, k in t.calls] == [
        ("host:/remote/.claude/projects/-h-Proj/", False),
        ("host:/remote/.claude/projects/-h-proj/", False),
    ]
    # the names as they are on disk, so the remap and merge find the dir
    assert {n.lower() for n in only} == {"-h-proj"}
    assert all((tmp_path / n).is_dir() for n in only)


def test_file_and_dir_at_one_path_in_colliding_projects(tmp_path):
    raw = tmp_path / "raw"
    (raw / "-r-a").mkdir(parents=True)
    (raw / "-r-a" / "thing").write_text("a file")
    (raw / "-s-a" / "thing").mkdir(parents=True)
    (raw / "-s-a" / "thing" / "x.txt").write_text("in a dir")
    dest = tmp_path / "staging"
    sync_remapped_tree(raw, dest, PathMapper([("/r", "/l"), ("/s", "/l")]))
    assert (dest / "-l-a" / "thing").read_text() == "a file"  # first project wins


def test_symlinks_are_not_staged(tmp_path):
    raw = tmp_path / "raw" / "-r-work"
    raw.mkdir(parents=True)
    (raw / "s.jsonl").write_text('{"cwd":"/r/work"}\n')
    (raw / "link.txt").symlink_to("/r/elsewhere/file")
    (raw / "dangling.jsonl").symlink_to("/r/missing.jsonl")
    dest = tmp_path / "staging"
    sync_remapped_tree(tmp_path / "raw", dest, PathMapper([("/r", "/l")]))
    assert [p.name for p in (dest / "-l-work").iterdir()] == ["s.jsonl"]


def test_unused_cache_in_use_by_a_pull_is_left_alone(tmp_path):
    cache = sync.pull_cache_root(tmp_path) / "gone-123456789abc"
    cache.mkdir(parents=True)
    cfg = local_cfg(tmp_path / "remote")
    cfg.remotes.clear()
    with sync._locked(cache / ".lock"):
        assert sync.remove_unused_pull_caches(cfg, tmp_path) == []
    assert cache.exists()
    assert sync.remove_unused_pull_caches(cfg, tmp_path) == [cache]
