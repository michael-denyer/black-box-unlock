# Architecture

Code forensics tool based on Adam Tornhill's "Your Code as a Crime Scene".
Signals are extracted from git history and GitHub Actions, joined per file,
and served as JSON, an offline HTML investigation report, MCP tools (`bbu-mcp`), a fresh
change-review decision, and an ambient coupling-guard hook for Claude Code.

## Module layout

```text
src/black_box_unlock/
├── cli.py                  # Typer CLI: analyze-repo, review-change, doctor, xray, hooks
├── complexity.py           # Indentation-depth complexity proxy
├── doctor.py               # Shared local health, config/profile, and hook diagnostics
├── analysis.py             # Pipeline: fetch -> parse -> join -> AnalysisResult
├── mcp_server.py           # MCP server: 10 annotated read-only tools + thread-safe cache
├── review/
│   ├── models.py           # Request, parameters, evidence, action, and result models
│   ├── resolve.py          # .bbu.toml table, then profile, then request
│   ├── evidence.py         # File, coupling, test-link, and CI evidence for selected paths
│   ├── rules.py            # The action rules, in order, and project_change_review
│   ├── hook.py             # PreToolUse Bash adapter for offline commit/PR review
│   └── run.py              # Collect the change, analyze it afresh, review it
├── config.py               # .bbu.toml parsing
├── path_roles.py           # Project and built-in path-role classifier (sets FileForensics.path_role)
├── guard.py                # Coupling guard: small typed cache for the edit hook
├── core/
│   ├── models.py           # Pydantic models (FileForensics, AnalysisResult, ...)
│   ├── exceptions.py       # NotAGitRepoError, GitToolNotFoundError
│   └── logging.py          # loguru configuration (--verbose)
├── git/
│   ├── log.py              # Native git log --numstat extraction, rename following
│   ├── history.py          # HistoryWindow: non-bulk commits, live paths, rename identity
│   ├── churn.py            # FileChurn aggregation
│   ├── coupling.py         # Temporal coupling (symmetric ratio, directional rates)
│   ├── changes.py          # Base, staged, and working-tree selection
│   ├── ownership.py        # Authors, main author share, last active
│   └── defects.py          # Bug-fix commit detection
├── cicd/
│   ├── models.py           # Typed workflow, job, step, and CI result models
│   └── github_actions.py   # One run snapshot, failure + flaky-step collection
└── visualization/
    ├── html.py             # Offline document composition + package resources
    ├── report_data.py      # AnalysisResult + confidence-enriched raw pairs
    └── assets/             # Investigation UI, ECharts, and Tabulator
```

## Signals

| Signal | Source | Formula |
|--------|--------|---------|
| Hotspot score | git + file contents | commits x indentation complexity, auto-detecting 2-space vs. 4-space indentation and reading regular-file git blobs (symlinks, serialized-data/lockfile/generated-asset files, and generator-marked files score 0; notebooks scored over code cells; `review-change --staged` reads the git index) |
| Temporal coupling | git | co_changes / min(commits_a, commits_b), plus rate_a_to_b = co_changes / commits_a and rate_b_to_a = co_changes / commits_b, and up to 3 most-recent shared commit SHAs (`recent_shared_commits`). Pairs need at least 2 shared revisions and are ordered by the 95% Wilson lower bound of the symmetric ratio (`ratio_lower_bound`); `coupled_with`, the edit hook, and `review_change` order partners by the bound of the edited file's own rate (`rate_lower_bound`) and keep a partner only when that rate reaches `min_ratio`. Pairs with a side missing from HEAD are dropped and counted |
| Bulk commits | git | Commits touching more than `max_changeset_size` (50) files are excluded from churn, ownership, bug-fix, and coupling counts. X-Ray reads one file's history and keeps them |
| Ownership risk | git | `unowned`: 0 human authors (bot-only commits). `diffuse`: > 3 authors and the main author holds < 50% of non-bot commits. `shared`: > 3 authors, one holds >= 50%. `owned`: 1 to 3 human authors. `orphaned` needs a last-active date judged against today and is not decided, because the window bounds `last_active`. `FileForensics` carries `main_author`, `main_author_share`, `last_active` |
| Bug-fix commits | git messages | fix(ing)/bug/hotfix/defect/regression + leading `revert` + repair verbs (correct/broke/crash/repair/fault/malfunction/stuck/hang), excluding docs/style/test/chore/ci/build/refactor/feat-prefixed commits (including `!:` breaking changes) |
| Build failures | gh CLI | failed workflow details plus paths changed in each failed commit; implication, not causality |
| Flaky steps | gh api | flaky_runs / runs, where a flaky run has a step that failed on attempt N and passed on attempt M>N of the same run; when a workflow has flaky steps, up to 50 recent single-attempt runs of that workflow are also sampled so `runs` and `flaky_rate` reflect cross-run frequency |

One frozen `CouplingPolicy` in `core/models.py` holds the coupling and bulk
thresholds: `min_ratio` 0.3, `min_shared_revisions` 2, `max_changeset_size`
50, and `require_live_partner` true. The `[coupling]` table in `.bbu.toml`
overrides the defaults, and CLI or MCP arguments override the table.

### Renames

`fetch_git_history` follows renames that git detects inside the window. It
walks the log from newest to oldest and reports every commit's files under
their name at the end of the history. Every signal therefore sees one file:
churn, coupling, ownership, bug-fix counts, CI attribution, the edit hook's
snapshot, and the MCP tools. `FileForensics.renamed_from` lists the older
names whose history was merged. A name reused by a new file after a rename
stays a separate file. Detection uses git's default similarity threshold
(50%); bbu does not expose `--find-renames` tuning. A rename commit counts
once, on the new path, and adds no line churn when the content is unchanged.
X-Ray follows one file with `git log --follow` and reads each parent snapshot
under the name the file had there. `review-change` adds the renames its own
change makes, which history cannot see yet.

## Data flow

![Three paths serve the coding agent. MCP signal tools cache repository analysis; the edit hook reads its independent coupling snapshot; every signal follows renames; fresh change review resolves the request and profile, adds the change's own renames, and returns zero to three actions through CLI, MCP, or the plugin.](../assets/diagrams/architecture.svg)

## Degraded modes

- Not a git repo -> `NotAGitRepoError`, CLI prints error, exit 1
- git missing -> `GitToolNotFoundError`, same handling
- gh missing/unauthenticated -> `ci_status.state` is `unavailable`, errors are reported, analysis continues
- one failed CI detail request -> `ci_status.state` is `partial`; successful run data is preserved
- a `gh api` call that runs past 60 seconds -> treated as a failed request; run pages are followed up to 10 pages of 100, and only runs created within the analysis `--days` window count
- missing review base -> `InvalidRevisionError`, CLI prints a clean error
- unresolved merge conflict -> `ChangeSelectionError`; no misleading actions are returned
- invalid `.bbu.toml` or unknown profile -> `ConfigurationError`; no review runs

## Product constraints

The product stays agent-native through MCP and the Claude Code and Codex
plugins. Both load the same `skills/` directory and MCP server; the edit hook
runs in Claude Code only, since Codex skips hooks for root-manifest plugins
and sends patches rather than file paths to any hook it does load. Every agent
under `agents/` has a skill of the same name so Codex, which has no agents,
gets the same guidance (`tests/unit/test_version.py` pins this). The HTML report
is a self-contained investigation workspace.
There is no IDE telemetry, PR-flow dashboard, or composite risk score.
