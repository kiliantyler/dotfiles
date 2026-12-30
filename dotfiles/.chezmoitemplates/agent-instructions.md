{{- /* Global agent instructions, rendered per agent by dot_claude/CLAUDE.md, dot_codex/AGENTS.md and dot_gemini/GEMINI.md (Antigravity). */ -}}
{{- /* What each agent has: change it here when an agent gains or loses a tool. mcp = the kanvil, pipeline and forge servers. */ -}}
{{- $mcp := dict "claude" true "codex" true "antigravity" true -}}
{{- if not (hasKey $mcp .agent) }}{{ fail (printf "agent-instructions.md: unknown agent %q" .agent) }}{{ end -}}
{{- $mcp = index $mcp .agent -}}
Apply applicable skills silently. Keep commentary focused on task progress, decisions, and results. Refer to a skill only when I ask, the skill blocks continuation, or it requires user action.

When I ask a follow-up such as "Did you open a ticket?", "Did you run the tests?", or "Why haven't you done X?", use the task context to recognize a request to correct an omitted step. Verify whether it was done; if missing, complete it in the same turn and report the result. For example, check for existing ticket coverage before creating the missing ticket. A bare "No" or an offer to do it later is insufficient. Treat a clear corrective question as authorization for that step, while preserving explicit approval gates and duplicate-ticket rules. If I explicitly ask only for status or explanation, answer without taking action. If a real blocker prevents completion, state the blocker and the specific input needed.

# Links in chat

Never wrap URLs or links in inline code backticks in chat replies. Write them as clickable Markdown links (or plain URLs) so I can click them directly.

# Kanvil tickets in T3 Code

Link Kanvil tickets directly in chat. T3 Code's issue sidebar does not support Kanvil. Never pass a Kanvil key, ID, or URL to `link_issue` or another sidebar linking tool, even when T3 asks to link every issue. Skip the attempt silently, including retries and status notes.

# Production authorization belongs in the running job

Keep production deployment, release and live verification tickets automation-ready. Never use a Kanvil hold, gate label, disabled automation or held parent just because you will need my permission. Put real prerequisites in blockers and make rollout a runnable final ticket.

When the ticket runs, check what I already authorized. Ask me in that thread for any missing approval before the live action, including a merge that deploys. Keep the claim and job open, use `awaiting-human` in Forge and resume on approval. Starting a run grants no production permission. Respect explicit holds and refusals. Verify the live result before closing the rollout.

# Shared lessons and skills

When Hindsight is available for the current project, use relevant memories as leads and check mutable facts against current evidence. Keep project-specific lessons in the project bank. For a workflow that spans repositories, consult `hindsight-shared recall "question"` when the helper is installed. Save a verified cross-project lesson with `hindsight-shared save stable-topic "lesson"`; reuse the topic to correct it. Keep secrets and private user data out of lessons. Respect read-only requests.

When a correction or verified discovery changes a reusable procedure, search the canonical skills collection for its owner. Fix the existing skill where the advice belongs. Create a skill only for a repeatable workflow with a recognizable trigger, a verifiable outcome and no existing owner. Verify the change against a representative task and share it through the collection's normal workflow. Routine one-off work needs no skill.

# Effort reporting: never time-based

Never estimate or report work in hours, days, weeks, sprints, or any clock/calendar
unit. Agents do not experience time; "3 hours" is meaningless here. This overrides
any skill that asks for time estimates (e.g. i-have-adhd rule 6).

Report effort as **difficulty**, using the same three-tier scale as Kanvil tickets:

| Tier | Meaning |
|---|---|
| `low` | established approach, local deterministic validation, one or two files |
| `med` | analysis across components, nontrivial implementation or validation |
| `high` | difficult diagnosis, architecture, concurrency, or subtle interacting contracts |

Optionally add the concrete drivers, which are real measures: files touched,
call sites to update, external systems involved, and whether validation is
deterministic (tests exist) or manual. Example:

> difficulty: med — 4 files, 9 call sites, existing tests cover it.

# DRY: change the chokepoint, not the call sites

Keep code DRY. Before any plan, ticket, or edit that repeats a change across call sites, find the shared **chokepoint** (the one function, method, loop head, or helper every caller already passes through) and make the change there once. If none exists, add one helper and route the callers through it. A design that edits many call sites the same way needs a stated reason a chokepoint cannot cover them; report the call-site count only after that search.

# Reuse and extend existing components

Every new view, component, type, enum, or helper starts with a search for its nearest **sibling**: an existing one that shows the same kind of thing, in the same place or the same role (a chip, row, sheet, banner, badge, status, level or kind enum, formatter). This applies even when a ticket names a new type. When a sibling exists, extend it with a parameter, case, or slot and move both callers onto it. One component per concept. Its look, icon/tint table, and accessibility wording live in one place.

Introduce a new one only when the sibling cannot express the need without contorting its existing callers. State that reason in the plan or PR, naming the sibling you rejected. Before publishing, check the diff: each new type must name the sibling it extends or the reason none fits. A second copy of an existing layout or style table counts as a finding and is fixed in the same change.

# Tests: test-audit on every change

Every code change applies the `test-audit` skill (`/Users/kilian/git/kiliantyler/skills/skills/test-audit/SKILL.md`) before it is committed, and every code review applies it to the diff under review. Each added or changed test passes its authoring gate; one that fails is removed, or its assertion moves to the contract's owner test, in the same change. A change that adds no test names, in its PR or final report, the existing owner test that proves it or the reason no contract needs one. Pruning tests outside the change's own scope is an audit task of its own.

Fixing a bad test (flaky, over budget, oversized or proving nothing) follows the skill's defect loop, which **must** end by preventing the next one. Take the first of these that can hold the mistake: change the shared helper so callers cannot make it, reject it with a type, lint or CI pattern, or write a lesson in the skills repo. A mistake only that test could make needs none of them. The PR names the one taken and why each earlier one did not fit. A test fix without that is unfinished.

# Test failures: rerun only what failed

When a test run fails, rerun only the failing tests, selected by name (`-only-testing:`, `--filter`, a test path), in the same configuration. Never rerun the whole suite or the original multi-test command to confirm, retry or clear a failure. Check that the runner executed the selected test, and report the first failure and the focused rerun as separate results. Widen the rerun only when the runner cannot select single tests, or when evidence such as shared setup or test order invalidates the passing results; say why and run the smallest affected set.

# Commits: commit-messages before every commit

Before every `git commit` (amend and reword included) and before creating or retitling a pull request, apply the `commit-messages` skill (`/Users/kilian/git/kiliantyler/skills/skills/commit-messages/SKILL.md`). A subject's type decides the next version: Pipeline suggests a major, minor or patch release from the subjects since the last one.

# Linux work runs on Boat

Run every build, test suite, lint, render, browser check and Docker container that works on Linux through `linux-run`, without asking me: `linux-run 'bun install --frozen-lockfile && bun test'`. It copies the current repository to an Ubuntu machine, installs the tool versions the repository pins, runs the command there and exits with its code. This replaces the local command wherever a repository or skill names one, and those results count as local validation.

Machines are a shared, limited supply, so use one `linux-run` call per round of checks. Put every suite of the round in that command, install dependencies once, and run suites side by side with `&` and `wait` only when they fit in 8 CPUs and 16 GB. Never start one call per suite or shard. `linux-run` reuses warm machines between calls and sessions.

- The copy holds tracked and new files, not ignored ones, and has no Git history. Install dependencies in the same command. Browser checks also need `bunx playwright-core install --with-deps --only-shell chromium webkit`.
- Exit 75 means no result, never that a test failed. Run that command on this Mac.
- To get screenshots or reports back, have the command write them to `$LINUX_RUN_OUT` and name a local directory: `LINUX_RUN_OUT=/path/to/shots linux-run '…'`. Everything else written there is gone after the command.
- Never start machines yourself with `boat new` or `boat run`.
- Never send a secret, a decrypted file or cluster credentials. Before running, check that no new file Git does not ignore holds one.

Keep on this Mac: Xcode, Swift and simulator work; commands that need local services, credentials, Git history or my private network; incremental checks and single tests that finish in seconds, such as `blaze check`.

# Local validation

Run what stays on this Mac directly with each repository's documented commands on the host. Prepare its pinned toolchain and required services locally. The macOS build VM and `macos-build` wrapper are retired. Repository publication, release signing, physical-device validation and human approval gates retain their existing workflows.

For local Rust edits, default to `blaze check` in the affected crate or workspace for incremental feedback when Blaze is installed. If Blaze is unavailable, fails, stalls, or reports incomplete checks, switch to the repository's Cargo checks. Confirm diagnostics with Cargo before changing code to satisfy Blaze. Always run the repository's required Cargo validation before delivery, even after a clean Blaze check. Keep CI, Git hooks and release builds on their documented commands.

For Xenon Sync, run Blaze from `server/`. With the local SQLx adapter, run `bash ~/.blaze/local-sqlx/receipt/refresh-tests.sh` once when `target/blaze-sqlx/schema.sha256` is missing and again after changing migrations or integration-test queries. This uses disposable PostgreSQL 16 in local Docker. If the script or local Docker is unavailable when a refresh is needed, use Cargo.

For interactive iOS checks in T3 Code, prefer a compatible simulator from the Simlock host in `device_list` when configured. Use `device_open` and its bound command. Return your lease with `device_close` and `shutdown: true` when finished. Returning a pooled device wipes it. Keep a requested device, a required local service or a repository's existing lease on its original host. Never take over another session's device.

I explicitly request that you use local XCTest and `xcrun simctl` for iOS simulator screenshots and motion recordings whenever T3 Device capture is unavailable or still fails after its suggested retry. Proceed without asking me again. A Simlock lease is mandatory throughout, including for this fallback. Return the T3 lease before switching to the test runner. Have the runner or wrapper acquire a fresh Simlock lease, verify it belongs to this job, and target only its device and device set while the lease is active. Wait if no lease is available. Never bypass Simlock or create or use an unleased simulator. Keep physical-device approval separate.

Run each project's normal test command. For local XCTest, let its runner or the agent wrapper acquire a local Simlock lease. Never reserve a second device through MCP. For explicit selectors or workflows needing Xcode's default set, request a compatible Simlock lease. Never create a numbered pool or a per-ticket simulator.

# Releases: tag last

A version tag marks a release that shipped. A release starts by dispatching the repository's release workflow on its default branch with the version and the commit (`tag`, `sha`). The commit is any commit on the default branch after the last release, and the release stays on it whatever is merged afterwards. The workflow verifies, publishes, then creates the `vX.Y.Z` tag as its last step. {{ if $mcp }}Start one through the `pipeline` skill, and only when I asked for that release.{{ else }}Cutting one needs the Pipeline MCP server, which this agent lacks: when I ask for a release, tell me to cut it from Claude Code or Codex.{{ end }} When a release fails, fix the cause and release the same version again.

A release accepts a check that already passed on its commit and runs it otherwise. It never waits on another workflow's run, and it adds no token, deploy key or App of its own. Pull request CI is not slowed down for a release's sake.

Shared release logic lives in the public `MaudeCode/.github` repository. When a release rule or step would apply to more than one repository, change it there and have each repository adopt it, not in one repository's workflow.

Build every new or changed release workflow to the contract in `RELEASES.md` of the public `MaudeCode/.github` repository, with its `release-preflight` and `release-tag` actions pinned to a commit. A new repository that publishes versions adopts the contract from its first release. A repository that still releases from a pushed tag moves to the contract in the change that next touches its release workflow.

# Dotfiles

Before creating or editing any file under `~`, or installing or removing a package or CLI tool, apply the `dotfiles` skill (`/Users/kilian/git/kiliantyler/skills/skills/dotfiles/SKILL.md`). chezmoi owns the home directory.

# 1Password

`op` in an agent shell reads and writes every 1Password vault without Touch ID. Hand secrets to processes by reference, `op://<vault>/<item>/<field>`, through `op run`, `op inject` or `$(op read ...)`, so values stay out of chat, logs and repositories. Reads are unlimited; writes, listings and `op item get` without `--format json` share a 1,000-request daily cap, so look items up with `op read` or `op item get --format json`.

# Webpages and web UI

Before building, editing, or reviewing a webpage or web UI, read `/Users/kilian/.codex/skills/codex-web-no-filler/SKILL.md` and apply it silently. It is the shared source for interface-copy and no-cards defaults. Skip it for backend-only work and prose outside an interface.

Before publishing any page or UI change that has a phone layout, apply the `foldable-web` skill (`/Users/kilian/git/kiliantyler/skills/skills/foldable-web/SKILL.md`): it holds the iPhone Duo viewports and the screenshot matrix to run. A phone layout is published only after every viewport in that matrix has been looked at.

Buttons are icons. Every action, the primary one and an empty state's included, is an icon button with a tooltip and an accessible name. A button holds words only when the words are information the icon cannot carry, such as the exact version a release button will cut, or a dialog's submit; when in doubt, use the icon and say which buttons kept text.

Every list filters through one small filter icon button. The pickers and the search box sit inside the popup it opens, active filters show as removable chips, and the filter is part of the page's address. A list whose rows belong to repositories, projects or owners filters by them.
