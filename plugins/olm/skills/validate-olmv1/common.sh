#!/bin/bash
# Shared helpers for the validate-olmv1 skill. Sourced by validate-olmv1.sh.
# shellcheck shell=bash
#
# Nothing in this file is operator-specific. The package name, install
# namespace, owned CRDs, deployments and operand CRs are all discovered from
# the ClusterExtension / ClusterObjectSet / catalog at run time.

log()  { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
warn() { printf '[%s] WARNING: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
die()  { printf '[%s] ERROR: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

# Configuration, exported by validate-olmv1.sh.
PKG="${PKG:-}"
CATALOG="${CATALOG:-openshift-redhat-operators}"
NS="${NS:-}"
CE_NAME="${CE_NAME:-}"
CRD_SAFETY="${CRD_SAFETY:-None}"
SOURCE="${SOURCE:-redhat-operators}"
SOURCE_NS="${SOURCE_NS:-openshift-marketplace}"
PROFILE="${PROFILE:-}"

require_cmds() {
    local c missing=()
    for c in "$@"; do command -v "$c" >/dev/null 2>&1 || missing+=("$c"); done
    ((${#missing[@]} == 0)) || die "missing required command(s): ${missing[*]}"
}

require_reachable_cluster() {
    oc whoami --request-timeout=15s >/dev/null 2>&1 \
        || die "cluster not reachable (context '$(oc config current-context 2>/dev/null)')"
}

# ---------- results ----------
record() { # id result note...
    local id=$1 res=$2; shift 2
    printf '%s\t%s\t%s\n' "$id" "$res" "$*" >>"${RESULTS:?RESULTS is not set}"
    case "$res" in
        PASS) log "PASS ${id} ${*}";;
        FAIL) log "FAIL ${id} ${*}";;
        *)    log "${res} ${id} ${*}";;
    esac
}

# ---------- versions ----------
minor_of() { local v=${1#v}; cut -d. -f1,2 <<<"$v"; }

# Ascending semver comparison, tolerant of a leading "v".
version_ge() { [[ $(printf '%s\n%s\n' "${1#v}" "${2#v}" | sort -V | tail -1) == "${1#v}" ]]; }
version_lt() { [[ $1 != "$2" ]] && version_ge "$2" "$1"; }
version_gt() { [[ $1 != "$2" ]] && version_ge "$1" "$2"; }

catalog_versions() {
    [[ -s ${EVIDENCE_DIR:-}/catalog/versions.txt ]] && cat "${EVIDENCE_DIR}/catalog/versions.txt"
}

highest_version() { catalog_versions | sort -V | tail -1; }

# Highest catalog version strictly below $1 whose major.minor differs.
previous_minor_version() {
    local target=$1 tminor v out=""
    tminor=$(minor_of "$target")
    while read -r v; do
        [[ -z $v ]] && continue
        [[ $(minor_of "$v") == "$tminor" ]] && continue
        version_lt "$v" "$target" && out=$v
    done < <(catalog_versions | sort -V)
    [[ -n $out ]] && printf '%s\n' "$out"
}

# Highest catalog version strictly between $1 and $2.
in_graph_between() {
    local from=$1 to=$2 v out=""
    [[ -n $from && -n $to ]] || return 0
    while read -r v; do
        [[ -z $v ]] && continue
        if version_gt "$v" "$from" && version_lt "$v" "$to"; then out=$v; fi
    done < <(catalog_versions | sort -V)
    [[ -n $out ]] && printf '%s\n' "$out"
}

# Name of the catalog channel that lists version $1 (channels.jsonl from the
# catalog phase).
channel_for_version() {
    local f="${EVIDENCE_DIR:-}/catalog/channels.jsonl"
    [[ -s $f ]] || return 0
    jq -r --arg v "$1" 'select(any(.entries[]?; .version==$v))|.name' "$f" 2>/dev/null | head -1
}

# Highest version in FROM's channel strictly between FROM and TO (an upgrade
# step the catalog graph is expected to allow).
channel_step_version() { # from to
    local from=$1 to=$2 ch v out=""
    ch=$(channel_for_version "$from")
    [[ -n $ch ]] || return 0
    while read -r v; do
        [[ -z $v ]] && continue
        if version_gt "$v" "$from" && version_lt "$v" "$to"; then out=$v; fi
    done < <(jq -r --arg c "$ch" 'select(.name==$c)|.entries[]?.version' "${EVIDENCE_DIR}/catalog/channels.jsonl" 2>/dev/null | sort -V)
    [[ -n $out ]] && printf '%s\n' "$out"
}

# ---------- ClusterExtension helpers ----------
# ce_apply NAME VERSION|- NAMESPACE|- [extra catalog yaml lines]
ce_apply() {
    local name=$1 ver=$2 ns=$3 extra=${4:-}
    {
        printf 'apiVersion: olm.operatorframework.io/v1\nkind: ClusterExtension\nmetadata:\n  name: %s\nspec:\n' "$name"
        [[ $ns != "-" ]] && printf '  namespace: %s\n' "$ns"
        printf '  source:\n    sourceType: Catalog\n    catalog:\n      packageName: %s\n' "$PKG"
        [[ $ver != "-" ]] && printf '      version: "%s"\n' "$ver"
        [[ -n $extra ]] && printf '%s\n' "$extra"
        printf '  install:\n    preflight:\n      crdUpgradeSafety:\n        enforcement: %s\n' "$CRD_SAFETY"
    } | oc apply -f - >&2
}

ce_cond() { # name type -> "status|reason|message"
    oc get clusterextension "$1" -o jsonpath="{.status.conditions[?(@.type==\"$2\")].status}|{.status.conditions[?(@.type==\"$2\")].reason}|{.status.conditions[?(@.type==\"$2\")].message}" 2>/dev/null
}
ce_version() { oc get clusterextension "$1" -o jsonpath='{.status.install.bundle.version}' 2>/dev/null; }

ce_wait_installed() { oc wait clusterextension "$1" --for=condition=Installed --timeout="${2:-300s}" >/dev/null 2>&1; }

# Wait until Progressing reports Retrying (a rejected change) or timeout.
ce_wait_retrying() {
    local name=$1
    for _ in $(seq 1 30); do
        [[ $(ce_cond "$name" Progressing | cut -d'|' -f2) == Retrying ]] && return 0
        sleep 2
    done
    return 1
}

ce_progressing_msg() { ce_cond "$1" Progressing | cut -d'|' -f3; }

# ---------- discovery from the installed extension ----------
# Namespaced objects known to the ClusterExtension, as "ns/name".
operator_deployments() {
    local found=""
    found=$(oc get clusterobjectset -o json 2>/dev/null \
        | jq -r '.items[]?.status.observedPhases[]?.objectDetails[]?|select(.resource=="deployments" or .resource=="deployment")|"\(.namespace)/\(.name)"' 2>/dev/null \
        | sort -u)
    if [[ -z $found && -n ${NS:-} ]]; then
        # OLMv0 fallback: deployments owned by a CSV for this package.
        found=$(oc get deploy -n "$NS" -o json 2>/dev/null \
            | jq -r --arg p "$PKG" '.items[]|select((.metadata.labels["olm.owner"]//"")|startswith($p))|"\(.metadata.namespace)/\(.metadata.name)"' 2>/dev/null)
    fi
    printf '%s\n' "$found" | sed '/^$/d'
}

operator_present() {
    local d
    while read -r d; do
        [[ -z $d ]] && continue
        oc get "deploy/${d#*/}" -n "${d%/*}" >/dev/null 2>&1 && return 0
    done < <(operator_deployments)
    return 1
}

# Wait for every discovered deployment to roll out.
operator_ready() { # [timeout]
    local d found=0
    while read -r d; do
        [[ -z $d ]] && continue
        oc get "deploy/${d#*/}" -n "${d%/*}" >/dev/null 2>&1 || continue
        found=1
        oc rollout status "deploy/${d#*/}" -n "${d%/*}" --timeout="${1:-180s}" >&2 || return 1
    done < <(operator_deployments)
    ((found == 1))
}

operator_status_summary() {
    local d out=""
    while read -r d; do
        [[ -z $d ]] && continue
        out+="${d#*/}=$(oc get "deploy/${d#*/}" -n "${d%/*}" -o jsonpath='{.status.readyReplicas}/{.status.replicas}' 2>/dev/null) "
    done < <(operator_deployments)
    printf '%s\n' "${out% }"
}

# Namespace the extension actually installed into.
install_namespace() { # [ce-name]
    local name=${1:-$CE_NAME} ns
    ns=$(oc get clusterextension "$name" -o jsonpath='{.spec.namespace}' 2>/dev/null)
    [[ -n $ns ]] && { printf '%s\n' "$ns"; return 0; }
    ns=$(oc get ns -l "olm.operatorframework.io/owner-name=${name}" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
    [[ -n $ns ]] && { printf '%s\n' "$ns"; return 0; }
    oc get clusterobjectset -o json 2>/dev/null \
        | jq -r '[.items[]?.status.observedPhases[]?.objectDetails[]?|select(.namespace!=null and .namespace!="")|.namespace]|group_by(.)|sort_by(-length)|.[0][0]//empty' 2>/dev/null
}

# CRDs the operator owns, cached in the evidence dir.
capture_owned_crds() {
    local out="${EVIDENCE_DIR}/owned-crds.txt"
    oc get clusterobjectset -o json 2>/dev/null \
        | jq -r '.items[]?.status.observedPhases[]?.objectDetails[]?|select(.resource=="customresourcedefinitions" or .resource=="customresourcedefinition")|.name' \
        | sort -u >"$out"
    if [[ ! -s $out ]]; then
        # OLMv0 fallback: CRDs declared owned by a CSV for this package.
        oc get csv -A -o json 2>/dev/null \
            | jq -r --arg p "$PKG" '.items[]|select(.metadata.name|startswith($p+"."))|.spec.customresourcedefinitions.owned[]?.name' \
            | sort -u >"$out"
    fi
    if [[ ! -s $out && -f ${EVIDENCE_DIR}/crd-baseline.txt ]]; then
        # Last resort: CRDs that appeared since the baseline snapshot.
        diff_crds | sed 's|^[^/]*/||' | sort -u >"$out"
    fi
    log "operator CRDs: $(tr '\n' ' ' <"$out")"
}

owned_crds() { [[ -s ${EVIDENCE_DIR:-}/owned-crds.txt ]] && cat "${EVIDENCE_DIR}/owned-crds.txt"; }

crds_established() { # -> "n/m"
    local crd total=0 ok=0
    while read -r crd; do
        [[ -z $crd ]] && continue
        total=$((total + 1))
        oc get crd "$crd" >/dev/null 2>&1 \
            && [[ $(oc get crd "$crd" -o jsonpath='{.status.conditions[?(@.type=="Established")].status}') == True ]] \
            && ok=$((ok + 1))
    done < <(owned_crds)
    printf '%s/%s\n' "$ok" "$total"
}

# ---------- CRD baseline diff ----------
diff_crds() {
    local base="${EVIDENCE_DIR:-}/crd-baseline.txt"
    [[ -f $base ]] || return 0
    comm -13 "$base" <(oc get crd -o name 2>/dev/null | sort -u)
}

# ---------- operand CRs ----------
cr_list() { # crd -> "ns|name"
    oc get "$1" -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"|"}{.metadata.name}{"\n"}{end}' 2>/dev/null \
        | sed '/^|$/d'
}

# Every CR of every operator-owned CRD, as "crd|ns|name".
operand_cr_rows() {
    local crd ns name
    while read -r crd; do
        [[ -z $crd ]] && continue
        while IFS='|' read -r ns name; do
            [[ -z $name ]] && continue
            printf '%s|%s|%s\n' "$crd" "$ns" "$name"
        done < <(cr_list "$crd")
    done < <(owned_crds)
}

delete_operand_crs() { # [attempts] [wait-seconds]
    local attempt crd stuck
    for attempt in $(seq 1 "${1:-2}"); do
        while read -r crd; do
            [[ -z $crd ]] && continue
            oc delete "$crd" --all -A --ignore-not-found --wait --timeout="${2:-90}s" >&2 2>/dev/null || true
        done < <(owned_crds)
        stuck=$(operand_cr_rows)
        [[ -z $stuck ]] && return 0
        log "operand CRs still present (attempt ${attempt}): $(awk -F'|' '{printf "%s/%s ",$1,$3}' <<<"$stuck")"
        sleep 5
    done
    return 1
}

strip_operand_finalizers() {
    local crd ns name
    while IFS='|' read -r crd ns name; do
        [[ -z $name ]] && continue
        oc patch "$crd" "$name" ${ns:+-n "$ns"} --type=merge -p '{"metadata":{"finalizers":null}}' >&2 2>/dev/null || true
    done < <(operand_cr_rows)
}

# Only act when the operator is gone: an absent controller can never clear its
# own finalizers, which strands the CR (and its CRD namespace) forever.
release_orphaned_finalizers() {
    operator_present && return 0
    # Do not touch finalizers if an installed extension still exists: discovery
    # may just have failed, and a live operator must process them itself.
    if oc get clusterextension -o json 2>/dev/null \
        | jq -e --arg p "$PKG" '.items[]|select(.spec.source.catalog.packageName==$p)|select(.status.conditions[]?|select(.type=="Installed" and .status=="True"))' >/dev/null; then
        return 0
    fi
    [[ -n $(operand_cr_rows) ]] || return 0
    warn "no operator deployment found but operand CRs still exist - releasing their finalizers"
    strip_operand_finalizers
}

backup_operand_crs() { # dir
    local dir=$1 crd
    mkdir -p "$dir"
    while read -r crd; do
        [[ -z $crd ]] && continue
        oc get "$crd" -A -o json 2>/dev/null \
            | jq '[.items[]|{apiVersion,kind,metadata:{name:.metadata.name,namespace:.metadata.namespace,labels:(.metadata.labels//{}),annotations:(.metadata.annotations//{})},spec}]' \
            >"${dir}/${crd}.json" 2>/dev/null || true
        log "backed up $(jq 'length' "${dir}/${crd}.json" 2>/dev/null) ${crd} object(s)"
    done < <(owned_crds)
}

restore_operand_crs() { # dir
    local dir=$1 f obj
    for f in "$dir"/*.json; do
        [[ -f $f ]] || continue
        while IFS= read -r obj; do
            [[ -z $obj ]] && continue
            printf '%s\n' "$obj" | oc apply -f - >&2 || warn "could not restore ${obj}"
        done < <(jq -c '.[]' "$f" 2>/dev/null)
    done
}

# ---------- operator profile hooks ----------
# A profile is an optional directory with:
#   operand.yaml  - CR(s) to create after install and restore after migration
#   verify.sh     - functional check, run with PROFILE_PHASE
#   cleanup.sh    - pre-uninstall cleanup
apply_operand() {
    [[ -n ${PROFILE:-} && -f ${PROFILE}/operand.yaml ]] || return 0
    oc apply -f "${PROFILE}/operand.yaml" >&2
}

run_profile_script() { # script-name phase
    local name=$1 phase=${2:-} script
    [[ -n ${PROFILE:-} ]] || return 0
    script="${PROFILE}/${name}"
    [[ -f $script ]] || return 0
    log "profile hook ${name} (phase=${phase:-none})"
    mkdir -p "${EVIDENCE_DIR}/profile-state"
    PROFILE_PHASE="$phase" \
    PROFILE_STATE_DIR="${EVIDENCE_DIR}/profile-state" \
    NS="$NS" PKG="$PKG" CE_NAME="$CE_NAME" VERSION="${VERSION:-}" \
        bash "$script"
}

# ---------- teardown ----------
# Operand CRs -> ClusterExtension. Deleting the extension first leaves the
# operator gone but its finalizers unprocessed (stranded CR, Terminating CRD,
# ObjectCollision on reinstall).
safe_uninstall() { # [ce-name]
    local name=${1:-$CE_NAME}
    run_profile_script cleanup.sh uninstall || warn "profile cleanup hook failed"
    delete_operand_crs || warn "operand CRs did not delete; ClusterExtension removal may strand finalizers"
    # oc delete --wait blocks until the extension's finalizers (including bundle
    # object removal) are done, so the owned CRDs are settled by the time it returns.
    oc delete clusterextension "$name" --ignore-not-found --wait --timeout=300s >&2
}

# Remove what OLM does not own: orphaned finalizers and CRDs the operator
# created at run time (present now, absent from the baseline snapshot).
purge_leftovers() { # [keep-ns]
    release_orphaned_finalizers
    local c
    while read -r c; do
        [[ -z $c ]] && continue
        oc delete "$c" --ignore-not-found --wait --timeout=120s >&2 || true
    done < <(diff_crds)
    [[ ${1:-} == keep-ns ]] || oc delete ns "$NS" --ignore-not-found --wait --timeout=300s >&2 || true
    if [[ -n ${EVIDENCE_DIR:-} ]]; then
        oc get crd -o name 2>/dev/null | sort -u >"${EVIDENCE_DIR}/crd-baseline.txt"
    fi
}

# ---------- OLMv0 ----------
# Wait for the CSV that provides $VERSION, print its name.
wait_csv_succeeded() { # [timeout-seconds]
    local timeout=${1:-600} csv
    for _ in $(seq 1 $((timeout / 6))); do
        csv=$(oc get csv -n "$NS" -o json 2>/dev/null \
            | jq -r --arg v "$VERSION" '.items[]|select(.spec.version==$v)|.metadata.name' | head -1)
        if [[ -n $csv && $(oc get csv "$csv" -n "$NS" -o jsonpath='{.status.phase}' 2>/dev/null) == Succeeded ]]; then
            printf '%s\n' "$csv"
            return 0
        fi
        sleep 6
    done
    return 1
}
