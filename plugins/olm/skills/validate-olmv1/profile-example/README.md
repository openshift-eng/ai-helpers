# Example operator profile

Copy this directory, replace the sample API group/version/kind and the checks with the
operator's real API, then pass it with `--profile ./my-profile`.

All three files are optional:

| File | Purpose |
|---|---|
| `operand.yaml` | CR(s) applied after install, backed up and restored around the migration phase |
| `verify.sh` | functional check, exit 0 = healthy; run after install, reinstall, upgrade and migration |
| `cleanup.sh` | extra cleanup run before the ClusterExtension is deleted |

Environment available inside the hooks:

| Variable | Value |
|---|---|
| `PROFILE_PHASE` | `install`, `reinstall`, `pre-upgrade`, `post-upgrade`, `hazard`, `pre-migration`, `post-migration` |
| `PROFILE_STATE_DIR` | writable directory shared between phases of one run |
| `NS`, `PKG`, `CE_NAME`, `VERSION` | resolved run configuration |

`verify.sh` is the right place for workload survival tests: start a managed workload in
`pre-upgrade` (or `pre-migration`) and store its name in `PROFILE_STATE_DIR`; confirm in
`post-upgrade` (or `post-migration`) that it is still admitted/running and that a new workload
works.

The manifests here use a fictional `samples.example.io` API and must be replaced.
