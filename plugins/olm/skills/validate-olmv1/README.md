# Validate OLMv1 Operator Lifecycle

Validate that any operator package behaves correctly under OLMv1 (`ClusterExtension`) on a live
OpenShift cluster.

## Overview

This skill runs a destructive, end-to-end lifecycle test and produces a per-check pass/fail
report. It covers:

- Catalog discovery and `ClusterCatalog` serving
- Install, reinstall and uninstall (including the safe uninstall order for operand CRs)
- Namespace behaviour when `spec.namespace` is omitted, pre-existing or missing
- Version resolution, immutability and deprecated fields
- Upgrade constraint policies (`CatalogProvided`, `SelfCertified`), downgrade rejection and
  `crdUpgradeSafety` enforcement
- Manual OLMv0 → OLMv1 migration, including adoption collisions with OLMv0 leftovers

Operator names, namespaces, CRDs and deployments are discovered at run time. Operator-specific
operand checks are added through an optional profile.

## Prerequisites

- `oc`, `jq`, `curl`
- Cluster-admin access to a throwaway cluster with OLMv1 enabled (`ClusterExtension` API)
- The operator must not already be installed (run `--phase cleanup` first if needed)

## Usage

```bash
# Full run against a package in the default catalog
./validate-olmv1.sh --package <package-name> -y

# Individual phases
./validate-olmv1.sh --package <pkg> --phase install -y
./validate-olmv1.sh --package <pkg> --phase upgrade -y
./validate-olmv1.sh --package <pkg> --phase migration -y
./validate-olmv1.sh --package <pkg> --phase cleanup -y
```

Add operand-level checks with `--profile <dir>`; see `profile-example/` and
[`SKILL.md`](SKILL.md#operator-profiles).

## Output

Results are written to `./olmv1-evidence/<timestamp>/` (`report.md`, `results.tsv`, `run.log`,
catalog snapshots and operand backups).

## Documentation

- [`SKILL.md`](SKILL.md) — full scenario map, options, profile hooks and interpretation guidance
