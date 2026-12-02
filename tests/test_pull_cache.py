"""The pull cache: remote sessions and their remapped copies persist between
pulls, so a pull transfers and rewrites only what changed."""

import os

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
    remote = Remote(name="mac book", host="mac", home="/Users/a")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    path = sync.pull_cache_dir(remote, tmp_path / "home")
    assert path.parent == tmp_path / "xdg" / "claude-hop" / "pull"
    assert path.name.startswith("mac_book-")


def test_cache_key_changes_with_host_and_home(tmp_path):
    a = sync.pull_cache_dir(Remote(name="r", host="h1", home="/home/a"), tmp_path)
    b = sync.pull_cache_dir(Remote(name="r", host="h2", home="/home/a"), tmp_path)
    c = sync.pull_cache_dir(Remote(name="r", host="h1", home="/home/b"), tmp_path)
    assert len({a, b, c}) == 3
    assert a.parent == tmp_path / ".cache" / "claude-hop" / "pull"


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
