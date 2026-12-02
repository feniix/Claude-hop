"""Merge safety on pull: what the newer-wins merge must never do to local
sessions (local-path remote, real rsync)."""

import datetime
import os
import stat
import tarfile

import pytest

from claude_hop import sync
from claude_hop.remap import encode_path
from conftest import local_cfg, make_session, requires_rsync

pytestmark = requires_rsync


def local_project(local, rel):
    return local / ".claude" / "projects" / encode_path(f"{local}/{rel}")


def test_remote_fifo_is_skipped_not_hung_on(homes, not_running):
    local, remote = homes
    f = make_session(remote, "work/webshop")
    os.mkfifo(f.parent / "pipe.jsonl")
    report = sync.pull(local_cfg(remote), local_home=local)
    assert report.total_files == 1
    assert not os.path.lexists(local_project(local, "work/webshop") / "pipe.jsonl")


def test_merge_keeps_local_directory_modes(homes, not_running):
    local, remote = homes
    make_session(remote, "work/webshop")
    (remote / ".claude" / "projects" / encode_path(f"{remote}/work/webshop")).chmod(0o755)
    mine = local_project(local, "work/webshop")
    mine.mkdir(parents=True)
    mine.chmod(0o700)
    sync.pull(local_cfg(remote), local_home=local)
    assert stat.S_IMODE(mine.stat().st_mode) == 0o700
    assert (mine / "s1.jsonl").is_file()


def test_claude_started_during_pull_stops_the_merge(homes, monkeypatch):
    local, remote = homes
    make_session(local, "work/mine")
    make_session(remote, "work/webshop")
    running = [False]
    monkeypatch.setattr(sync, "claude_running", lambda: running[0])

    def confirm(_msg):
        running[0] = True  # Claude Code started while the prompt was open
        return False

    with pytest.raises(sync.SyncError, match="appears to be running"):
        sync.pull(local_cfg(remote), local_home=local, confirm=confirm)
    assert not local_project(local, "work/webshop").exists()


def test_one_pull_at_a_time(homes, not_running):
    local, remote = homes
    make_session(remote, "work/webshop")
    with sync._store_lock(local):
        with pytest.raises(sync.SyncError, match="another claude-hop pull"):
            sync.pull(local_cfg(remote), local_home=local)
        sync.pull(local_cfg(remote), local_home=local, dry_run=True)  # reads only
    sync.pull(local_cfg(remote), local_home=local)
    assert (local_project(local, "work/webshop") / "s1.jsonl").is_file()


def test_backups_in_the_same_second_do_not_overwrite(homes, monkeypatch):
    local, _ = homes
    make_session(local, "work/mine")

    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(sync, "datetime", Frozen)
    projects = local / ".claude" / "projects"
    first = sync._make_backup(projects, local)
    second = sync._make_backup(projects, local)
    assert first != second
    assert first.name == "claude-hop-projects-20260102-030405.tar.gz"
    assert second.name == "claude-hop-projects-20260102-030405-2.tar.gz"
    for path in (first, second):
        with tarfile.open(path) as tar:
            assert any(n.endswith("s1.jsonl") for n in tar.getnames())


def test_type_conflicts_are_left_alone_and_reported(homes, not_running, tmp_path):
    local, remote = homes
    theirs = make_session(remote, "work/webshop").parent
    (theirs / "node").mkdir()
    (theirs / "node" / "inner.txt").write_text("remote dir\n", encoding="utf-8")
    (theirs / "a[1]*").write_text("remote file\n", encoding="utf-8")
    (theirs / "plain.txt").write_text("remote\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    make_session(remote, "work/linked")

    mine = local_project(local, "work/webshop")
    mine.mkdir(parents=True)
    (mine / "node").write_text("local file, newer\n", encoding="utf-8")
    (mine / "a[1]*").mkdir()
    local_project(local, "work/linked").symlink_to(elsewhere)

    report = sync.pull(local_cfg(remote), local_home=local)

    webshop = mine.name
    assert sorted(report.conflicts) == sorted(
        [f"{webshop}/node", f"{webshop}/a[1]*", local_project(local, "work/linked").name]
    )
    assert (mine / "node").read_text(encoding="utf-8") == "local file, newer\n"
    assert (mine / "a[1]*").is_dir()
    assert list(elsewhere.iterdir()) == []  # nothing written through the link
    assert (mine / "s1.jsonl").is_file() and (mine / "plain.txt").is_file()


def test_type_conflicts_hidden_from_verbose_skipped(homes, not_running):
    local, remote = homes
    theirs = make_session(remote, "work/webshop").parent
    (theirs / "node").mkdir()
    (theirs / "node" / "inner.txt").write_text("x\n", encoding="utf-8")
    mine = local_project(local, "work/webshop")
    mine.mkdir(parents=True)
    (mine / "node").write_text("local\n", encoding="utf-8")
    report = sync.pull(local_cfg(remote), local_home=local, verbose=True)
    assert report.conflicts == [f"{mine.name}/node"]
    assert report.skipped == []


def test_same_length_mapping_change_rewrites_old_paths(homes, not_running):
    local, remote = homes
    remote_proj = f"{remote}/src/app"
    f = make_session(remote, "src/app")
    cfg_a = local_cfg(remote, {f"{local}/oldxx": remote_proj})
    cfg_b = local_cfg(remote, {f"{local}/newxx": remote_proj})  # same length

    sync.pull(cfg_a, local_home=local)
    old_file = local / ".claude" / "projects" / encode_path(f"{local}/oldxx") / "s1.jsonl"
    new_file = local / ".claude" / "projects" / encode_path(f"{local}/newxx") / "s1.jsonl"
    assert f'"{local}/oldxx"' in old_file.read_text(encoding="utf-8")

    # the project dir is renamed too, so plant the old content where it now lands
    new_file.parent.mkdir(parents=True)
    new_file.write_bytes(old_file.read_bytes())
    st = f.stat()
    os.utime(new_file, ns=(st.st_atime_ns, st.st_mtime_ns))

    report = sync.pull(cfg_b, local_home=local)
    assert f'"{local}/newxx"' in new_file.read_text(encoding="utf-8")
    assert report.total_files == 1

    # settled: the next pull compares by size and mtime again
    assert sync.pull(cfg_b, local_home=local).total_files == 0


def test_selected_pull_does_not_settle_a_mapping_change(homes, not_running):
    local, remote = homes
    make_session(remote, "work/webshop")
    sync.pull(local_cfg(remote), local_home=local)
    key = f":{remote}"
    record = local / ".claude" / ".claude-hop-mappings.json"
    before = record.read_text(encoding="utf-8")
    cfg_b = local_cfg(remote, {f"{local}/elsewhere": f"{remote}/nowhere"})
    sync.pull(cfg_b, local_home=local, projects=[f"{local}/work/webshop"])
    assert record.read_text(encoding="utf-8") == before
    assert key in before
