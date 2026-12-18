# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Hypothesis property tests (`tests/unit/test_properties.py`): the indentation fallback agrees with `ast` on generated Python, brace scanners ignore braces inside strings and comments, every scanner keeps spans inside the file for text mixing declaration lines, delimiters and random text, `spearman_rho` matches the closed form and is rank-based, and `top_decile_share` does not depend on path names.

### Changed

- CI measures line coverage and fails when it drops below 95%.

## [2.3.2] - 2026-12-17

### Changed

- Type-check with ty 1.3.0 instead of Pyrefly in the `prek` gate, with warnings treated as errors.

## [2.3.1] - 2026-12-09

### Security

- Validate git revision and GitHub `commit_sha` inputs against leading-`-` option injection, terminate git options cleanly across subprocess calls, and batch `git cat-file` via resolved hex OIDs for newline-safe filenames.
- Replace backtracking regex matching in `.bbu.toml` `path_roles` globs with a bounded linear-time NFA matcher, enforce wildcard/length caps, and reject symlinked `.bbu.toml` configs with `O_NOFOLLOW`.
- SHA-pin all `prek.toml` hooks, enforce `UV_LOCKED=1` in CI, add differential/SARIF digest-pinned OSV-Scanner coverage, and verify release artifact SHA-256 digests across jobs.

## [2.3.0] - 2026-12-04

### Added

- MCP `ToolAnnotations` (`readOnlyHint=True`, `destructiveHint=False`,
  `idempotentHint=True`, accurate per-tool `openWorldHint`), package
  `serverInfo.version`, and `outputSchema` / `structuredContent` across all
  `bbu-mcp` tools.
- New local-only `doctor` MCP tool sharing `diagnose_repo` with `bbu doctor`,
  exposing `config_path`, `default_profile`, `coupling`, `profiles`,
  `profile_details`, `path_role_rules`, and `hook_log`.
- Kind-filtered CLI gating via `bbu review-change --fail-on` (exits `3` when
  matching actions fire, evaluated before `max_actions` truncation, avoiding
  collision with Click/Typer exit `2` and runtime exit `1`).
- Advisory `PreToolUse` `Bash` hook (`bbu review-change-hook`, wired in
  `hooks/hooks.json`) for offline change review before `git commit` and
  `gh pr create`, with opt-in `--block-on` blocking.
- Supporting commit SHAs (`recent_shared_commits`, up to 3 most-recent shared
  commits) on `TemporalCoupling`, `CouplingInfo`, `review_change`'s
  `CouplingEvidence`, and short SHAs in `coupling-guard` warnings.
- `Commit.sha` populated by `fetch_git_history` (defaults to `""` for synthetic
  or legacy fixtures).
- `TestGapEvidence.related_test_paths` listing concrete untouched test files
  linked to uncovered changed source files, and `NoChanges.warnings` for
  shallow-clone visibility.

### Changed

- `review_change`'s `add_or_update_tests` rule now tracks per-file test
  coverage: modifying one test file no longer suppresses the warning for other
  changed source files that have concrete untouched related tests (via
  historical test coupling or directory-aligned repository test naming), while
  avoiding false positives on source files with no dedicated test file.
- `bbu doctor` now exits `1` when `ok` is `False`, and `resolve_repo_root`
  validates `.git` worktree pointer files so broken worktrees report cleanly
  instead of crashing MCP tools.
- CLI error output now writes to `stderr` (`Console(stderr=True)`,
  `markup=False`) so `stdout` stays pure JSON/HTML, and Loguru uses
  `colorize=None` to respect non-TTY pipes and `NO_COLOR`.
- `bbu-mcp` protects `_cache` with a lock for concurrent tool calls,
  invalidates caches on `git fetch --unshallow` and `.mailmap` edits, surfaces
  `ci_status` on `get_hotspots` and `get_file_forensics`, skips unused `gh`
  calls in `get_coupled_files`/`get_ownership`, and allows
  `review_change(base_ref=...)` to select `base` mode while rejecting
  conflicting `mode` + `base_ref`.
- Bumped coupling-guard `CACHE_VERSION` to `6` (rebuilding caches with
  `recent_shared_commits` and `shallow_clone`), added a 10s cold-cache git
  timeout, and fixed `coupling-guard-hook` handling of `NotebookEdit`,
  `tool_input: null`, relative `file_path` with subdirectory `cwd`, staged
  `git mv` renames, and silent non-repo edits.
- Fixed `review_change` coupling orientation when both sides changed
  (independent of alphabetical directory order), honored `[profiles.default]`
  without `default_profile`, allowed `--profile default` round-tripping,
  classified `.mcp.json` as `config`, and synced `skills/*` and
  `agents/git-forensics.md` with live MCP output keys.
- Hardened `review-change-hook`, `path_roles`, `spans`, `analysis`,
  `validation`, `visualization`, and `cicd`: moved `--block-on` validation
  inside the hook boundary, fixed `git commit -am` / `git add && git commit`
  inline-staging reviews and flag parsing, added `NotebookEdit` to `hooks.json`,
  prioritized `generated` before `test`/`migration`, fixed the `spans.py`
  escaped-newline line-shift bug, aligned `run_analysis(..., rev=...)` X-Ray to
  `rev`, unified `validation` blob reads on `read_git_blobs` (fixing symlinks),
  removed duplicate unread `analysis.couplings` from HTML reports, and preserved
  `gh` stderr diagnostics on CI failures.
- Performance and contract cleanups: batched `git cat-file --batch` + blob-OID
  span caching in `git/xray.py` and shared single-pass `ls-tree -z` manifests,
  replaced quadratic commit-file scans and no-rename DAG passes in `git/log.py`,
  collapsed warm-cache `coupling-guard-hook` git calls via `status --porcelain=v2`,
  bypassed full git analysis in `get_ci_failures`/`get_flaky_steps`, parallelized
  CI job fetches, refactored `spans.py` to a declarative language table, typed
  `DoctorReport`, made `hook.log` writes atomic with hook tags, serialized
  `ChangeReview.omitted_action_kinds`, removed dead `include_ci` params from
  `get_coupled_files`/`get_ownership` and unused `OwnershipRisk.orphaned` /
  `FlakyStepStats.is_active`, and extracted `hooks.py` + `render_validation_report`.

## [2.2.0] - 2026-12-04

### Added

- New `get_repo_overview` MCP tool returning top hotspots, top couplings,
  diffuse ownership, summary counts, and optional CI/flaky signals in one
  compact response (~5 KB instead of parsing full CLI JSON).
- Multi-language function X-Ray span and complexity attribution (zero external
  dependencies) for JavaScript/TypeScript (`.js`, `.jsx`, `.mjs`, `.cjs`,
  `.ts`, `.tsx`, `.mts`, `.cts`), Go, Rust, Ruby, Java, Kotlin, C#, Swift, PHP,
  and Dart, including exact `start_line`/`end_line`, complexity, and
  `hotspot_score`.
- `OwnershipRisk.unowned` for files with zero human authors (bot-only commits),
  instead of reporting them as `owned`.
- Directional `rate_lower_bound` on `CouplingEvidence` in `review_change`.

### Changed

- `get_hotspots` replaces unbounded per-file `coupled_with` arrays with
  `coupled_count` (~85% smaller agent context payload); full partner lists
  remain on `get_file_forensics` and `get_coupled_files`.
- `review_change` now ranks `check_coupled_paths` by directional
  `rate_lower_bound` instead of symmetric `ratio_lower_bound`, matching
  `get_coupled_files` and `coupling-guard`.
- `indentation_complexity_lines` auto-detects 2-space vs. 4-space indentation
  when using the default `tab_size`, so 2-space languages (TypeScript, JS,
  Ruby, YAML) score on the same logical scale as 4-space code.
- Auto `xray_top` in `run_analysis` prioritizes `source` and `migration` files
  over tests and marks un-X-Rayed files with `xray_skipped="not requested"`.
- `collect_ci_signals` samples up to 50 recent single-attempt runs for workflows
  that exhibit flaky steps so `runs` and `flaky_rate` reflect cross-run
  frequency rather than inflating single flakes to `1.0`.
- `run_analysis` reads regular-file blobs from Git objects (skipping symlinks),
  and `review_change --staged` scores staged index blobs rather than the
  working tree.
- `path_roles` evaluates `docs-path` before `test-path`, classifies common
  lockfiles (`pnpm-lock.yaml`, `package-lock.json`, `go.sum`) as `generated`
  with `0.0` complexity, and recognizes `.ipynb`, `.dart`, `.ex`/`.exs`,
  `.mjs`/`.cjs`/`.mts`/`.cts`, `.svelte`, `.bash`, `.codex-plugin/`, `.agents/`,
  `plugin.json`, `mcp.json`, and `tsconfig.json`.
- A change review parses `.bbu.toml` once instead of twice, so the policy and
  the path roles of one review always come from the same file state.
  `run_analysis` takes an optional `config` for this.

### Fixed

- `PostToolUse` `coupling-guard-hook` resolves the edited file's enclosing
  repository (supporting multi-repo workspaces and linked worktrees such as
  `.claude/worktrees/...`) and suppresses warnings for coupled partners already
  modified in the working tree or index.
- Subdirectory invocations now resolve the enclosing repository root across
  CLI commands, `bbu doctor`, and MCP tools; `bbu xray` and
  `bbu coupling-guard` normalize absolute and `./`-prefixed paths via
  `relative_to_repo`.
- `bbu-mcp` cache invalidates on `.bbu.toml` edits, bypasses stale caching for
  `include_ci=True`, validates positive/unit-interval parameter bounds, and
  surfaces `ValidationError`/`ValueError` as `ToolError`.
- Non-linear merge history after a rename preserves sibling-branch commits in
  both `fetch_git_history` and `xray_file`.
- Git invocations pass `-c color.ui=false -c diff.noprefix=false
  -c diff.mnemonicPrefix=false` so user git configs cannot break X-Ray or rename
  tracking.
- X-Ray cuts history cleanly at zero-byte `new file mode` file creations,
  disambiguates Python `@property`/`@setter`/`@deleter` spans, and preserves
  Ruby `def self.*` method names.
- Defect classification excludes Conventional Commits breaking-change prefixes
  (`feat!:`, `refactor(scope)!:`) and anchors `revert` matching to commit
  subject prefixes.

## [2.1.0] - 2026-10-11

### Added

- A Codex plugin in the portable Agent Plugins format: `plugin.json` at the
  repository root with OpenAI presentation under `extensions.com.openai`,
  `.codex-plugin/plugin.json` as the fallback for older Codex builds,
  `mcp.json` bundling `bbu-mcp` over stdio, and
  `.agents/plugins/marketplace.json` so
  `codex plugin marketplace add michael-denyer/black-box-unlock` works. Codex
  does not load the coupling guard hook for root-manifest plugins; a build
  that falls back to `.codex-plugin/` loads it, and it exits without output
  because Codex sends a patch rather than a file path.
- README badges for PyPI, the Claude Code plugin, and the Codex plugin.
- `bbu analyze-repo` JSON and the HTML report payload carry a `provenance`
  object (HEAD oid, time, window, shallow-clone flag, bbu version, warnings),
  the same one `bbu-mcp` results already had.

### Changed

- `confidence_lower_bound` is renamed, because it named two different
  numbers. Coupling pairs (`couplings` in `bbu analyze-repo` JSON and the HTML
  payload, `couplings` in `bbu review-change` output) carry
  `ratio_lower_bound`, the 95% Wilson lower bound of `coupling_ratio` over
  the smaller revision count. Partner entries (`coupled_with` in file
  forensics, `coupled_files` from the `get_coupled_files` MCP tool) carry
  `rate_lower_bound`, the bound of `rate_to_partner` over the file's own
  revisions. The values are unchanged; consumers that read the old key must
  switch. The coupling guard cache is version 5, so existing caches rebuild
  on first use.
- `validation.py` is the experiment alone: the terminal rendering of a
  `ValidationReport` lives in the CLI, and the `cat-file --batch` read goes
  through the new `git.run.run_git_bytes`, so the not-a-repo guard and the
  git-missing mapping are defined once. `cicd.github_actions.observe_steps`
  replaces `flaky_steps_from_jobs` and its `include_stable` flag: it returns
  a record for every executed step and `summarize_flaky_steps` decides what
  is reported. `bbu validate`, `bbu analyze-repo`, and `bbu doctor` print the
  same output as before.
- X-Ray functions in languages without span attribution (every supported
  language except Python) report `complexity` and `hotspot_score` as `null`
  with `score_unavailable_reason: "no span attribution for this language"`,
  the same channel an unparseable Python snapshot already used, instead of a
  misleading `0.0`.
- `FileForensics.path_role` is required and no longer defaults to the
  built-in classification; `PathRole` is defined in `core.models` and stays
  importable from `path_roles`. `FlakyStep` and `FlakyStepSummary` are folded
  into `FlakyStepStats`, whose count invariant now checks the merged totals.
- `black_box_unlock.config.ReviewProfile` is now `ReviewOverrides`, the one
  shape for the five optional review policy values, and `ChangeReviewRequest`
  is that shape plus a selector and a profile name. The request rejects
  unknown fields. `bbu review-change` and the MCP `review_change` tool keep
  their arguments and results.
- `bbu-mcp` tools and the `coupling-guard-hook` command resolve file paths with
  one shared function. It resolves parent directories but not the final
  component, so a path that reaches the repository through a symlinked
  directory such as macOS `/tmp` is accepted where the MCP tools used to
  reject it, and a tracked symlink keeps its own path in both.
- The coupling guard cache stores `null` instead of `"unknown"` as `head_oid`
  for a repository with no commits. A cache written for such a repository by
  an earlier version is rebuilt once.
- `/analyze`, `/hotspots`, and `/review-change` are skills under `skills/`
  instead of `commands/`, shared by both plugins, alongside a `git-forensics`
  skill that mirrors the agent. Claude Code loads `skills/` on its own and
  prefers a skill over a command of the same name, so the command files were
  dead once the skills existed. Invocation names are unchanged; the bodies now
  describe 2.0 fields (`rate_to_partner`, `ownership_risk`, `omitted_actions`,
  `warnings`, `provenance`) and install via `uv tool install black-box-unlock`.

### Fixed

- The HTML report keeps the `path_role` the analysis assigned, so
  `[[path_roles]]` project rules apply to the report's scope filter, role
  badges, and coupling endpoints. The report used to reclassify every file
  with the built-in rules alone. The embedded payload no longer carries
  `path_role_rule`, which the report never read.

## [2.0.1] - 2026-10-11

### Changed

- `bbu-mcp` file results say `xray_skipped: "not requested"` and omit
  `functions` and `xray_failed`, because the MCP analysis never runs X-Ray.
  Call `xray_file` for per-function churn.
- Change-review provenance names its timestamp `analysed_at`, matching
  `Provenance.analysed_at`, instead of `observed_at`. Readers of the review
  JSON must rename the key.

### Fixed

- `is_high_risk`, `summary.high_risk_ownership`, and the HTML report's
  "diffuse ownership" badge now use the same rule as `ownership_risk` and the
  review focus action: more than three authors and no one holding half the
  non-bot commits. A file with four authors and one dominant author is no
  longer a risk anywhere.
- Diagram labels and alt text in README and `docs/ARCHITECTURE.md` no longer
  describe rename handling as a review-only feature.

## [2.0.0] - 2026-10-11

### Changed

- A shallow clone says so. MCP tool results carry `provenance.warnings`, the
  `review_change` tool and `review-change` JSON carry `warnings`, and
  `analyze-repo` and `review-change` print the same line to stderr (the CLI
  `analyze-repo` JSON leaves `provenance` null). Counts from a shallow clone
  are lower bounds.
- Review reports `omitted_actions`, the number of candidate actions that
  `max_actions` cut. `review-change` prints `N more actions omitted
  (max_actions=M)` to stderr when the count is non-zero. Before, a dropped
  action left no trace.
- Ownership now says who owns a file, not only how many people touched it.
  `FileOwnership` and `FileForensics` gain `main_author`,
  `main_author_share` (the main author's commits over non-bot commits), and
  `last_active` (latest non-bot commit in the window). `FileOwnership` also
  gains `authors_by_commits`. Ties for main author go to the most recent
  commit, then the lower name. `commits` still counts bot commits. A new
  `ownership_risk()` returns `owned`, `shared`, or `diffuse`. `diffuse` needs
  more than 3 authors and a main author below 50%. `orphaned` is reserved and
  never returned, because the window bounds `last_active`. `review-change`
  fires its focus action on `diffuse` only, so a four-author file where one
  author wrote 90% of commits no longer triggers it. The `get_ownership` MCP
  tool returns the new fields and `ownership_risk`. `is_high_risk` and the
  report's ownership count still use the author count alone, and the HTML
  badge "diffuse ownership" still means more than three authors regardless
  of share. Timestamps are
  the commit timestamps `fetch_git_history` returns (author date by default).
- One frozen `CouplingPolicy` now drives `analyze-repo`, the MCP tools, the
  edit hook, and `review-change`. Its defaults are `min_ratio` 0.3,
  `min_shared_revisions` 2, `max_changeset_size` 50, and
  `require_live_partner` true. The `[coupling]` table in `.bbu.toml`
  overrides them. `analyze-repo` and the MCP tools used a floor of 1 shared
  revision, so most reported pairs were single observations. They now use 2,
  like review and the hook. `analyze-repo` gains `--min-shared-revisions`
  and `--max-changeset-size`.
- Each coupling pair reports `rate_a_to_b` and `rate_b_to_a` beside the
  symmetric `coupling_ratio`. `CouplingInfo` reports `rate_to_partner`.
  `coupled_with`, the edit hook, and the `check_coupled_paths` action keep a
  partner only when the edited file's own rate reaches `min_ratio`. Editing
  a hub file no longer warns about every small file it once touched. The
  hook's default threshold moves from a 0.5 symmetric ratio to this 0.3
  directional rate.
- Coupling partners missing from HEAD are dropped and counted in
  `summary.dropped_deleted_partners`. Review and the hook no longer
  recommend deleted files.
- Commits touching more than `max_changeset_size` files are excluded from
  churn, ownership, bug-fix, and coupling counts, not only from pair
  generation. `summary.ignored_large_changesets` counts them. X-Ray keeps
  them because it reads one file's history. `bbu validate` excludes them from
  both halves so it validates the ranking `analyze-repo` produces.
- A partner's `confidence_lower_bound` in `coupled_with`, hook warnings, and
  review evidence is the Wilson bound of the oriented rate (shared over the
  edited file's revisions), so it never exceeds the rate shown beside it. The
  symmetric bound still orders pairs in `couplings`.
- Live partners are judged against the tree at the analysed revision, so a
  `review-change --base` of a branch that deletes a file still reports that
  file's partners. The frozen HTML report lists partners from `couplings` and
  so still shows a leaf beside a hub that the tools omit.
- JSON and API shape. `parameters.coupling` replaces
  `parameters.min_coupling` and `parameters.max_coupled_files_per_commit`.
  Review `parameters.min_coupling` and `parameters.min_shared_revisions`
  move under `parameters.coupling`. The edit-hook cache moves to version 3
  and rebuilds once. `run_analysis` takes `policy=` instead of
  `min_coupling=`. `coupling_warnings` takes `policy=` instead of
  `threshold=` and `min_shared_revisions=`. `analyze_temporal_coupling` takes
  `(commits, policy, live_paths)`. `TemporalCoupling.coupling_ratio` and
  `confidence_lower_bound` are computed fields and now appear in JSON.
  `CouplingAnalysis.dropped_deleted_partners` replaces its
  `ignored_large_changesets`.
- History follows renames everywhere, not only in `review-change`.
  `analyze-repo`, the MCP tools, the edit hook, and X-Ray report a renamed
  file's earlier commits, bug fixes, owners, and partners under its current
  path. `FileForensics.renamed_from` lists the older names. Detection uses
  git's default 50% similarity, and `--find-renames` is not exposed. A path
  reused after a rename stays a separate file, in X-Ray too, which stops at
  the file's creation instead of following `--follow` into the older file. The
  edit-hook cache moves to version 4 and rebuilds once, because the same HEAD
  now yields canonical partners. `bbu validate` attributes a test-half fix on
  a file renamed after the cutoff to the file's cutoff name. A rename commit counts once
  and adds no churn when the content is unchanged, so commit and line counts
  shift for renamed files. X-Ray runs `git log --follow` instead of
  `--no-renames`. `CommitFile.former_paths` is new. `ChangedPathIdentity` is
  removed from `review.py`.

### Removed

- Unused code: `extract_file_churn`, `WorkflowRun.is_failure`, the
  `cache_used` field on each change-review provenance (always false), and the
  `jq_required` key in `bbu doctor` output (always false).
- `detect_temporal_coupling` and `DEFAULT_MAX_COUPLED_FILES_PER_COMMIT`.
  Call `analyze_temporal_coupling` with a `CouplingPolicy`.
- Path roles recognise test naming conventions outside a `tests/` directory:
  `_test.go`, `.test.tsx`, `.spec.ts`, `FooTest.java`, `FooSpec.scala`,
  `FooTests.cs`, `_spec.rb`, `_test.rs`, `foo_test.py`, `conftest.py`, and
  `__tests__/`. The `docs`, `config`, `hooks`, `.githooks`, `.github`, and
  `.claude-plugin` directory rules now match only the first path segment, so
  `src/hooks/useThing.ts` is `source` instead of `config`. Every file in the
  analysis JSON and MCP output carries `path_role`, resolved with `.bbu.toml`
  rules, and `get_hotspots` takes `roles` to keep only files with those roles.
  Test naming applies to source extensions only, after the docs, migration,
  generated, and config rules. `run_analysis` now reads `.bbu.toml`, so a
  malformed file fails `analyze-repo` and the MCP read tools with a
  `ConfigurationError`. The pydantic floor is 2.10.
- Every `bbu-mcp` result now carries a `provenance` object: `head_oid`,
  `analysed_at`, `days`, `include_ci`, `shallow_clone`, `bbu_version`, and
  `cached`. `get_hotspots` returns `{"hotspots": [...], "provenance": {...}}`
  and `get_coupled_files` returns `{"coupled_files": [...], "provenance":
  {...}}` instead of bare lists. `Provenance` is a new model on
  `AnalysisResult`; the CLI leaves it unset.
- `bbu-mcp` analyses skip the automatic X-Ray pass (`xray_top=0`), which cost
  about 1.4 s on this repo at 365 days. Use `xray_file` for per-function
  churn.
- `bbu validate` v2. The universe and its complexity are read from the tree
  at the cutoff commit instead of HEAD, history is split by ancestry of the
  cutoff commit on the committer clock that `git log --since` already
  filters on, and the hotspot score is reported beside churn-only,
  file-length, and seeded random (200 draws) baselines with a one-sided
  permutation p-value. Runs with fewer than 20 universe files or 30
  post-cutoff bug-fix commits that change files are flagged
  `insufficient_data`, print counts instead of percentages, are left out of
  the median, and exit 1 when no repo is usable. `ValidationReport` replaces
  `ValidationResult`; `fetch_git_history` gains a `clock` keyword.
  `docs/VALIDATION.md` is re-derived from the v2 method and the v1 per-repo
  table is withdrawn.

### Fixed

- `bbu-mcp` no longer serves stale results after a new commit. The analysis
  cache key now includes the HEAD oid and the current hour, and the cache is
  a least-recently-used store of 8 entries.
- `get_file_forensics`, `get_coupled_files`, `get_ownership`, and `xray_file`
  accept absolute paths inside the repository. They raise a `ToolError` that
  separates "outside the repository", "not in the repository tree", "is a
  directory", and "exists but has no history in the last N days".
  `get_coupled_files` raised nothing before and returned `[]`. A tracked
  symlink is reported under its own path, and a gitignored or untracked file
  is "not in the repository tree". An unborn repository reports no hotspots
  and a null `head_oid` instead of a git error.
- CI failures on merge commits now implicate the files the merge brought in
  (the diff against its first parent). Before, a merge or merge-queue commit
  listed no files and its failure was attributed to nothing
- A flaky step's `flaky_rate` is now `flaky_runs / runs`, over the runs in which
  the step executed. Before, it divided recoveries by attempt observations of
  flaky runs only, so retries inflated it and stable runs never counted. The
  step output gains `runs` and `flaky_runs`. The rate covers only the re-run
  runs examined, since jobs are fetched only for those. `total_attempts`,
  `failures`, `first_seen`, and `last_seen` now include stable re-run runs too
- `gh api` calls time out after 60 seconds and report the timeout in
  `ci_status.errors`. Workflow runs are fetched across up to 10 pages of 100
  instead of the first page, runs repeated across pages count once, a full
  tenth page marks the result partial, and only runs created within the
  analysis `--days` window count. `get_ci_failures` and `get_flaky_steps` cover
  the last 30 days
- Flaky detection stays within one workflow run, so a failure on one commit
  followed by a pass on another is not flaky

## [1.5.2] - 2026-10-10

### Fixed

- The coupling guard cache moved from `.bbu/cache.json` in the working tree to
  `bbu/cache.json` in the worktree's git dir, and the guard refuses to write
  through a symlink. A committed `.bbu` symlink could make the edit hook
  overwrite an arbitrary file. You can delete old `.bbu/` directories
- `bbu review-change --base` reads history only up to the merge base, so the
  branch under review no longer counts its own commits as prior evidence
- Ownership applies `.mailmap` (`%aE`) and ignores bot authors such as
  `dependabot[bot]` and `noreply@github.com`. The review focus action uses
  `HIGH_RISK_AUTHOR_THRESHOLD` instead of a literal 3
- The edit hook no longer discards stderr. `coupling-guard-hook` finds the
  repository root with git, so it works from subdirectories, and still warns
  when the cache write fails. Edits outside the repository are ignored. A
  failure inside a repository appends a line to `<git-dir>/bbu/hook.log`,
  capped at 200 lines, which `bbu doctor` reports
- CI attribution runs `git show` through `run_git`, so non-ASCII paths come
  back unquoted and match history paths, and a failure's git stderr now
  appears in the CI warning and status errors
- `--min-coupling` on `analyze-repo`, `review-change`, and `xray` must be
  between 0 and 1, and `review-change --min-shared-revisions` must be at least
  1. Out-of-range values exit 2 with a usage error instead of a traceback
- The README states that the 46% top-decile median covers the four repos with
  enough bug-fix signal. The six-repo median is 39.5%
- X-Ray attributes deleted lines through each commit's parent snapshot. Added
  lines still use the commit's own snapshot. Before, deletions went to the
  function after the gap or were lost, so a commit that removed one function
  could credit its neighbour
- X-Ray no longer guesses for files without a git diff driver (such as `.js`).
  `bbu xray` returns `skipped: "unsupported language"`, and the top-hotspot
  pass sets `xray_skipped` on the file
- X-Ray survives snapshots that exceed the `ast` recursion limit. Function
  `complexity` and `hotspot_score` are `null` with a
  `score_unavailable_reason` when the current snapshot cannot be parsed
- `docs/XRAY.md` replaces the "negligible cost" claim for `--xray-top 5` with
  measured timings

## [1.5.1] - 2026-10-10

### Changed

- The package keywords now match the GitHub repository topics. They add
  `code-review`, `code-insights`, `clean-code`, `agent-plugin`, `claude-code`,
  and `claude-plugin`
- `run_change_review` takes one `ChangeReviewRequest` (selector, optional
  profile, and policy overrides) and resolves `.bbu.toml` itself.
  `resolve_review_settings`, `ReviewOverrides`, and `ResolvedReviewSettings`
  are removed from `black_box_unlock.config`. The `bbu review-change` command
  and the MCP `review_change` tool keep their arguments and results

### Fixed

- The `maid` prek hook now checks every Markdown file. maid validates only its
  first file argument, so a file was checked only when it came first in a
  batch, and `docs/CODEMAP.md` carried errors that CI never reported
- `docs/CODEMAP.md` now passes maid 0.0.29, which rejects three valid Mermaid
  constructs. The `git log --numstat` participant spells its dashes as `#45;`
  and renders the same text. In the model class diagram, relationships are
  dashed (`..>`) instead of solid (`-->`) and list types render as `list<str>`
  instead of `list[str]`
- Change review keeps a file's history when the selected change renames it.
  The renamed path previously reported zero commits, bug-fix commits, and
  authors, so `focus_review` could not fire for it. Earlier churn, defects,
  ownership, coupling, and CI evidence now follow the current path, and the
  rename revision counts once

## [1.5.0] - 2026-10-10

### Added

- A `LICENSE` file with the MIT text that `pyproject.toml` and the README
  already declare, so GitHub and built distributions carry the licence

### Changed

- Updated locked dependencies: mcp 1.29.0 to 2.2.0, typer 0.27.0 to 0.27.2,
  pydantic 2.13.4 to 2.13.5, pytest-randomly 4.1.0 to 5.0.0, ruff 0.16.0 to
  0.16.9, prek 0.4.11 to 0.5.4, pyrefly 1.1.1 to 1.3.1, zizmor 1.28.0 to
  1.30.1, and the hatchling build pin 1.31.0 to 1.32.4
- The MCP server now uses the mcp 2 `MCPServer` class, and the `mcp`
  requirement is now `>=2.2.0,<3`. Tool names, arguments, and results are
  unchanged; tool errors are raised as `ToolError` so clients still see the
  message

### Fixed

- The `lychee` prek hook no longer fails with exit 100 on every commit made
  from a linked git worktree. It is pinned to the upstream fix for
  lycheeverse/lychee#2292 and still installs lychee 0.24.2

### Security

- Updated locked PyJWT (2.13.0 to 2.15.1), anyio (4.13.0 to 4.15.1), and
  cryptography (48.0.1 to 50.0.2) to releases that clear their open
  advisories; typing-extensions moved to 4.16.0 as an anyio requirement

## [1.4.0] - 2026-07-30

### Added

- `.bbu.toml` project configuration with ordered path-role rules, named review
  profiles, a selectable default profile, and CLI/MCP overrides
- Opt-in `inspect_ci_failures` review actions with the failed workflow name,
  run ID and URL, commit, timestamp, and implicated changed paths
- `bbu doctor` validation for project configuration
- Pyrefly, Markdown link checks, GitHub Actions lint and security checks,
  locked-dependency auditing, and CodeQL

### Changed

- Local Git hooks now run through `prek`; repository hygiene, Ruff, Pyrefly,
  GitHub Actions lint and security checks, Markdown links, Mermaid rendering,
  and locked-dependency auditing run through the same gate in CI
- Dependabot now updates both GitHub Actions and the `uv` lockfile, with grouped
  weekly updates and a seven-day cooldown
- CodeQL scans Python source on pull requests, pushes to `main`, and weekly
- CI failure output now preserves failed-run details and states that changed
  paths are implicated rather than proven causal

### Fixed

- Updated locked Click and MCP releases after dependency auditing found three
  published vulnerabilities
- Removed the last stale documentation reference to the retired local issue
  tracker

## [1.3.0] - 2026-07-30

### Added

- `bbu review-change` and the uncached MCP `review_change` tool review branch,
  staged, or working-tree changes and return at most three typed,
  evidence-backed actions
- `/review-change` plugin command and `bbu doctor` activation diagnostics
- Fixed, explainable path roles for source, tests, docs, config, migrations,
  generated files, and other paths
- Change provenance with resolved revisions, selected Git layers, observation
  time, parameters, and explicit cache status

### Changed

- Temporal coupling exposes shared and per-file revision counts plus the 95%
  Wilson lower bound; repeated evidence now ranks ahead of perfect ratios from
  tiny samples
- Review and ambient hook actions require at least two shared revisions by
  default
- The coupling cache is keyed to `HEAD` as well as its TTL
- The plugin hook parses its JSON payload in Python and no longer requires
  `jq`
- MCP is capped to the compatible major range `>=1.27,<2`

## [1.2.0] - 2026-07-07

### Added

- Function-level temporal coupling in X-Ray output: same-file function pairs
  that change together (shared-commit ratio, Tornhill's formula), with a
  2-shared-commit noise floor and `--min-coupling` threshold — completes the
  faithful X-Ray feature set
- `xray_failed` flag on file forensics so JSON/MCP consumers can tell an X-Ray
  crash from a file that genuinely has no attributable functions (both leave
  `functions` empty)

### Fixed

- X-Ray no longer silently degrades on unexpected git failures: `_show` routes
  through the single `run_git` entry point and logs corruption/permission
  errors, while a path simply absent at a revision stays silent as before
- Coupling guard recovers from a corrupt or wrong-shape cache by rebuilding,
  instead of crashing on unparseable JSON or re-warning on every edit until the
  24h TTL; the CLI guard now logs when it skips so a silently-dead guard is
  diagnosable
- `FlakyStepStats` rejects impossible counts (0 ≤ flaky_count ≤ failures ≤
  total_attempts), keeping `flaky_rate` within [0, 1]
- Bug-fix prefix exclusion list in CLAUDE.md, ARCHITECTURE.md and VALIDATION.md
  corrected to match the code (the list also excludes `ci`/`build`/`refactor`)
- HTML treemap rendered blank when a path was both a file and a directory across
  history (duplicate Plotly node id blanks the whole treemap); node ids are now
  globally deduplicated
- `analyze-repo` no longer crashes on a malformed-but-valid-JSON notebook
  (cleared cell `source`, non-dict cell, non-dict top level); the indentation
  scorer validates notebook shape at the parse boundary and degrades to 0, like
  it already handles unparseable notebook JSON
- A file scored 0 complexity because of a generator marker in its header is now
  logged at INFO, so the suppression is discoverable with `-v` instead of the
  file silently dropping off the hotspot ranking

### Changed

- Hotspot complexity now reflects code, not file size or generated content.
  Serialized-data, lockfile, and asset files
  (`.json`/`.jsonl`/`.csv`/`.tsv`/`.lock`/`.map`/`.svg`/`*.min.js|css`) score 0,
  so a giant JSON seed or lockfile can no longer top the ranking. Notebooks
  (`.ipynb`) are scored over their code cells only, ignoring the JSON envelope
  that previously inflated them. Files carrying a generator marker in their
  first 2KB (`DO NOT EDIT`, `@generated`, `code generated by`, `auto-generated`)
  score 0, catching generated code the extension filter cannot (Rails
  `schema.rb`, protoc output). Config/markup (`.yaml`/`.yml`/`.xml`) stays
  scored. (Validated across three real repos: a clean code repo's hotspot↔
  bug-fix Spearman of 0.93 held; a data-heavy repo's generated `schema.rb`, its
  former #1 hotspot, is now correctly dropped.)
- Bug-fix detection broadened with measured precision. Added the `fixing`
  inflection (the `-ing` form was a real miss) plus `correct`/`broke`/`crash`/
  `repair`/`fault`/`malfunction`/`stuck`/`hang`/`hung`. `fail`/`failure`/`error`/
  `problem` were evaluated against 2,503 real commits and rejected as
  high-false-positive (feature work like "add error handling"); a precision test
  pins the rejection. Lifted a data-heavy repo's detected fixes 128→140 with no
  precision loss on a clean repo.
- `feat:`-prefixed commits are now excluded from defect classification. The
  broadened vocabulary made feature commits mentioning a defect noun (`feat: add
  crash reporter`) count as fixes, inflating feature files' bug-fix density.
  `perf:` stays counted, since perf commits are often genuine defect repairs.

## [1.1.0] - 2026-06-12

### Added

- Function-level forensics (Tornhill X-Ray): per-function churn × complexity via
  `bbu xray FILE`, the `xray_file` MCP tool, and auto X-Ray of top hotspots in
  `analyze-repo` (`--xray-top`, default 5) — [docs/XRAY.md](docs/XRAY.md)
- `bbu validate`: split-history self-validation — Spearman correlation between
  hotspot rank and subsequent bug-fix density, plus top-decile share and
  coverage; results published in [docs/VALIDATION.md](docs/VALIDATION.md)
  (median rho 0.46 across six real repos)
- Self-hosted plugin marketplace (`/plugin marketplace add michael-denyer/black-box-unlock`)

### Fixed

- `analyze-repo` JSON output used Rich's console.print, which wraps at terminal
  width and corrupts JSON strings longer than ~80 chars (exposed by X-Ray's
  qualified function names)
- Coupling guard names files deterministically when ratios tie (path ascending)

### Changed

- CI hardening: all workflow actions SHA-pinned, Dependabot for actions, ruff
  pinned identically in pyproject and pre-commit, hatchling pinned exactly
- CI dogfood job: bbu analyzes its own repository on every push
- osv-scanner scans uv.lock on pull requests
- Tests run randomized (pytest-randomly), parallel (pytest-xdist -n 3), with
  30s timeouts (pytest-timeout)
- Pre-commit now lints markdown (markdownlint-cli2) and validates mermaid
  diagrams twice (maid syntax + mmdc renderer parity)
- YAML form issue templates; blank issues disabled
- Release workflow artifact actions bumped to current SHAs (Node 24 ready)

## [1.0.0] - 2026-06-12

### Added

- Bug-fix commit density per file
- Flaky CI step detection in analysis output
- `--repo` flag to analyze a repository other than the cwd
- `bbu-mcp` MCP server: six forensic tools as agent context
- Claude Code plugin: `/analyze`, `/hotspots`, git-forensics agent, ambient coupling guard hook
- PyPI publishing via trusted publishing with Sigstore attestations

### Fixed

- Version mismatch: `pyproject.toml` and `__init__.py` said 0.2.0 after the 0.3.0 release
- Missing git binary reports a clear error message instead of a raw traceback

### Changed

- Git history extraction is now native (`git log --numstat`) — the gmap Rust CLI is no longer required
- Hotspot score is now commits × indentation complexity (was commits × lines changed)
- Plugin restructured to spec (components at repo root, lean manifest)

## [0.3.0] - 2026-01-26

### Added

- CI/CD build failure tracking via GitHub Actions (BBU-b7oh)
  - Fetches workflow runs via `gh` CLI
  - Attributes failures to files changed in failing commits
  - Displays "Build Failures" column in HTML report
  - `--no-ci` flag to skip CI analysis when GitHub access unavailable
  - Graceful degradation when CI data unavailable
- Cytoscape.js network graph for temporal coupling visualization (BBU-ex2p)
  - Nodes colored by directory to reveal cross-module coupling
  - Red edges highlight hidden dependencies between modules
  - Interactive pan/zoom with force-directed layout
- Loguru logging with `--verbose` flag for debug output

## [0.2.0] - 2026-01-25

### Added

- Interactive Plotly treemap visualization for file hotspots (BBU-6335)
- Tabbed HTML report with Table, Hotspots, and Coupling views
- Collapsible help section explaining metrics (hotspot score, ownership risk, coupling)
- HTML report generator with severity-based coloring
- File churn extraction from git history using gmap (BBU-8b03)
- Temporal coupling detection from git commits (BBU-f3v2)
- File ownership spread calculation (BBU-k4e2)
- Core data models: `FileChurn`, `TemporalCoupling`, `FileOwnership`
- Custom exceptions: `NotAGitRepoError`, `GitToolNotFoundError`
- Integration tests for git churn extraction
