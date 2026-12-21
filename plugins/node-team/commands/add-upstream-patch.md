---
description: Create a new carry patch for the upstream kueue submodule in openshift/kueue-operator
argument-hint: "<description-of-change>"
---

## Name
node-team:add-upstream-patch

## Synopsis
```text
/node-team:add-upstream-patch <description-of-change>
```

## Description

Creates a new carry patch for the `upstream/kueue` submodule in the
`openshift/kueue-operator` repository. Guides you through the full patching
workflow: applying existing patches, making changes in `src/`, generating a
new `.patch` file, verifying that all patches apply cleanly together, updating
the patch README, and committing the result.

This command is for changes that must be carried downstream on top of the
upstream kueue source. The generated patch file is applied alphabetically
alongside any existing patches whenever `apply_patches` runs.

## Implementation

### 1. Ensure the kueue-operator repo is cloned

Check whether `openshift/kueue-operator` is already cloned in the current
directory or a parent. If not, clone it and check out the target branch:

```bash
git clone https://github.com/openshift/kueue-operator.git
cd kueue-operator
```

If the user has an active worktree or branch context, use that branch.
Otherwise, ask which release branch to target (e.g., `release-4.19`).

### 2. Navigate to the upstream kueue submodule

```bash
cd upstream/kueue/
```

Confirm that `utils.sh`, `src/`, and `patch/` exist in this directory. If
`src/` is empty, initialize the submodule:

```bash
git submodule update --init src
```

### 3. Apply existing patches

Source the utilities and apply all current patches so the working tree
reflects the full downstream state:

```bash
source utils.sh && apply_patches
```

This is critical: new patches must be generated on top of the already-patched
source, because patches apply alphabetically. If `apply_patches` fails at
this stage, stop and report the failure before proceeding.

### 4. Make the needed changes

Based on the `<description-of-change>` argument, analyze what changes are
needed in `src/` and implement them. The description may be a Jira ticket
reference, a prose description of the fix, or a specific code change request.

- Read the relevant source files in `src/` to understand the current state
- Make the minimal set of changes needed to achieve the described goal
- Keep changes focused and small; avoid unrelated modifications

### 5. Generate the patch file

Derive a descriptive kebab-case name from the change description. The name
should clearly indicate what the patch does (e.g.,
`fix-volume-mount-permissions.patch`, `add-openshift-rbac-rules.patch`).

```bash
cd src && git diff > ../patch/<descriptive_name>.patch
```

Verify the patch file is non-empty. If it is empty, the changes were not made
correctly; go back to step 4.

### 6. Verify all patches apply cleanly

Reset the source tree and re-apply all patches including the new one to
confirm nothing conflicts:

```bash
cd src && git checkout . && cd .. && source utils.sh && apply_patches
```

All patches, including the new one, must apply without errors or warnings. If
the new patch fails to apply, inspect the conflict, adjust the patch or its
name (to change alphabetical ordering if needed), and retry.

### 7. Update the patch README

Read `upstream/kueue/patch/README.md` to see the existing format. Add a new
section for the patch following the same pattern:

```markdown
## <descriptive_name>.patch

<One or two sentences describing what the patch does and why it is needed.>
```

Place the new section in alphabetical order relative to the existing patch
sections, matching the apply order.

### 8. Commit the changes

Stage only the patch file and the README update. Do **not** stage submodule
pointer changes or any modifications inside `src/`:

```bash
git add upstream/kueue/patch/<descriptive_name>.patch
git add upstream/kueue/patch/README.md
```

Commit with the `UPSTREAM: <carry>:` prefix and DCO sign-off:

```bash
git commit -s -m "UPSTREAM: <carry>: <short description of the patch>"
```

The commit message should concisely describe the change (e.g.,
`UPSTREAM: <carry>: fix volume mount permissions for OpenShift`).

### 9. Push to the fork

Push the branch to the user's fork of `openshift/kueue-operator`:

```bash
git push <fork-remote> HEAD
```

If no fork remote is configured, help the user set one up or use `gh` to
create a fork.

## Return Value

- Path to the generated `.patch` file
- Confirmation that all patches apply cleanly
- The commit hash and message
- Instructions for creating a PR if not already done

## Examples

1. **Fix a permissions issue**:
   ```text
   /node-team:add-upstream-patch "fix volume mount permissions for OpenShift SCCs"
   ```

2. **Add RBAC rules for OpenShift**:
   ```text
   /node-team:add-upstream-patch "add ClusterRole rules for OpenShift-specific APIs"
   ```

3. **Patch from a Jira ticket**:
   ```text
   /node-team:add-upstream-patch "OCPNODE-1234: handle missing node labels gracefully"
   ```

## Arguments

- `<description-of-change>`: A short description of the change to make, a
  Jira ticket reference, or a prose explanation of the fix. Required.

## Notes

- Patches apply in alphabetical order. The new patch is generated after
  applying all existing patches so it layers correctly on top.
- After an upstream kueue submodule sync (`git submodule update`), existing
  patches may need rebasing. Re-run `apply_patches` to identify conflicts and
  update the affected `.patch` files.
- Keep patches minimal and self-contained. Each patch should address one
  logical change.
- Use descriptive file names that make the patch's purpose obvious without
  reading its contents.
- Reference `upstream/kueue/patch/README.md` for descriptions of all existing
  patches and the rationale for each.
- Only the `.patch` file and `README.md` should be committed. Submodule
  pointer changes in `src/` must not be included; they would change the
  upstream base and break the patch workflow.
