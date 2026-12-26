# Sansheng Cleanup · sansheng-disk-cleanup

[中文](./README.md) | **English**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.png">
  <img src="assets/logo.png" alt="Sansheng Good Morning AI" width="220">
</picture>

**macOS disk cleanup built for heavy AI users**

Months of Codex, Claude Code, Antigravity and Cursor can silently fill hundreds of gigabytes. Generic cleaners only look at browser caches and logs, leaving AI session histories, batch-generated images, worktree intermediates, build artifacts and model weights untouched.

`v1.0` strips away heavy ceremony so the model can think freely while scripts enforce hard safety boundaries: **no setup questionnaire, no offline HTML dashboard, and no separate heavyweight session-cleanup workflow.** One read-only triage pass surfaces caches, worktrees, AI agent sessions and large directories together; the model investigates freely and proposes a plan in chat; a single sealed executor verifies and runs approved removals with real `/bin/df` accounting.

If this helps, please Star the [GitHub repository](https://github.com/sanshengai/sansheng-disk-cleanup). To install, send this message to your AI agent (Claude Code, Codex, Antigravity or any agent supporting `SKILL.md`):

```text
Please install the Skill from https://github.com/sanshengai/sansheng-disk-cleanup and help me investigate where my disk space went.
```

See [GitHub Releases](https://github.com/sanshengai/sansheng-disk-cleanup/releases/latest) for releases. macOS only; requires Python 3.9+ (standard library only; `rg` recommended for fast reference checks).

## Three core principles

### 1. One read-only triage that naturally includes AI agent sessions

`scripts/triage.py` measures in parallel without modifying your disk and organizes findings into:

- **Full-volume reconciliation & system health audit (no `sudo`)**: reconciles `/bin/df` Data volume usage against top-level visible folders alongside macOS Purgeable space, APFS local snapshots, Spotlight daemon/log health, `.fseventsd` metadata pressure and unlinked-but-open ghost files (`lsof +L1`), emitting a read-only `sudo du` diagnostic card only when an unaccounted gap or warning warrants manual inspection.
- **Tier 1 (regenerable caches)**: allowlisted caches with no open handles and no writes during the quiet window, paired with check/delete commands; resolves real per-user macOS temp/X directories via `DARWIN_USER_TEMP_DIR` even when a host overrides `TMPDIR`, deduplicates Chrome `code_sign_clone` extents on APFS, and covers Orca updater/browser caches plus idle Antigravity `.tempmediaStorage` decoded media caches.
- **Tier 2 (removable worktrees) & Orca workspace governance**: regular Git worktrees are verified unlocked, clean, unreferenced and pushed to remote (`git worktree remove`); when Orca is installed, `triage.py` reads `orca worktree ps` and `orca workspace cleanup rules` read-only, keeps Orca-managed worktrees out of raw `git worktree remove`, and surfaces native `orca worktree rm` guidance once inactive and merged.
- **AI Agent sessions & history**: read-only inventory of Claude Code, Codex, Antigravity, Grok, Cursor and Orca (`agy-sessions`, `chat-scratch`, attachments and shared DBs) handled right inside the same conversation alongside ordinary disk usage, with hard protection for memories, vaults/keys and shared SQLite databases.
- **Tier 3 (local AI models, large folders, growth diff & duplicates)**: covers HuggingFace (resolving `hub/blobs` shared weight symlinks, `.incomplete` remnants and orphan blobs), Ollama, LM Studio, Whisper, PyTorch and ModelScope caches; `--prev` growth diff reconciled against `/bin/df`, plus APFS duplicate payload distribution (≥20 MB).

### 2. Free-form LLM investigation, chat-first approval

No rigid knowledge cards, questionnaires or offline HTML boards. Using the triage map, the model drills freely into huge directories, inode spikes and active concurrent tasks to answer four questions -- **who created it, for which task, whether it is done, and who still consumes it** -- then presents a risk-tiered plan directly in chat (handing active concurrent agent workspaces back to their owning sessions for self-cleanup).

### 3. Single sealed executor with mechanical safety rails

After your approval in the current turn, the agent passes an `items.json` list to `scripts/quick_act.py` instead of writing ad-hoc shell scripts:

- **Hard protection (`scripts/protect.py`)**: blocks system paths, personal folders, credentials, Claude `memory/`, Codex shared SQLite databases, current session IDs and custom user-protected paths (symlink-safe).
- **Multi-layer verification**: `plan` seals target inodes and an O(1)-memory streaming `file_digest`; `run` pilots the first item (`--pilot`) and re-checks production folders, Git tracked files, real `.git` repos (ignoring ephemeral `pytest-of-*` test fixtures), active code/doc consumers, recent commits, other agents' recent transcripts, `lsof` open files and `mtime`-based quiet windows right before every deletion.
- **Simple chat consent, ironclad hard guards**: once the cleanup list is presented clearly in chat, replying with a simple approval (e.g. "yes", "ok", "confirm", "同意") is enough for `verified_obsolete` direct deletion -- no more copy-pasting full folder paths or magic phrases; optional 7-day rename quarantine (`<name>.待删-YYYYMMDD`) remains available whenever you want a rollback window. Hard guards (system paths, credentials, memories, shared DBs, Git tracked files, open files, running apps, quiet-window writes, post-seal tampering and newly-active concurrent sessions) stay strictly unbypassable, and every run appends to `cleanup-log.md`, `quick-receipt.jsonl` and `/bin/df` volume observations (`quick-space.jsonl`).

## Companion tools

- **`scripts/clone_dedupe.py`**: turns verified duplicate files (full SHA-256) into APFS clones in place -- keeping every path working while storing one physical copy.
- **`scripts/cold_store.py`**: finds long-idle large folders, checks reverse symlinks and active consumers, offloads via your configured off-disk tool and verifies before removing local copies.
- **`scripts/disk_watch.py`**: 1-second free-space check comparing against ~7 days ago; notifies only on low space or sudden drops (no cron installed).
- **`scripts/production_handoff.py`**: reads per-task `production-handoff.json` manifests to protect sources, deliveries and acceptance evidence.

## Manual install & CLI

```sh
git clone https://github.com/sanshengai/sansheng-disk-cleanup ~/.claude/skills/sansheng-disk-cleanup
```

```sh
# 1. Read-only triage (including AI agent sessions)
python3 scripts/triage.py --out /tmp/sansheng-triage/now

# 2. After user approval: verify & seal → pilot → execute
RUN=~/.sansheng/disk-cleanup/runs/$(date +%Y%m%d-%H%M%S)
python3 scripts/quick_act.py plan  --items "$RUN/items.json" --user-text '<user message>' --run "$RUN"
python3 scripts/quick_act.py run   --run "$RUN" --seal <seal> --pilot
python3 scripts/quick_act.py run   --run "$RUN" --seal <seal>

# 3. Purge expired 7-day quarantine items
python3 scripts/quick_act.py purge --all --days 7 --dry-run
python3 scripts/quick_act.py purge --all --days 7
```

Optional local configuration (kept outside the repo):

- `~/.sansheng/disk-cleanup/triage-local.json`: workspace root, production folders, ledgers, off-disk backup adapter, cold-storage CLI and watch thresholds (see [references/triage-local.example.json](references/triage-local.example.json)).
- `~/.sansheng/disk-cleanup/profile.json`: extra protected paths (`{"protect": [...]}`).

## Documentation

- [SKILL.md](SKILL.md): agent entry guide, four hard rules and three-step workflow
- [references/investigation.md](references/investigation.md): triage usage, free-form investigation, APFS accounting & concurrent multi-agent rules
- [references/agent-sessions.md](references/agent-sessions.md): AI agent session locations, safety boundaries and unified cleanup workflow
- [references/execution.md](references/execution.md): `quick_act.py` schema, quarantine/purge, recovery, APFS dedupe, cold storage & watch
- [references/production-handoff.md](references/production-handoff.md): production handoff manifest protocol & space receipts
- [SECURITY.md](SECURITY.md): safety boundaries and vulnerability reporting
- [CHANGELOG.md](CHANGELOG.md): release history

## Author & license

Built by [Sansheng Good Morning AI](https://sanshengai.top). Code and docs are licensed under [MIT](LICENSE); official logo and brand rights are reserved as described in [BRAND.md](BRAND.md).
