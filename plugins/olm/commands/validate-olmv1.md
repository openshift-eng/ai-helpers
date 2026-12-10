---
description: Validate OLMv1 lifecycle support for an operator package on a live cluster
argument-hint: <package-name> [--phase install|upgrade|migration|cleanup|all] [--namespace <ns>] [--profile <dir>]
---

## Name
olm:validate-olmv1

## Synopsis
```
/olm:validate-olmv1 <package-name> [options]
```

## Description
The `olm:validate-olmv1` command runs the OLMv1 `ClusterExtension` lifecycle validation in
`plugins/olm/skills/validate-olmv1/` against the operator package you name and interprets the
results.

It installs, upgrades, migrates and uninstalls the operator on the cluster you are logged
into, then reports which OLMv1 behaviours passed, failed or could not be exercised. Use it to
decide whether an operator is OLMv1-ready, or to reproduce an OLMv1 lifecycle problem.

This command is **destructive**. It creates and deletes `ClusterExtension`s, operator CRDs,
operand CRs and the install namespace (depending on the scenario). Confirm with the user before
running it, and only run it against a disposable cluster.

## Implementation

1. **Load the skill**
   - Read `${CLAUDE_PLUGIN_ROOT}/skills/validate-olmv1/SKILL.md` in full.
   - Follow it for prerequisites, option semantics, profile hooks and result interpretation.

2. **Parse arguments**
   - `$1` is the operator package name (required), for example `openshift-cert-manager-operator`.
   - Pass through supported options: `--phase`, `--namespace`, `--name`, `--version`,
     `--from-version`, `--in-graph-version`, `--channel`, `--catalog`, `--profile`,
     `--custom-catalog`, `--include-hazard`, `--evidence-dir`, `-y`.
   - If the user has not chosen a phase, default to `all` but show them the phase list first.

3. **Confirm the target cluster**
   - Run `oc whoami --show-server` and `oc config current-context` and show the result.
   - State that the run is destructive and ask for explicit confirmation unless the user
     already passed `-y` / asked to skip confirmation.
   - If the operator is already installed, recommend `--phase cleanup` (passing the existing
     evidence directory) before a full run.

4. **Run the validation**
   - Execute the script directly, letting it prompt or passing `-y`:
     ```bash
     ${CLAUDE_PLUGIN_ROOT}/skills/validate-olmv1/validate-olmv1.sh --package "$PKG" [options]
     ```
   - Do not reimplement the script's steps. Long phases (install, upgrade, migration) can take
     minutes; do not interrupt them. If a phase is cut off by cluster expiry, rerun just that
     phase.

5. **Interpret the report**
   - Read `<evidence-dir>/report.md` and `<evidence-dir>/results.tsv`.
   - Treat `Installed=True` alone as insufficient: check `Progressing` reason/message for
     rejected changes.
   - `INFO`, `INCONCLUSIVE`, `SKIPPED` and `MANUAL` rows are not failures; explain what would be
     needed to exercise them.
   - For each `FAIL`, check `<evidence-dir>/diagnostics/<check>/` for the checks that capture
     snapshots before teardown (002, 003, 020, 025; failed extension and `ClusterObjectSet`
     YAML, events, operator pod logs from the install namespace). For other FAIL rows, gather
     diagnostics before cleanup. Explain the likely cause and whether it is an OLMv1 bug, a
     bundle problem or a test-environment issue.
   - Note whether the operator has a profile. Without one, operand behaviour is unverified;
     offer to create a profile (`skills/validate-olmv1/profile-example/`) for a stronger run.

6. **Summarize and recommend**
   - Produce a short summary: pass/fail counts, the blocked or inconclusive checks, and the
     highest-impact findings.
   - Recommend next steps: file an OCPBUGS/Jira issue with the evidence, adjust the bundle,
     rerun a specific phase, or run `--phase cleanup` with the same `--evidence-dir`.
   - Never modify the cluster to "fix" a failure unless the user asks; the value of the run is
     the observed state.

## Return Value
- **Format**: Markdown summary in the conversation plus the evidence directory path.
- **Success**: Per-check outcome table, notable findings and recommended next steps.
- **Partial**: Phases that were skipped, blocked or timed out, with the exact command to rerun
  them.
- **Error**: Preflight failure (API missing, operator already installed, missing tools) with
  the corrective action.

## Examples

1. **Full validation of a package**:
   ```
   /olm:validate-olmv1 openshift-cert-manager-operator
   ```

2. **Install/uninstall checks only, with an operand profile**:
   ```
   /olm:validate-olmv1 my-operator --phase install --namespace my-operators --profile ./my-profile
   ```

3. **Validate a migration from OLMv0**:
   ```
   /olm:validate-olmv1 my-operator --phase migration --channel stable-v1.4
   ```

## Arguments
- **$1** (package-name): operator package name as published in the catalog (required).
- **--phase** (optional): `preflight`, `catalog`, `install`, `console`, `upgrade`, `migration`,
  `cleanup` or `all` (default `all`).
- **--namespace** (optional): namespace used for install tests (default: the package name).
- **--profile** (optional): directory with `operand.yaml`, `verify.sh`, `cleanup.sh` for
  operator-specific operand checks.
- **--catalog** (optional): `ClusterCatalog` to read (default `openshift-redhat-operators`).
- **--include-hazard** (optional): also reproduce deleting the extension before operand CRs.

## Notes

- Requires `oc`, `jq` and `curl`, cluster-admin access, and OLMv1 (`ClusterExtension` API).
- The migration checks (023-026) build `migrate-operators-v0-to-v1` from
  [operator-framework/olm-0to1](https://github.com/operator-framework/olm-0to1) (HEAD of
  `main`); this needs `git`, a recent Go toolchain and `make`, otherwise those checks are
  `BLOCKED`.
- The console checks (011-013) are manual; the command installs the operator, prints the URLs
  and what to look for, then uninstalls it (or leaves it installed when run non-interactively).
- Evidence is kept under `./olmv1-evidence/<timestamp>/` unless `--evidence-dir` is passed.
