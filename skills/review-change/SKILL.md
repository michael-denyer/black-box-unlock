---
name: review-change
description: Review the current branch, index, or working tree with calibrated repository evidence from bbu. Use before opening a PR or when the user asks what to check in a change.
---

Review the change that is about to ship:

1. Run `bbu review-change --base origin/main`, or call the `review_change` MCP
   tool with `mode="base"` and `base_ref="origin/main"` when the
   `black-box-unlock` server is connected. The tool's default mode is
   `working_tree`, which skips branch commits.
   - If `origin/main` is not the intended upstream, use the base named by the
     user.
   - For index-only review, run `bbu review-change --staged`.
   - For unstaged and untracked work only, run `bbu review-change
     --working-tree`.
   - Use `--profile NAME` when `.bbu.toml` defines a profile for this review
     (call the `doctor` MCP tool or `bbu doctor` to discover profiles and
     default settings).
   - Use `--include-ci` only when failed GitHub workflow evidence is useful.
   - For CI or script gates, pass `--fail-on actionable` (or specific action
     kinds) to exit `3` when matching actions fire without colliding with
     usage errors (exit `2`) or runtime/config errors (exit `1`).
2. When `kind` is `"no_changes"`, report that no paths matched the selector and
   repeat any `warnings`. Otherwise report the returned `actions` in order.
   Preserve the exact paths, raw revision counts, directional coupling rate,
   `rate_lower_bound` (the 95% lower bound of the edited file's directional
   rate), and any `recent_shared_commits` SHAs (inspect with `git show <sha>`
   when deciding whether a coupled partner needs the same edit) or
   `related_test_paths` on `add_or_update_tests`.
3. Treat an empty action list as a valid clean result. Do not invent extra
   recommendations or turn the evidence into a composite risk score. If
   `omitted_actions` is non-zero, say how many candidates the cap dropped.
4. Mention whether CI was disabled, available, partial, or unavailable. When an
   `inspect_ci_failures` action is present, link the returned run and say that
   its changed paths are implicated, not proven causal.
5. Repeat any `warnings` the result carries, such as a shallow clone.

The command applies the selected profile, project path-role rules, support
floor, deterministic ordering, and three-action cap. History before a rename
counts toward the current path.
