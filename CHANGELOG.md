# Changelog

All notable changes to claude-hop are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Faster pulls

- `pull` keeps the remote's sessions, and their remapped copies, in a cache
  (`$XDG_CACHE_HOME/claude-hop/pull/<host>-<hash>/`, default `~/.cache/...`)
  instead of a fresh temp dir. Each pull now transfers and rewrites only what
  changed on the remote since the last one; before, every pull (including
  `--dry-run`) copied and rewrote the remote's whole session store. The merge
  into `~/.claude/projects` is unchanged: newer wins, nothing is deleted.
- The cache mirrors the remote. Links are kept as inert links and never
  followed; FIFOs and devices are left out; only regular files are read.
  It is keyed by host and home, so renaming a remote keeps it. A manifest
  records which remote file produced each remapped copy (size, mtime,
  inode), so a copy is redone when its source, the mappings, or
  claude-hop's remap format change.
- Change detection is rsync's size-and-time check, to the nanosecond with
  GNU rsync 3.1.3+ locally and 3.1.0+ remotely, to the second with macOS's
  openrsync. `pull --refresh` compares contents instead and redoes every
  remapped copy: use it if a file can be rewritten at the same size and
  time, or a host alias now names another machine. After a mapping change,
  files whose new remap rsync would skip are listed on each pull until
  `--refresh` rewrites them; a dry run doesn't clear that.
- `--dry-run` and `diff` update an existing cache and say so; they never
  create one.
- It takes about twice the remote's session store on disk (the copy as
  fetched, which rsync diffs against, and the remapped copy). It is private
  (`0700`), tagged with `CACHEDIR.TAG`, and excluded from Time Machine (a
  pull warns if that fails). Its dirs must be real dirs outside the session
  store. `remotes remove` deletes the removed remote's cache unless another
  remote uses it, and `doctor` reports the caches' size and any no remote in
  the config uses.
- A pull that finds another pull using the same cache, or writing to the
  same `~/.claude/projects`, stops with an error instead of racing it.
  rsync inherits the locks, so one left running by a killed pull still
  holds them.
- On a case-insensitive cache or session store (macOS by default), remote
  project dirs whose names differ only in case are each kept as an exact
  mirror under their own name; paths inside a project that differ from a
  sibling only in case are skipped and listed. A case-only rename on the
  remote is followed in the cache.
- A pull of named projects merges only what those projects provide, even
  where they share a local dir with projects it didn't fetch. When two
  remote projects that map to one local dir hold different copies of a
  file, the pull lists it.
- Pulling a named project that is a symlink on the remote is refused.
- `pull --all` shows each remote's warnings, as a single pull does.

### Fixed

- `pull <project>` of a project outside the remote's home suggested a
  `[remotes.<project-dir>.mappings]` snippet instead of naming the remote.
- A pull could replace a newer local file with a remote directory of the same
  name, or write through a symlinked local project dir. Such paths are now
  left alone and listed.
- A local file newer than the remote's by less than a second could be
  overwritten (rsync compares whole seconds). The pull now compares
  nanoseconds and keeps it.
- Two pulls from different remotes into the same `~/.claude/projects` could
  both make a "first pull" backup in the same second, the second overwriting
  the first. Pulls into one session store now take a lock, and a backup never
  overwrites an earlier one.
- A pull rechecks that Claude Code isn't running just before it merges
  (after the backup prompt), not only at the start.
- After a mapping change that kept a path's length, a pull silently left the
  old paths in local sessions (same size and time, so rsync skipped them).
  It now lists them; `pull --refresh` rewrites them.

## [0.4.0] - 2026-07-07

The "field feedback" release: every friction point reported from real
multi-remote, WSL, and first-round-trip setups.

### Merge integrity

- Verified end to end that rewritten session files always carry the
  original mtime (nanosecond-exact through the remap step; second-round-
  trip covered in e2e) — newer-wins merging depends on it.
- `doctor` checks clock skew against each SSH remote and warns above 30s
  that newer-wins merging may skip updates.
- `push`/`pull --verbose` lists files a merge skipped because the
  destination copy was newer, so silent skips are visible.

### Truthful SSH probes

- All probes (init wizard, doctor, `remotes list --check`) run with
  BatchMode and a connect timeout — they can never hang on an invisible
  password prompt.
- Outcomes are classified: auth failure reports "host reachable, but
  key-based auth isn't set up — run: ssh-copy-id <host>" instead of a
  bogus timeout; timeout, DNS failure, and refused/no-route are each
  reported as what they are. `remotes list --check` distinguishes
  ✓ reachable / ✗ no auth / ✗ unreachable / local.

### Projects outside the home directory (WSL)

- `status` flags projects the home remap can't place (e.g. `/mnt/c/...`)
  instead of showing a misleading "unchanged".
- `push`/`pull` refuse such projects with a ready-to-paste `[mappings]`
  snippet computed from the projects' real paths (recovered from session
  cwd fields and validated against the directory name); `--force`
  overrides. `init`/`remotes add` offer to add the prefix mapping
  interactively; `doctor` gains a project-coverage check.

### Git awareness

- `push` warns (stderr, advisory only) when a synced project's repo has
  uncommitted changes or commits not pushed to any upstream — session
  context arrives before the code does. Suppress with `--quiet-git` or
  `--yes`. `doctor` gains the same scan.

### Session-store sanity

- `doctor` notes other users' `~/.claude` session stores on the machine
  and warns specifically when running as root while non-root stores
  exist (claude-hop only syncs the current user's store).

### Fixed

- `claude-hop upgrade` on uv installs now bypasses uv's index cache
  (`uv tool upgrade --reinstall`); right after a release the cache could
  report "Nothing to upgrade" for a version PyPI already serves.

## [0.3.0] - 2026-07-07

### Added

- Multiple remotes: named `[remotes.<name>]` config tables with optional
  per-remote mappings merged over the global `[mappings]`. `push`, `pull`,
  `diff`, and `status` take an optional REMOTE argument; `--all` on
  push/pull syncs every remote (continuing past failures, with a summary
  table); `doctor` checks every remote by default.
- `claude-hop remotes` command group: `list` (with `--check` SSH probing),
  `add`, `remove`, `rename`, and `migrate` for upgrading old single-remote
  configs (backed up first, never auto-migrated). Old configs keep working
  as a remote named `default`.
- `init` with an existing config now offers to add another remote instead
  of overwriting.

## [0.2.0] - 2026-07-07

### Added

- Single-project sync: `push`, `pull`, and `diff` accept optional project
  selectors — filesystem paths (`.`, `~/work/webshop`) or encoded names as
  shown by `status`. Only the selected projects sync; the `[sync]` extras
  are skipped when a selection is given. Unknown selectors fail with a
  closest-match suggestion, and selective pull fetches only the requested
  project directories from the remote.
- `claude-hop upgrade`: self-upgrade to the latest PyPI release, detecting
  whether the tool was installed via uv, pipx, or pip; refuses on
  development checkouts.
- ASCII-art startup banner on `claude-hop init` (terminal ≥ 80 columns
  only; plain one-line header when piped or narrow).

## [0.1.0] - 2026-07-07

Initial release.

### Added

- Path remap engine: rewrites both encoded project directory names and
  absolute paths inside session JSONL files, in either direction, with
  boundary-aware single-pass substitution and round-trip identity.
- `claude-hop init` — interactive setup: SSH connection test, remote home
  auto-detection, rsync checks, config written to
  `~/.config/claude-hop/config.toml`.
- `claude-hop status` — projects table with remapped names; flags
  ambiguous mappings and collisions.
- `claude-hop diff` — dry-run summary of what would sync, per project,
  in both directions.
- `claude-hop push` / `claude-hop pull` — merge sync over SSH (rsync,
  newer file wins, never deletes) with `--dry-run`, `--yes`, `--force`.
- `claude-hop doctor` — environment checks: SSH, rsync versions, config,
  running Claude Code, stale staging dirs.
- Safety: staging-dir remapping (never mutates `~/.claude/projects` in
  place), refusal to sync while Claude Code is running, tarball backup
  offer on first pull into existing sessions.
- Optional `[mappings]` config table for projects at different relative
  paths on the two machines.
- Local-path mode (`host = ""`) for syncing to a mounted directory.
- Docker-based end-to-end test rig (`make e2e`) and GitHub Actions CI.
