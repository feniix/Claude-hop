"""Merge safety on pull: what the newer-wins merge must never do to local
sessions (local-path remote, real rsync)."""

import os
import stat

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
