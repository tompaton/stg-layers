# Stacked Git Layers

A Textual browser for Stacked Git repositories, with a patch tree and a read-only diff
preview. Stage, unstage, discard, and move files, hunks, or selected lines between layers.

![Screenshot: Stacked Git Layers with app.py selected in the patch tree on the left and its additions and deletions shown in the diff on the right](docs/stg-layers.png)

## Requirements

- Python 3.14 or newer
- Git
- [Stacked Git](https://stacked-git.github.io) (`stg`)

## Install and run

Install Stacked Git and run `stg init` in your repository.

Install stg-layers from PyPI with `uv`:

```console
uv tool install stg-layers
cd /path/to/your-git-repository
stg-layers
```

## Tree layout

The tree root shows the repository directory and branch. The title bar shows the
remote URL, preferring `origin`.

| Item | Display and scope |
| --- | --- |
| Change group | All staged or unstaged files, including files in collapsed directories. Non-ignored untracked files appear as unstaged additions. |
| Patch | Expands into directories, files, and hunks. Labels show `[status patch-id] title`. |
| History | Shows up to 50 Git commits beneath the patch stack, with abbreviated IDs, Git ref labels, and subjects. |
| Stashed changes | Lists Git stashes newest first, including the stash reference and message. |
| Directory | Contains all descendant files. Directory chains without intermediate files are combined, e.g. `src/stg_layers`. |
| File | Shows its status and insertion/deletion counts, e.g. `app.py [modified] +12-3`. File operations include all its hunks. |
| Hunk | One text hunk. Hunk operations preserve the other hunks in the file. |

History appears above the stack in oldest-first order and below it in
newest-first order. **Stashed changes** appears at the bottom of the tree
when there are stashes. Both sections start collapsed. Selecting or expanding
a commit or stash loads its diff, files and hunks. These files are read-only
and excluded from search and File View.

The working change sections, patch stack, patches, and directories start
expanded. File hunks start collapsed.
Patch status markers are:

| Marker | Meaning |
| --- | --- |
| `>` | Current patch |
| `+` | Applied patch |
| `-` | Unapplied patch |
| `~` | Hidden patch |

## Keyboard commands

### General and tree navigation

| Key | Focus / selected item | Action |
| --- | --- | --- |
| **Backslash** | Either pane | Open the Workspace menu for repository-wide commands. |
| **Space** | Either pane | Open the Selection menu for the current item type. Greyed-out commands are unavailable in the item's current state. |
| **/** | Either pane | Open [Search](#search) in the status area. |
| **t** | Either pane | Hide the tree to give the preview the full width, or show the tree again. |
| **Tab / Shift+Tab** | Either pane | Move focus between the tree and preview, showing the tree if hidden. |
| **Up / Down** | Tree | Select the previous / next visible node and update the preview. |
| **Right** | Expandable tree node | Expand it, or move to its first child if already expanded. |
| **Right** | Hunk | Focus the diff preview. |
| **Left** | Tree | Collapse the node, or move to its parent. |

Press a menu letter or use **Up / Down** and **Enter**. Press **Escape** to
close the menu. Keys written as **Space → m** are
pressed in sequence.

With the tree hidden, you can switch between Patch Preview and File View,
navigate within a patch and search across patches at full width. The tree
returns when you navigate to a different patch outside search, create a
patch or refresh manually. Automatic refresh also restores the tree when
it detects repository changes.

### Workspace menu

| After Backslash | Action |
| --- | --- |
| **r** | Refresh repository state. |
| **n** | Edit the new patch message and choose which changes to include. |
| **s** | [Stash changes](#stash-changes)… |
| **c** | Review the empty applied and unapplied patches before confirming `stg clean`. |
| **b** | Rebase the stack onto its configured upstream. **Fetch first** runs `git fetch`. **Detect merged patches** passes `-m` to StGit. Both options start checked. |
| **x** | Run commands and review saved output in the [results matrix](#results-matrix). |
| **/** | Open [Search](#search) in the originating pane. |
| **t** | Hide or show the tree. |
| **v** | Open [View Settings](#view-settings). |
| **q** | Quit. |

The new patch editor includes staged changes by default when available.
Unstaged changes are selected by default only when there are no staged changes.
Leave both unchecked to create an empty patch.

### Stash changes

Press **Backslash → s** to save local changes before running a command.
Optionally enter a message and choose **Stash**. By default Git saves staged,
unstaged and non-ignored untracked files. If there is nothing to save, Git
leaves the stash list unchanged.

- **Include untracked files** (`--include-untracked`) starts checked. Clear
  it to leave untracked files in place.
- **Keep staged changes in the index** (`--keep-index`) saves the staged
  changes in the stash and also leaves them staged.
- **Staged changes only** (`--staged`) leaves unstaged and untracked files
  in place. It disables the other two options.

Select a stash under **Stashed changes** and press **Space**.

| Key | Action |
| --- | --- |
| **a** | Apply the changes and keep the stash. |
| **p** | Pop the stash. Remove it only after applying the changes successfully. |
| **d** | Drop the stash without applying it. A dialog asks for confirmation. |
| **s** | Show the diff stat, including any saved untracked files. |

Apply and Pop use `--index` to restore the original staging. If Git cannot
apply the changes cleanly, the stash remains available. Check the working
tree for partial changes or conflicts before retrying. Stash actions affect
the entire entry. To move individual hunks or lines, apply the stash first.

### Run a shell command

Select an applied patch or the top commit in History and press **Space → x**.
The top commit is the stack base. Select it to test without any patches
applied, even when the stack is empty. The dialog shows the base commit ID.
This runs against the local base, which may differ from `origin/main`.

Enter a command such as `pytest -q` and press **Enter** or choose **Run**.
Commands run in the repository root in a non-interactive shell with your
usual permissions.

For an earlier patch or the stack base, **Run** saves your stack position
and pops the patches above the selection. A successful command returns to
the original patch if the working tree is clean and the branch and stack are
unchanged. A failed or cancelled command leaves the stack at the selected
position for inspection.

Choose **Restore** to return to the saved position, or **Keep position** to
forget it without moving the stack. Closing the dialog leaves the choice
available through **Space → x** on an applied patch or the stack base, even
after restarting the app. Resolve any local changes first. If the branch,
patch order or patch commits changed, the app blocks restoration. You can
still keep your current position.

The index and working tree must be clean, including untracked files.
Ignored files are allowed. The app checks before each run and leaves any
changes the command makes in place.

The dialog shows combined standard output and error as they arrive, keeping
the latest 10,000 lines. Scroll to review output. **Escape** cancels a running
command. Once it finishes, the dialog shows the exit status and elapsed time.
Run another command or press **Escape** to close and refresh the repository.

#### Saved results

Press **Ctrl+R** in the runner to see results for the selected patch or stack
base on the current branch. **Up / Down** previews each command's output,
exit status, duration, local start time and commit ID. **Tab** focuses the
output for scrolling. You can browse with local changes present. Viewing
results never moves the stack or runs a command.

- Press **Enter** or choose **Use command** to load the original command and
  output. **Run** always executes it again, even when the result is current.
- To clear the highlighted result, press **Delete** twice or choose
  **Clear result** and confirm. This leaves the command library unchanged.
- Press **Escape** to return to the runner.

The runner keeps the most recent run of each exact command, including
failures and cancellations. Editing the command text creates a separate
entry on the next run. **Stale** marks results whose commit ID has changed
or whose command text is no longer in the library. Editing a patch can
invalidate results on all patches above it. Changes outside Git, including
installed dependencies and ignored build products, can affect results
without marking them stale.

The full combined output is stored locally in an unencrypted SQLite file
under `command-results` beside `config.toml`, one file per repository root.
The runner shows the latest 10,000 lines. Use **Ctrl+R** for the full output.
Avoid commands that print secrets.

#### Command library

After a command finishes, the runner saves its text in the project's library,
including failed and cancelled commands. Running the same command again
keeps its name and position. **Commands are saved in plain text.** Use
environment variables for secrets.

Choose **Library** or press **Ctrl+O** in the runner. Select a command with
**Up / Down** and press **Enter** or choose **Use** to load it into the input.
The runner also displays any saved result for that command. Review or edit
the text, then press **Enter** to run it. Running a modified
command adds a separate entry. Choose **Edit** in the library to update an
existing entry instead.

Use **New**, **Edit** and **Delete** to manage entries. Use **Ctrl+Up / Down**
or the arrow buttons to change the order. **Escape** closes the library.

The library shows its TOML file path. Each repository root has its own file
in the `commands` directory beside `config.toml`, shared across branches.
The library and recovery files use the repository's absolute path with
slashes replaced by hyphens. For `/home/tom/dev/stg-layers`, the files are
`commands/home-tom-dev-stg-layers.toml` and
`command-recovery/home-tom-dev-stg-layers.toml`. Long or conflicting names
get a short hash suffix.

The library is created on the first save. For example, it might contain

```toml
[[commands]]
name = "Quick tests"
command = "pytest -q"

[[commands]]
name = "Type check"
command = "ty check"

[[commands]]
name = "TODOs"
command = "git grep -n TODO -- src"
success_codes = [0, 1]
summary = "{lines} TODO lines"
```

Each entry needs a unique, single-line command. The optional name defaults
to the command text. Reopen the library to see external edits. Editing,
deleting or reordering entries in the UI rewrites the TOML and removes
comments. If the file is invalid, the runner reports the problem and leaves
it untouched. You can still run commands.

**Success codes** defaults to `0`. Enter comma-separated codes from 0 to 255
in the editor or set `success_codes` in TOML. The example accepts both
matches (0) and no matches (1). These codes determine when to restore the
stack, when a batch stops on failure and which results count as current
passes. Cancellation always stops a batch.

**Cell summary** replaces **Pass** for successful runs. Use plain text or
combine any of these fields in `summary`.

| Field | Value |
| --- | --- |
| `{first}`, `{last}` | First or last non-blank output line |
| `{lines}` | Number of output lines, including blank lines |
| `{exit}` | Actual exit code |
| `{duration}` | Elapsed time, e.g. `1.2s` |

Output includes both standard output and errors. Use `{{` and `}}` for
literal braces. Empty summaries show **Pass**. The matrix truncates long
summaries to 24 columns. Editing either setting updates the interpretation
of saved results without running the command again.

### Results matrix

Press **Backslash → x** to compare saved command results across the stack.
Rows follow the tree's display order and include the stack base. Columns
follow the command library order. Press **Ctrl+O** to add, edit or reorder
commands. Selecting a command in the library focuses its column.

Use the **arrow keys** to select a cell. The lower pane shows the exact
command, commit, start time, duration, exit status and saved output where
available. **Tab** moves focus between the grid and the scrollable output.
You can browse with a dirty working tree, including results on unapplied
and hidden patches.

A dot means the command has no saved result. **Stale** means the saved
commit differs from the current one. Other cells show **Pass** or the configured summary, **Fail**
with the exit code, or **Cancelled**. Commands removed from the library
are still available through [saved results](#saved-results).

With the grid focused, press **Enter** to run just the selected cell.
The cell shows **Queued** while the app checks the repository and prepares
the stack, then **Running** while output streams below. The same
[execution and recovery rules](#run-a-shell-command) apply. Only applied
patches and the stack base can run commands. Commands and output are
saved locally in plain text.

**Escape** cancels a running command or closes the matrix when idle.
Press **r** to restore a saved stack position when offered.

#### Run a batch

In the matrix, press **b** to choose a batch. Review the run count, then
choose **Run batch** or press **Ctrl+Enter**.

| Scope | What runs |
| --- | --- |
| Row | Every library command on the selected patch or stack base. |
| Column | The selected command on each applied patch. |
| All | Every library command on each applied patch. |
| Marked rectangle | The commands and runnable positions inside the marked area. |

To mark a rectangle, press **Space** on one corner, move to the opposite
corner with the arrow keys and press **Enter**. **Escape** clears the mark.
Unapplied and hidden patches are excluded. For a column or the whole stack,
check **Include stack base** to run there first. If no patches are applied,
the base is the only runnable position.

Batches visit patches oldest first regardless of display order. At each
position they run commands in library order, saving each result as it
finishes. **Skip current passes** skips only successful results for the
same command text and commit. Failed, cancelled, stale and missing results
still run.

By default a failure stops the batch at that patch. **Continue after clean
failures** lets later commands run if the repository is still clean and
the stack is unchanged. Local edits or unexpected stack changes always
stop the batch. Press **Escape** to cancel. Unrun cells keep their previous
results. A completed batch returns to its starting position when safe.
After a stop, press **r** to restore the saved position when offered.

### Selection menu

The menu shows commands relevant to the selection and greys out commands
blocked by its current state. In the tree, commands act on the selected item.
In Patch Preview, **Space → m** lets you choose a destination for selected lines.
**Space → o** moves lines toward older patches and **Space → n** toward newer ones.
**Space → d** opens the
applicable Delete or Discard confirmation. In File View, **Space → f**
returns to Patch Preview.

**Space → s** opens a scrollable diff stat for the selected Staged or Unstaged
group, patch, History commit, stash, directory, file or hunk. In File View it covers
the selected layer. Press **Enter** or **Esc** to close it.

Patch operations use the Selection menu. Shortcuts that open a dialog and
direct controls such as **Ctrl+Up / Ctrl+Down**, **Enter**, and **Delete**
remain available. The footer displays the menu prefixes, Search, and the
available line shortcuts in Patch Preview.

### Stage, unstage, and discard

These commands apply when the **tree** is focused.

| Key | Selected item | Action |
| --- | --- | --- |
| **Enter** | Unstaged/Staged group, directory, file, or hunk | Stage/Unstage the selection. |
| **Space → m** | Staged or Unstaged group, file, or hunk | Move the selection from Unstaged, Staged, or a patch to Unstaged, Staged, or another patch. Selecting a group moves all its files. Select **Move** to confirm or **Cancel** to leave changes in place. |
| **Delete** | Unstaged group, directory, file, or hunk | Confirm, then discard the selection. Tracked files are restored from the index; untracked files are removed. Staged changes are preserved. **Discard cannot be undone.** |

After Enter on a file or hunk, selection advances within the source group.
On a group or directory, selection stays with that source group or directory.
Empty groups are left unchanged. Staging and unstaging leave working-tree contents
unchanged.

### Move changes and reorder patches

**Ctrl+Up / Ctrl+Down** move in the displayed direction. This table describes the
**default tree order**. The two keys swap roles in **Oldest first** order.

| Selected item | Ctrl+Up — toward newer layers | Ctrl+Down — toward older layers |
| --- | --- | --- |
| Unstaged group, directory, file, or hunk | No move: already at the edge. | Stage the selection. |
| Staged group, directory, file, or hunk | Unstage the selection. | Move the selection into the current patch. |
| Current-patch directory, file, or hunk | Spill the selection into staged changes. | Move the selection into the adjacent older applied patch. |
| Other applied-patch directory, file, or hunk | Move the selection into the adjacent newer applied patch. | Move the selection into the adjacent older applied patch. |
| Unapplied or hidden patch contents | No move. | No move. |
| Patch node | Reorder one position toward newer patches. | Reorder one position toward older patches. |

Selection follows the moved item. Directory
and group operations include all contained files, including collapsed descendants.
These directional transfers and reordering stop at stack edges and do not cross
the applied/unapplied boundary. The **Space → m** target picker also supports
nonadjacent and unapplied targets.

Whole-file and directory spills require the selected paths to have no staged
changes; unstage those changes first. Hunk moves between the current patch and
staged changes preserve other staged and unstaged changes, including those in the
same file.

### Patch commands

These commands apply when the **tree** is focused.

| Key | Selected item | Action |
| --- | --- | --- |
| **Space → x** | Applied patch or top history commit | [Run a shell command](#run-a-shell-command) at this position. |
| **Space → e** | Patch | Open its message editor. Clear the name after `Patch:` to generate a name from the first line of the message. **Update** applies the edit. |
| **Space → p** | Unapplied patch | Push/apply the patch using `stg push`. Stacked Git may reorder patches as needed. |
| **Space → Shift+P** | Applied or current patch | Pop/unapply the patch using `stg pop`. |
| **Space → c** | Applied, current, or unapplied patch | Commit the patch into the stack's base using `stg commit`. Stacked Git rearranges the stack as needed. |
| **Space → u** | Newest History commit | Convert the newest commit beneath the stack into one applied patch using `stg uncommit --number 1`. |
| **Space → h** | Applied, current, or unapplied patch | Hide the patch, unapplying it first if necessary. |
| **Space → Shift+H** | Hidden patch | Unhide the patch, leaving it unapplied. |
| **Space → m** | Patch | The source patch is disabled and the previous patch is highlighted when available. Choose Staged or Unstaged to spill all patch changes, leaving the patch empty. Choose another patch to squash into it, keeping the target name. Edit the combined message and select **Update**. |
| **Delete** or **Space → d** | Patch | Open an **OK/Cancel** confirmation before deleting it. |

### Conflict recovery

If a stack operation fails (i.e. due to a merge conflict), a dialog is displayed:

| Button | Action |
| --- | --- |
| **Undo** | Restore the prior stack with `stg undo --hard` and retry restoring saved local changes. |
| **Refresh** | Check again after resolving the conflict in another terminal. |
| **Quit / q / Escape** | Quit to resolve the conflict outside the app. Any recovery stash is retained. |

Stack operations preserve staged, unstaged, and untracked changes. A recovery
stash is removed only after successful restoration; if a stash conflict is
resolved manually, the stash remains as a backup. Existing unresolved index
conflicts lock repository operations behind a **Refresh/Quit** dialog. While the
dialog is open, it checks every two seconds and marks resolved files with a green
tick. Select **Refresh** after resolving the conflicts to return to the stack.

### Patch preview

The gutter shows old-file and new-file line numbers from each hunk, in that
order. Additions only have a new number, and removals only have an old number.
Headers and wrapped continuations have blank gutters.

Use **s** and **d** directly or **Space → o** and **Space → n** in the menu. For patch
transfers, **s** moves toward older patches and **d** toward newer patches,
regardless of tree order. For unstaged lines, **s** stages and **d** is inactive.
Use **Delete** to discard selected lines.

| Key | Selected item | Action |
| --- | --- | --- |
| **f** | File or hunk | Open the File preview. |
| **n / p** | Any | Select the next / previous hunk in displayed tree order, including hunks in collapsed files. Focus stays in the preview. |
| **Enter** | Unstaged/Staged file or hunk | Stage or unstage the selection. Selecting a file stages or unstages all its hunks. |
| **Space → m** | Changes or patch | Choose a target for only the selected added/removed lines within one hunk. The source is excluded from the target list. |
| **Space → o** | Unstaged file or hunk | Stage only the selected added/removed lines, within a single hunk. |
| **Space → o** | Staged file or hunk | Move only the selected added/removed lines into the current patch, within a single hunk. Other staged and unstaged changes are preserved. |
| **Space → o** | Applied patch, file, or hunk | Move selected lines within one hunk to the adjacent older applied patch. |
| **Space → n** | Other applied patch, file, or hunk | Move selected lines within one hunk to the adjacent newer applied patch. |
| **Space → n** | Current patch, file, or hunk | Move selected lines within one hunk out of the current patch into staged changes, preserving other staged edits and working-tree contents. |
| **Space → n** | Staged file or hunk | Unstage only the selected added/removed lines, within a single hunk. |
| **Delete** | Unstaged/Staged changes or patch | Confirm, then discard only the selected added/removed lines within one hunk. Staged lines are removed from both the index and working tree; patch lines are removed from that patch. Other changes are preserved. **Discard cannot be undone.** |
| **Arrow keys** | Any | Move through the diff. |
| **Shift+Arrow keys** | Any | Select whole lines: Up/Left moves backward; Down/Right moves forward. Reversing direction shrinks the selection back to the current line. |
| **Page Up / Page Down** | Any | Scroll the preview. The mouse wheel also scrolls. |
| **Tab / Shift+Tab** | Any | Move focus back to the tree. |

The preview is read-only. Insertions, deletions, and hunk headers are highlighted.
Selecting a patch, History commit or stash shows its hash, author, date, and
full commit message above the diff.

Delete and discard confirmations include a diffstat summary of the selected
patch, files, hunk, or lines. Long summaries can be scrolled.

### File preview

With a file or hunk selected, press **f** from the tree or Patch preview to open
File view. It combines staged, unstaged, and applied patch changes to that repository
path. Each hunk is labeled with its source. Hunks are sorted by their new-file
start line, with ties ordered from the oldest patch through staged and unstaged
changes. Changes without hunks appear at the end.

![Screenshot: File view of diff_preview.py showing overlapping hunks from two named patches, with a separate line-number column for each layer](docs/stg-layers-file-view.png)

The File view gutter starts with the original file's line numbers, followed by
one column for each layer that changes the path, from oldest to newest. Each
hunk contributes numbers to its old and new columns using its own ranges. An
aligned row shows the numbers supplied by all its hunks, with other cells blank.
Box-drawing guides connect each hunk heading to its layer's column. File view
checks for overlap in a shared version of the file. Overlapping hunks share a
block when their matching lines establish a clear order. Each layer is labeled
once per block, above its original hunk headers. As you scroll within a block,
its change-group labels pin to the top of the preview. Hunks with ambiguous alignment
appear separately. When an aligned block shows the same line added and then
removed, File view shows it once in grey with a `~` prefix.

File view is read-only. Moving the tree selection to another file keeps it open.
The selected file's layer has a bold line-number column and bold added and
removed lines. Selecting a group, directory, patch, or hunk returns to the Patch
preview.

| Key | Action |
| --- | --- |
| **f** | Return to the Patch preview and select the hunk for the current line. |
| **n** | Select the file in the next newer layer. |
| **p** | Select the file in the next older layer. |
| **Arrow keys** | Move through the diff. |
| **Shift+Arrow keys** | Select whole lines. Up/Left moves backward and Down/Right moves forward. Reversing direction shrinks the selection back to the current line. |
| **Page Up / Page Down** | Scroll the preview. The mouse wheel also scrolls. |
| **Tab / Shift+Tab** | Move focus back to the tree. |

Opening File view from a tree hunk jumps to that hunk's first diff line.
Toggling between previews from a hunk keeps the current line when it can be
mapped.

Layer navigation stays in File view, skips layers filtered out of the tree,
and stops at either end.

### Search

Press **/** and type a case-insensitive search string. The starting pane
determines what is searched.

- **Tree** searches patch, directory, and file names in tree order. Include a
  slash to search repository-relative file paths, for example `src/app`.
- **Patch Preview and File View** search diff hunk text across files and patches,
  including staged and unstaged changes. File View searches applied patches.
  Each matching diff line is one result.

Search respects View Settings and includes items inside collapsed branches.
Moving to a match expands its branch as needed. Matching text is highlighted in
yellow, with a brighter highlight for the active match. In either preview,
search scrolls to give the match surrounding context when it falls outside the
middle third of the viewport.

The status area shows the current match and total. Search keeps the first 100
results and shows **100+** when there are more. Search starts at the next result
after the starting selection or diff line, wrapping to the first result as needed.

| Key | Action |
| --- | --- |
| **Up / Down** | Go to the previous or next match, wrapping at either end. |
| **Enter** | Close search and stay at the current match. |
| **Escape** | Close search and return to the starting location. |
| **Click the tree** | Cancel search and return to the starting location. |

## View Settings

Press **Backslash**, then **v** from either pane to open View Settings. Select **Apply** to use your
choices, or press **Escape** or select **Cancel** to keep the current settings.

| Setting | Default | Effect |
| --- | --- | --- |
| **Display order** | Newest first | Shows Unstaged changes → Staged changes → Patch stack, with patches newest to oldest. **Oldest first** reverses the section and patch order. |
| **Show Hidden patches** | On | Shows hidden patches in the tree. |
| **Show Unapplied patches** | On | Shows unapplied patches in the tree. |
| **Wrap lines in diff preview** | Off | Wraps long lines to fit the diff pane. |
| **Show diff preview line numbers** | On | Shows the old and new file line numbers in the diff gutter. |

When a filter omits patches, the end of the patch stack shows the count for that
status, for example, `2 Hidden patches not shown` or
`1 Unapplied patches not shown`. Filters stay active when you refresh.

View Settings are saved when you select **Apply** and restored when you relaunch
the app. They are shared across repositories and stored in `stg-layers/config.toml`
under your user config directory. On Linux, this is
`${XDG_CONFIG_HOME:-$HOME/.config}/stg-layers/config.toml`.

The app also remembers which tree nodes are expanded or collapsed when it
closes. This state is stored per repository and branch in `stg-layers/config-trees/`
and restored for matching nodes when you reopen the app.

## Automatic refresh

The repository is checked every two seconds for changes. Refresh keeps the
current selection and preview when possible. An open search updates its results
and stays on the current match. If that match disappears, search moves to the
next match, wrapping to the first when needed.

## Development

```console
uv sync --dev
uv run pytest
uv run ty check
uv run ruff check
```

Install the tool from a checkout with:

```console
uv tool install .
```
