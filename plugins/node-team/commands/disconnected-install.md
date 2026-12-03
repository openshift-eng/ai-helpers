---
description: Install, inspect, or tear down a fully disconnected OpenShift cluster on GCP for node-layer testing
argument-hint: "<ocp-version> [cluster-name] | --destroy [cluster-name] | --bastion-internet <on|off|status>"
---

## Name
node-team:disconnected-install

## Synopsis
```text
/node-team:disconnected-install <ocp-version> [cluster-name]
/node-team:disconnected-install --destroy [cluster-name]
/node-team:disconnected-install --bastion-internet <on|off|status> [cluster-name]
```

## Description

Builds (or tears down) a fully disconnected OpenShift cluster on GCP,
end to end, from a completely clean project: VPC + subnets + firewall
rules, a bastion host, a Quay mirror-registry on that bastion, mirrors the
requested OCP release into it, and runs `openshift-install`. After a
normal finish — success, handled failure, or interruption (Ctrl-C /
SIGTERM) — and **if** Cloud NAT cleanup succeeds, the environment has
zero internet egress at rest. An EXIT trap covers those cases; it does
**not** cover `kill -9`, host loss, or a failed NAT delete (those can
leave temporary egress in place until you re-run teardown / `bastion-internet off`).

This is useful for node-layer testing that specifically requires a
disconnected/air-gapped environment — e.g. validating CRI-O/podman image
pull behavior, mirror-registry interactions, or MachineConfig rollout when
nodes cannot reach the public internet. Every stage is idempotent: re-run
freely, it skips whatever already exists.

Everything here wraps three existing, hand-tested shell scripts bundled at
[scripts/disconnected-ocp/](../skills/node/references/scripts/disconnected-ocp/)
rather than reimplementing this logic inline — see that directory's
[PREREQUISITES.md](../skills/node/references/scripts/disconnected-ocp/PREREQUISITES.md)
for full setup details before your first run.

## Implementation

### 0. Locate the bundled scripts

Resolve relative to this command file first (works for any agent — Claude,
Codex, pi, etc.). Fall back to `CLAUDE_PLUGIN_ROOT` (Claude Code only), then
a broad `find` only as a last resort:
```bash
# This command lives at <plugin>/commands/disconnected-install.md; the
# scripts sit at ../skills/node/references/scripts/disconnected-ocp/.
# Prefer that layout over any agent-specific env var so non-Claude agents
# resolve correctly too. Substitute the real path of THIS .md for <cmd-md>.
SCRIPTS_DIR="$(cd "$(dirname "<cmd-md>")/../skills/node/references/scripts/disconnected-ocp" && pwd)"
if [ ! -f "${SCRIPTS_DIR}/install-disconnected-ocp.sh" ] && [ -n "${CLAUDE_PLUGIN_ROOT:-}" ]; then
  SCRIPTS_DIR="${CLAUDE_PLUGIN_ROOT}/skills/node/references/scripts/disconnected-ocp"
fi
if [ ! -f "${SCRIPTS_DIR}/install-disconnected-ocp.sh" ]; then
  SCRIPTS_DIR="$(find ~/.claude ~/.config ~/.cursor -type d -path '*node-team/skills/node/references/scripts/disconnected-ocp' 2>/dev/null | head -1)"
fi
ls "${SCRIPTS_DIR}/install-disconnected-ocp.sh" || echo "Bundled scripts not found — check plugin installation"
```

### 1. Parse arguments and dispatch

- **No flags, just `<ocp-version> [cluster-name]`**: run the install path
  (step 2).
- **`--destroy [cluster-name]`**: run the teardown path (step 3).
- **`--bastion-internet <on|off|status>`**: run the bastion-internet toggle
  (step 4).

If `<ocp-version>` is missing for the install path, stop and show the
Synopsis instead of guessing.

### 2. Install path

Config lives at `~/.config/node-team/disconnected-ocp/config.env` (not next
to the script — the plugin install dir gets wiped on updates). A legacy
copy next to the script is migrated there automatically on first run.

#### 2a. First-time credentials (no TTY — agent must collect them)

Agent shells usually have **no TTY**, so the script's interactive wizard
cannot prompt — it dies with "not running interactively". Before the first
run, check whether the config file exists:

```bash
CONFIG_FILE="${HOME}/.config/node-team/disconnected-ocp/config.env"
```

If missing (or any of the 4 paths it lists don't resolve to real files),
**ask the user in chat** for these 4 paths and write the file yourself
(create the directory first), then export the same vars into the install
environment:

1. `PULL_SECRET_PATH` — OpenShift pull secret JSON
2. `GCP_SA_KEY_PATH` — GCP service account JSON key
3. `SSH_PUBLIC_KEY_PATH` — SSH **public** key (`.pub`)
4. `MIRROR_REGISTRY_TARBALL_PATH` — locally downloaded `mirror-registry.tar.gz`
   (no public URL — see PREREQUISITES.md)

```bash
mkdir -p "${HOME}/.config/node-team/disconnected-ocp"
cat > "${CONFIG_FILE}" <<EOF
PULL_SECRET_PATH="..."
GCP_SA_KEY_PATH="..."
SSH_PUBLIC_KEY_PATH="..."
MIRROR_REGISTRY_TARBALL_PATH="..."
EOF
```

#### 2b. Pre-flight checks (before the ~1-1.5h run starts)

Source `config.env` when present (or use the paths just collected) and
check for problems the script would otherwise only discover deep into
mirroring:

- **Nightly CI-registry credential check**: if `<ocp-version>` looks like a
  nightly tag, verify the pull secret already has a
  `registry.ci.openshift.org` entry:
  ```bash
  python3 -c "import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if 'registry.ci.openshift.org' in d.get('auths',{}) else 1)" "${PULL_SECRET_PATH}"
  ```
  If missing, stop and tell the user now (see PREREQUISITES.md) instead of
  failing when Stage 4 mirroring starts (release-tag lookup itself does
  not need the pull secret; the first pull-secret use is `oc adm release
  mirror`).
- **Confirm the billable target before proceeding**: show the resolved
  `PROJECT`, `REGION`, and `CLUSTER_NAME` (from `config.env` if present,
  otherwise defaults: `openshift-qe`, `us-central1`, `$(whoami)-dc`) and
  get explicit confirmation before creating billed GCP resources.

#### 2c. Run the install in the background (agent shell timeouts)

The end-to-end run takes roughly 1–1.5 hours. Agent shell tools usually
time out after a few minutes, so **do not** run the installer in the
foreground. Launch it with `nohup`, then tail the log:

```bash
mkdir -p "${HOME}/.work/disconnected-ocp"
cd "${SCRIPTS_DIR}"
nohup ./install-disconnected-ocp.sh <ocp-version> [cluster-name] \
  > "${HOME}/.work/disconnected-ocp/install.log" 2>&1 &
echo "PID=$!"
# Then periodically:
tail -n 40 "${HOME}/.work/disconnected-ocp/install.log"
```

Tell the user the run is in progress and summarize stage transitions from
the log (`Stage N/6: ...`) rather than waiting silently.

On success, print the final `oc get nodes` / `oc get clusterversion` output
from the log (or from the bastion), plus:
```text
SSH to the bastion to interact with the cluster:
  gcloud compute ssh <cluster-name>-bastion --zone=<zone> --project=<project> --tunnel-through-iap
  export KUBECONFIG=~/cluster/auth/kubeconfig
```

#### 2d. If it fails: diagnose before just reporting the error

Before relaying a generic failure, pull the bastion's stage logs (if they
exist) and look for the real root cause:

```bash
gcloud compute ssh <cluster-name>-bastion --zone=<zone> --project=<project> --tunnel-through-iap \
  --command="tail -80 ~/install.log ~/install-latest.log \$(ls -t ~/mirror-[0-9]*.log 2>/dev/null | head -1) 2>/dev/null"
```
(`~/mirror-latest.log` only records `MIRROR_EXIT_CODE: N`; the real
`oc adm release mirror` output — including 401/x509 signatures — is in the
timestamped `~/mirror-<epoch>.log`.)

Also check the local nohup log at `~/.work/disconnected-ocp/install.log`.

Grep for common failure signatures — e.g. `x509`/`certificate` (CA trust),
`unauthorized`/`401` (pull-secret / CI registry creds), `context deadline
exceeded`/`i/o timeout` (NAT or transient IAP — often safe to retry), or
`no space left on device` (bastion disk full). Summarize the likely cause
and next step rather than pasting the raw log.

### 3. Destroy path

This is destructive and irreversible (full teardown: cluster, bastion,
NAT/router, firewall rules, subnets, VPC). Local `config.env` is **kept by
default** so credential paths survive; only remove it when the user
explicitly wants a first-time-wizard reset (`--reset-config`).

Agent shells have no TTY, so the script's `read` confirmation would get
EOF and abort. Confirm the cluster name with the user in chat first, then
export `CONFIRM_CLUSTER_NAME` and run:

```bash
cd "${SCRIPTS_DIR}"
CONFIRM_CLUSTER_NAME=<cluster-name> ./clean-environment.sh <cluster-name>
# Only if the user also wants to wipe saved credential paths:
# CONFIRM_CLUSTER_NAME=<cluster-name> ./clean-environment.sh <cluster-name> --reset-config
```

### 4. Bastion-internet toggle

For one-off tasks that need the bastion to temporarily reach the public
internet again after a cluster is already installed (e.g. pulling a new
test image to mirror in) — nothing else in the environment ever gets
internet access via this, only the bastion, and only until you turn it
back off:

```bash
cd "${SCRIPTS_DIR}"
./bastion-internet.sh <on|off|status> [cluster-name]
```

`[cluster-name]` is only needed if the cluster was installed with a custom
name — it is **not** persisted to `config.env` by the install script, so it
must be repeated here to target the right bastion/VPC. Omitting it targets
the default `$(whoami)-dc` cluster.

Remind the user to run `off` again once they're done, even though
`install-disconnected-ocp.sh` itself always tears this down automatically
on its own exit path — this toggle is a separate, manual on/off switch for
ad-hoc use between installer runs.

## Return Value

- Install path: cluster access instructions (bastion SSH command +
  `KUBECONFIG` path) on success, or the failing stage's error output
- Destroy path: confirmation that all resources were removed
- Bastion-internet path: current NAT/internet status for the bastion

## Examples

1. **Install a stable GA release**:
   ```text
   /node-team:disconnected-install 4.18.0
   ```

2. **Install a nightly build with a custom cluster name**:
   ```text
   /node-team:disconnected-install 5.1.0-0.nightly-2026-09-13-222843 my-test-cluster
   ```

3. **Tear everything down**:
   ```text
   /node-team:disconnected-install --destroy my-test-cluster
   ```

4. **Temporarily give the bastion internet to pull a new test image**:
   ```text
   /node-team:disconnected-install --bastion-internet on
   # ... podman pull / tag / push on the bastion ...
   /node-team:disconnected-install --bastion-internet off
   ```

## Arguments

- `<ocp-version>`: Required for the install path. A stable GA version
  (`4.18.0`), a minor version to auto-resolve the latest accepted nightly
  (`5.1`), or a full nightly pullspec tag (`5.1.0-0.nightly-YYYY-MM-DD-HHMMSS`).
- `[cluster-name]`: Optional for install/destroy. Defaults to
  `$(whoami)-dc` so teammates sharing a GCP project don't collide.
- `--destroy [cluster-name]`: Tear down everything for that cluster name.
- `--bastion-internet <on|off|status> [cluster-name]`: Toggle or check the
  bastion's temporary internet access independent of a full install/destroy
  run. Pass `[cluster-name]` if the cluster wasn't installed with the
  default `$(whoami)-dc` name.

## Notes

- Requires `gcloud` CLI authenticated locally, plus IAM permissions
  covering Compute Engine, Cloud DNS, IAM service accounts, Cloud Storage,
  and `roles/iap.tunnelResourceAccessor` — see PREREQUISITES.md.
- On a handled exit (success / failure / Ctrl-C) with successful NAT
  cleanup, the environment has zero internet egress at rest — the bastion
  only gets temporary internet during setup/mirror (torn down before
  create-cluster), never the cluster nodes. Forced kills / host loss /
  failed NAT delete are outside that guarantee.
- One deliberate exception: subnets have Private Google Access enabled,
  required because `openshift-install` on GCP stages the bootstrap node's
  ignition config in a GCS bucket. That permits access to Google
  APIs/services over Google's internal backbone — not general internet
  access, and nodes still cannot reach quay.io, registry.redhat.io, or
  other non-Google destinations.
- Saved credentials live at `~/.config/node-team/disconnected-ocp/config.env`
  (survives plugin updates). Teardown keeps that file unless `--reset-config`
  is passed.
