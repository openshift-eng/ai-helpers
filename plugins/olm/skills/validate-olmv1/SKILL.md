---
name: validate-olmv1
description: Run a destructive end-to-end OLMv1 (ClusterExtension) lifecycle validation against any operator package on a live OpenShift cluster - catalog discovery, install/uninstall ordering, namespace rules, upgrades and constraint policies, CRD upgrade safety, and manual OLMv0-to-OLMv1 migration - producing a per-check pass/fail report. Use when asked to test, reproduce or re-validate OLMv1 support for an operator, or to check ClusterExtension behaviour before declaring an operator OLMv1-ready.
---

# Validate OLMv1 Operator Lifecycle

`validate-olmv1.sh` exercises the OLMv1 lifecycle for an arbitrary operator package on the
cluster you are logged into and writes a pass/fail table to `<evidence-dir>/report.md`.

Nothing is hard-coded per operator. The script discovers the package version graph from
catalogd, and discovers the install namespace, owned CRDs and operator deployments from the
installed `ClusterExtension`/`ClusterObjectSet`. Behaviour that depends on the operator's own
API (creating an operand CR, checking that the operand still works) is supplied by an optional
[operator profile](#operator-profiles).

**Destructive:** the script installs and uninstalls the operator repeatedly, deletes the
`ClusterExtension`, its operator-created CRDs, and (depending on the scenario) the install
namespace. Use a disposable cluster.

## When to Use This Skill

Use this skill when the user wants to:

- Prove that an operator installs, upgrades and uninstalls correctly under OLMv1
- Reproduce OLMv1 lifecycle bugs (stuck finalizers, `ObjectCollision` on reinstall, namespace rules)
- Check `CatalogProvided` vs `SelfCertified` upgrade behaviour and `crdUpgradeSafety` enforcement
- Validate a manual OLMv0 → OLMv1 migration, including adoption of objects an OLMv0 install left behind
- Generate evidence (logs, results, report) for an OLMv1 support decision

Do **not** use it for day-2 operator management on a shared cluster (`/olm:install`,
`/olm:upgrade`, `/olm:status` are the right tools there).

## Prerequisites

- OCP with OLMv1 enabled (`ClusterExtension` API served; OCP >= 4.18).
- `kube:admin` or equivalent. `TechPreviewNoUpgrade` is only needed for the console checks
  (011-013).
- `oc`, `jq`, `curl`.
- A cluster **without** the operator installed. Preflight refuses otherwise; run
  `--phase cleanup` first.
- For `--phase migration`: an operator that is also published for OLMv0 in the configured
  `CatalogSource`.
- For the migration CLI checks (023-026): `git`, a recent Go toolchain and `make`. The skill
  builds `migrate-operators-v0-to-v1` from HEAD of
  [operator-framework/olm-0to1](https://github.com/operator-framework/olm-0to1); without them
  those checks are recorded as `BLOCKED`.
- A disposable cluster. Cluster-bot style clusters expire; phases are independent, so just
  rerun the phase that was cut off.

Some operators need a dependency operator to become `Available` (for example a certificate
manager). Install it first and let the profile's `verify.sh` detect the missing dependency.

## Usage

```bash
# Installed plugin (Claude Code):
SK="${CLAUDE_PLUGIN_ROOT}/skills/validate-olmv1"
# Or from a checkout of ai-helpers: SK=plugins/olm/skills/validate-olmv1

$SK/validate-olmv1.sh --package <package-name> -y               # everything except the manual console checks, ~45+ min
$SK/validate-olmv1.sh --package <pkg> --phase install -y        # 001-010
$SK/validate-olmv1.sh --package <pkg> --phase upgrade -y        # 014-020
$SK/validate-olmv1.sh --package <pkg> --phase migration -y      # 021-028
$SK/validate-olmv1.sh --package <pkg> --phase console           # installs, prints URLs for 011-013, uninstalls after you confirm
$SK/validate-olmv1.sh --package <pkg> --phase cleanup -y        # return the cluster to a clean state
```

Options:

| Option | Meaning |
|---|---|
| `--package NAME` | operator package (required) |
| `--namespace NS` | test install namespace (default: the package name) |
| `--name NAME` | ClusterExtension name (default: the package name) |
| `--version V` | target bundle (default: highest in catalog) |
| `--from-version V` | upgrade start (default: highest version from the previous minor) |
| `--in-graph-version V` | an upgrade step the catalog graph allows (default: derived) |
| `--channel C` | OLMv0 channel for migration (default: derived from the catalog) |
| `--catalog C` | `ClusterCatalog` to read (default: `openshift-redhat-operators`) |
| `--profile DIR` | operator profile, see below |
| `--custom-catalog` | also create a `ClusterCatalog` for the cluster's OCP minor |
| `--include-hazard` | reproduce deleting the extension before operand CRs (auto-recovers) |
| `--evidence-dir D` | output directory (default `./olmv1-evidence/<timestamp>`) |
| `-y`, `--yes` | do not ask for confirmation |

If a package is not in the default catalog, list catalogs with
`oc get clustercatalog` and pass `--catalog`.

## Operator profiles

A profile is a directory with up to three optional files. Use it to add operator-specific
operand checks without changing the skill:

```
profile/
├── operand.yaml   # CR(s) to create after install, backed up and restored around migration
├── verify.sh      # functional check; exit 0 = healthy
└── cleanup.sh     # extra cleanup run before the ClusterExtension is deleted
```

The hooks run as separate `bash` processes with these environment variables:

| Variable | Value |
|---|---|
| `PROFILE_PHASE` | `install`, `reinstall`, `pre-upgrade`, `post-upgrade`, `hazard`, `pre-migration`, `post-migration` |
| `PROFILE_STATE_DIR` | per-run writable directory for state kept between phases |
| `NS`, `PKG`, `CE_NAME`, `VERSION` | resolved run configuration |

`verify.sh` is where workload survival tests belong: create/record a workload in
`PROFILE_PHASE=pre-upgrade` and confirm it in `post-upgrade`, using `PROFILE_STATE_DIR` to
persist identifiers. The example in `profile-example/` is a starting template.

With no profile the script still validates the operator itself (deployments roll out, owned
CRDs become `Established`, extension conditions) and marks operand-dependent rows as skipped
or notes that no `verify.sh` was available.

## Checks performed

| ID | Check | Expectation |
|---|---|---|
| 001 | Create a `ClusterCatalog` and wait for `Serving` (opt-in) | `Serving=True`, catalog unpacked |
| 002 | Install `--version` into `--namespace` | `Installed=True`, bundle version matches |
| 002-BADPKG | Nonexistent package name | rejected on `Progressing`, reason `Retrying`, message `not found` |
| 003 | Operator health and CRDs | all operator deployments rolled out, every owned CRD `Established`, profile `verify.sh` passes |
| 004 | Install without `spec.namespace` | OLM picks the namespace (usually the bundle's suggested namespace), rejects a pre-existing unowned namespace, deletes its namespace on uninstall — actual behaviour is recorded |
| 005 | Install without `version` | resolves to the highest version in the catalog |
| 006 | Change/remove `spec.namespace` | both rejected as immutable |
| 007 | Nonexistent `spec.namespace` | error on `Progressing`, not on `Installed` |
| 008 | Deprecated `spec.serviceAccount` | ignored with a warning |
| 009 | Uninstall in the safe order (operand CRs → extension) | operator and owned CRDs removed, namespace kept, runtime-created CRDs reported |
| 009-HAZARD | Delete the extension *before* operand CRs (`--include-hazard`) | reproduces stranded CR/CRD and reinstall `ObjectCollision`; auto-recovers |
| 010 | Reinstall into the existing namespace | `Installed=True` again |
| 011-013 | Console views | manual; URLs and what to check are printed |
| 014 | In-graph upgrade | new bundle version reported |
| 015 | Off-graph jump under `CatalogProvided` | rejected on `Progressing`; installed version unchanged |
| 016 | Jump with `upgradeConstraintPolicy: SelfCertified` | succeeds |
| 017 | `crdUpgradeSafety: Strict` with a compatible CRD change | does not block (INCONCLUSIVE without a breaking bundle) |
| 018 | Upgrade with `crdUpgradeSafety: None` | succeeds |
| 019 | Downgrade under `CatalogProvided` | rejected on `Progressing` |
| 020 | Post-upgrade health | operator deployments ready; profile `verify.sh` passes when supplied (otherwise operand verification is reported as unavailable) |
| 021 | Manual OLMv0 → OLMv1 migration | direct `ClusterExtension` creation collides with OLMv0 leftovers; deleting reported collisions converges to `Installed`, operand CRs restored from a verified backup |
| 022 | Post-migration operand | operand CRs restored and verified present, profile `verify.sh` passes when supplied |
| 023-026 | olm-0to1 `migrate-operators-v0-to-v1` (built from HEAD of `main`): `check`, `convert --dry-run`, `convert`, post-convert health | `check` reports the subscription `Eligible`; dry-run and convert succeed; `ClusterExtension` `Installed`, operator ready, every pre-migration operand CR still present. If no operand CRs existed before conversion, a 026 PASS covers operator health only and its note says preservation is unverified. `BLOCKED` when the CLI cannot be built |
| 027 | AllNamespaces install | no `OperatorGroup`, no `olm.targetNamespaces` |
| 028 | `ClusterExtension.spec.namespace` | matches the OLMv0 namespace |

## Interpreting results

- **`Installed=True` is not enough.** Rejections and errors surface on `Progressing` with
  reason `Retrying`; a steady-state extension shows `Progressing=True/Succeeded`. Always read
  `Progressing` when a patch "silently" does nothing. Note that `Installed=True` can also
  report success *before an upgrade has started*; the upgrade checks wait for
  `status.install.bundle.version` to change instead of trusting the condition.
- **`INFO` and `INCONCLUSIVE` are results, not failures.** They mean the expectation could not
  be exercised (for example `Strict` with a compatible CRD) or reality differed from the
  assumption and was recorded.
- **`SKIPPED`/`MANUAL`** rows need a human or a profile hook.
- When a check fails, read the diagnostics the script saves automatically before teardown under
  `<evidence-dir>/diagnostics/` for the checks that capture them (002, 003, 020, 025; failed
  extension and `ClusterObjectSet` YAML, events, operator pod logs from the install namespace).
  Other FAIL rows do not snapshot state; the evidence directory keeps `run.log` and `results.tsv`,
  and `olm-0to1-*.txt` for the migration CLI checks. Gather anything additional before cleanup.

## Outputs

`<evidence-dir>/` contains:

- `report.md` — markdown pass/fail table (also printed paths in `run.log`)
- `results.tsv` — machine-readable rows (`id`, `result`, `notes`)
- `run.log` — full transcript
- `cluster.tsv` — cluster version and feature set
- `catalog/versions.txt`, `catalog/channels.jsonl`, `catalog/bundle-versions.tsv` — discovered
  package graph and bundle-name ↔ version map
- `owned-crds.txt`, `crd-baseline.txt` — operator CRDs and the pre-run CRD snapshot
- `migration-backup/`, `hazard-backup/` — operand CR backups taken before destructive steps
- `migration-collisions.txt` — objects OLMv1 refused to adopt, when applicable
- `diagnostics/` — per-check failure snapshots (extension/ClusterObjectSet YAML, events,
  operator pod logs) taken before teardown
- `olm-0to1/`, `olm-0to1-commit.txt`, `olm-0to1-*.txt` — migration CLI source (HEAD of
  `main`), build commit and command outputs

Reuse `--evidence-dir` for `--phase cleanup` so the owned CRDs recorded during the run can be
removed. CRDs that appeared during the run but cannot be attributed to the operator are only
reported, never deleted.

## Known limitations

- Console checks (011-013) are manual by design. `--phase console` installs the operator
  first and uninstalls it after you confirm (interactive); run non-interactively or with `-y`
  it leaves the operator installed for later inspection — clean up with `--phase cleanup`.
  In a full `all` run an interactive session without `-y` pauses for the checks. A full run
  that is non-interactive or uses `-y` does not pause: it records 011-013 as SKIPPED and removes
  the extension. Run `--phase console` separately to perform those checks.
- The olm-0to1 migration CLI is built from HEAD of `main` and is itself evolving; a failure
  in 023-026 may reflect the tool rather than the operator. The manual migration path
  (021/022) runs independently of it.
- The `Strict` negative case (017) needs a bundle with a breaking CRD change; published
  bundles usually only add fields. Note that `crdUpgradeSafety: Strict` can also block an
  upgrade that merely adds a validation rule (e.g. a CEL rule) to a field that already exists
  in the installed bundle — adding a rule to an existing field is treated as unsafe.
- Catalog upgrade graphs are not guaranteed to connect across minor releases. When they
  don't, 015 passes (the off-graph jump is rejected) and 016/018 require
  `upgradeConstraintPolicy: SelfCertified` to exercise the upgrade at all; a passing 016 may
  therefore be the only path, not an anomaly.
- Migration is exercised for the namespace the script installed OLMv0 into. Custom OLMv0
  namespaces should work via `--namespace` but are not routinely exercised.
- Discovery assumes the OLMv1 `ClusterObjectSet.status.observedPhases[].objectDetails[]`
  shape; on very old OLMv1 builds fall back to `--profile` operand checks.
- This generalized skill was extracted from a validated OLMv1 run and restructured for
  arbitrary packages. Do a first run on a disposable cluster and confirm the discovered
  namespace/CRDs before relying on the report.
