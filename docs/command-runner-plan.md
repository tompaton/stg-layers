# Patch command runner

**Phases 1–7 complete for the agreed scope.**

The goal is to answer questions such as “Which patch first breaks the build?”
and “What did the tests report on this patch last time?” A patch represents
the repository state including that patch and every patch below it.

## Rules for every phase

- Require a clean index and working tree. Use `Git.has_local_changes()` on
  the live repository before moving the stack and immediately before each
  command. This includes non-ignored untracked files, consistent with the
  app's Unstaged group. Ignored build products are allowed.
- If the check fails or finds changes, explain why execution is blocked.
  Leave the stack and local changes alone. Browsing saved results and
  editing commands remain available.
- After any exit, including cancellation, check again before running another
  command or moving the stack. If the command left changes, stop there,
  preserve them and explain what needs attention. Keep the command's exit
  status separate from any problem restoring the stack.
- Never automatically stash, discard, stage or commit local changes.
  Stash management through the UI is a separate future feature.
- Run only on explicit user action, from the repository root. Opening a
  project, loading configuration and selecting a result never run commands.
  Prevent concurrent stack operations while a run is active.

## Phase 1 — One command on the current patch

- [x] Add a patch selection action and a shell command entry dialog. Explain the
      clean working tree requirement and handle an empty applied stack.
- [x] Run asynchronously without moving the stack. Stream stdout and stderr
      into a scrollable view and show elapsed time and exit status.
- [x] Support cancellation, stop child processes and refresh repository state.
- [x] Test clean, staged, unstaged, mixed, untracked and ignored file cases.
      Verify blocked commands never start, including after an external edit
      while the dialog is open.

**Checkpoint** — Run a passing command, a failing command and a long-running
command that is cancelled. Verify live output, responsive navigation and
preservation of files created by a command.

**Verification** — 43 focused tests passed on Linux, covering the shell runner,
workspace actions, operation menus and refresh behaviour. Real Git and StGit
fixtures exercised success, failure, live output, cancellation, changes made
while the dialog is open, empty stacks and files written by commands.
Ruff and ty passed. Windows process cancellation still needs platform testing.

**Try it** — Select the current patch and press **Space → x**. Run `git status`,
then `git rev-parse --verify refs/heads/nonexistent-example` for a failure.
Run `echo started && sleep 30` and press **Escape** while it runs. The dialog
keeps the latest 10,000 output lines until the next run or close.

## Phase 2 — One command on an applied patch or the stack base

- [x] Add a selection action. Record the original branch and stack position
      before popping newer patches. Verify the target before execution.
- [x] On success, restore the original position if safe. On failure or
      cancellation, stay at the target and offer explicit restoration.
- [x] Retain recovery information across restarts. Detect unexpected branch
      or stack changes and handle push/pop conflicts through the existing
      recovery UI. Recheck cleanliness before explicit restoration.

**Checkpoint** — In a disposable three-patch repository, run on the middle
patch. Verify success returns to the top, failure stays in the middle and
a command that writes files blocks restoration until the user resolves them.

- [x] Support the top history commit as a command target. Check its commit
      ID against the live stack base. Pop all applied patches if necessary
      and verify HEAD before execution. Support restoration from the base
      after restarting.

**Decisions** — Use **Space → x** on any applied patch or the top history
commit. Only pressing **Run** moves the stack. Use `stg goto` or `stg pop --all`
with a clean index and working tree, bypassing automatic stash handling.
Save the original branch, patch, target and a fingerprint of the ordered
patch names, commit IDs and hidden flags before moving. The recovery record
lives under `command-recovery` beside the application config, keyed by
repository root.

After a failure, cancellation or a run that leaves local changes, **Restore**
returns to the saved position when safe. **Keep position** discards only the
return point. Closing preserves the choice for the next dialog. A new run
that starts on the current patch leaves any previous recovery decision open.

**Verification** — 78 focused tests passed on Linux. A real three-patch
stack covered restoration after success, failure followed by restart,
cancellation, dirty files, and branch and stack changes. A simulated restore
conflict opened the existing recovery dialog. Ruff and ty passed.

## Phase 3 — Project command library

- [x] Remember commands entered through the UI in a project-specific TOML
      file separate from view settings. Support names, editing, deletion
      and ordering.
- [x] Document the format and handle invalid configuration without
      overwriting user edits.

**Checkpoint** — Save two commands, restart, edit one in TOML and confirm
the library is isolated from other projects.

**Decisions** — Open **Library** with **Ctrl+O**. Loading a command only
fills the input. Save completed runs automatically, deduplicating by exact
command text. Use a TOML file per repository root, shared across branches.
The [README](../README.md#command-library) documents the format and controls.

**Verification** — 70 focused tests passed on Linux. After restricting
command file permissions, 16 library and settings tests passed, including
a new permission check. Tests cover two repositories, restart, manual TOML
edits, invalid files, UI management and loading without execution. Ruff
and ty passed.

## Phase 4 — Persistent results

- [x] Store output, exit status, duration, timestamp, command text and patch
      commit ID per project, branch, patch and command. Evaluate SQLite.
- [x] Keep previous output readable when command text or commit ID changes.
      Mark it stale and support forced reruns and clearing results.
- [x] Explain that changes outside Git, such as installed dependencies,
      can affect results without invalidating the cache.

**Checkpoint** — Edit a middle patch and verify that its results and those
above it become stale. Browse old output without moving the stack.

**Decisions** — Use one SQLite file per repository root. Keep the latest
result per branch, patch name (or stack base) and exact command text.
Store the commit checked out for execution, before restoring the stack.
Use **Ctrl+R** for [saved results](../README.md#saved-results), including
commands removed from the library. Loading a library entry also recalls
its output. Keep the live display at 10,000 lines and load the full output
on demand in the results browser.

**Verification** — 68 focused tests passed on Linux. A real three-patch
stack confirmed that editing the middle patch invalidates its result and
the top result while the lower result stays current. Other tests cover
restart, browsing with local edits, reruns, cancellation, output beyond
10,000 lines, clearing results and database errors. Ruff and ty passed.

## Phase 5 — Results matrix

- [x] Show patches as rows and commands as columns. Distinguish missing,
      queued, running, passed, failed, cancelled and stale results.
- [x] Show the selected cell's output and run details. Support keyboard
      navigation and explicit execution of one cell.

**Checkpoint** — Navigate a sparse matrix, inspect cached output with a
dirty working tree and rerun a cell once the tree is clean.

**Decisions** — **Backslash → x** opens the [results matrix](../README.md#results-matrix).
Show the stack base and all patches in the configured order, with library
commands as columns. Fetch summaries in one branch query and load selected
output on demand. Unapplied and hidden rows are for browsing only. **Enter**
runs one cell using the same stack checks, shell execution, capture and
recovery as the single-command dialog. **Ctrl+O** manages columns through
the command library.

**Verification** — 79 focused tests passed on Linux, including browsing stale
output with local changes, a blocked run followed by a clean rerun, failure
and restoration, cancelling on the base, creating a first command, and
rejecting a command changed externally. Checked the terminal layout at
85×24 and 64×18. Ruff and ty passed.

## Phase 6 — Batch execution

- [x] Build an execution plan for a row, column or selected range. Visit
      patches oldest first and run all selected commands at each position.
- [x] Show progress, support cancellation and stop at the first failure by
      default. Restore the starting position after a successful batch.
- [x] Offer skipping current passes and continuing after clean failures.
      Always stop if a command leaves local changes.

**Checkpoint** — Run two commands across three patches. Verify execution
order, partial results, stopping position and successful restoration.

**Decisions** — Open [batch options](../README.md#run-a-batch) with **b**.
Use **Space** and the arrow keys to mark a rectangle. Run commands in
library order at each position. Columns and whole-stack runs include the
base on request. Skip only current passes when requested. A completed
batch restores the original position, including when clean failures were
allowed. Store the next destination before each move so recovery can
recognise either side of an interrupted transition.

**Verification** — 78 focused tests and two additional interruption tests
passed on Linux. The three-patch exercise verified command and navigation
order, results after stopping, cancellation, dirty-tree handling, optional
continuation and restoration. Ruff and ty passed.

## Phase 7 — Command customisation

- [x] Support configurable success codes, such as treating grep's exit
      code 1 as an acceptable empty result, and custom cell summaries.

The library editor and TOML support `success_codes` and `summary`. The
matrix applies the current settings to saved results. For example,
`git grep -n TODO -- src` with codes `0, 1` and summary `{lines} TODO lines`
counts matching lines and reports zero when grep finds no matches.

Plugin support, patch and parent environment variables, selection menu
integration and execution without stack movement are deferred until a
specific use case calls for them.

**Verification** — 92 focused tests passed on Linux. A three-patch stack
confirmed that an accepted grep exit code of 1 restores the stack, displays
a zero count and allows the next batch command to run. Tests also covered
library edits, invalid settings and recalculating summaries from stored
output. Ruff and ty passed.
