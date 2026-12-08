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
        || die "cluster not reachable (context '$(oc config current-context 2>/dev/null)') - disposable/cluster-bot clusters expire after ~2h; launch a fresh one"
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

# Ascending SemVer comparison, tolerant of a leading "v". Unlike `sort -V`, a
# prerelease (1.2.0-rc.1) sorts before its release (1.2.0).
_semver_cmp() { # a b -> -1 | 0 | 1
    awk -v A="${1#v}" -v B="${2#v}" '
        function stripbuild(s) { sub(/\+.*/, "", s); return s }
        function core(s,  n, p) { s = stripbuild(s); n = split(s, p, "-"); return p[1] }
        function pre(s,  n, p, r, i) {
            s = stripbuild(s); n = split(s, p, "-"); r = ""
            for (i = 2; i <= n; i++) r = r (i > 2 ? "-" : "") p[i]
            return r
        }
        # Dot-separated prerelease identifiers per SemVer precedence: numeric
        # identifiers compare numerically and sort before alphanumeric ones;
        # alphanumeric identifiers compare ASCII-lexically; a longer set of
        # identifiers wins when all preceding ones are equal.
        function cmppre(x, y,  a, b, n, m, i, xi, yi, s, t, d) {
            n = split(x, a, "."); m = split(y, b, ".")
            for (i = 1; i <= n || i <= m; i++) {
                if (i > n) return -1
                if (i > m) return 1
                s = a[i]; t = b[i]
                xi = (s ~ /^[0-9]+$/); yi = (t ~ /^[0-9]+$/)
                if (xi && yi) {
                    d = s + 0 - (t + 0)
                    if (d < 0) return -1
                    if (d > 0) return 1
                } else if (xi) {
                    return -1
                } else if (yi) {
                    return 1
                } else if (s != t) {
                    return (s < t ? -1 : 1)
                }
            }
            return 0
        }
        function cmpcore(x, y,  a, b, n, m, i, d) {
            n = split(x, a, "."); m = split(y, b, ".")
            for (i = 1; i <= n || i <= m; i++) {
                d = (a[i] == "" ? 0 : a[i] + 0) - (b[i] == "" ? 0 : b[i] + 0)
                if (d < 0) return -1
                if (d > 0) return 1
            }
            return 0
        }
        BEGIN {
            c = cmpcore(core(A), core(B))
            if (c != 0) { print c; exit }
            pa = pre(A); pb = pre(B)
            if (pa == pb) print 0
            else if (pa == "") print 1       # release sorts after any prerelease
            else if (pb == "") print -1      # prerelease sorts before its release
            else print cmppre(pa, pb)
        }'
}
version_ge() { [[ $(_semver_cmp "$1" "$2") -ge 0 ]]; }
version_lt() { [[ $1 != "$2" ]] && ! version_ge "$1" "$2"; }
version_gt() { [[ $1 != "$2" ]] && version_ge "$1" "$2"; }

catalog_versions() {
    [[ -s ${EVIDENCE_DIR:-}/catalog/versions.txt ]] && cat "${EVIDENCE_DIR}/catalog/versions.txt"
}

# Highest catalog version (SemVer order: a final release beats its prereleases).
highest_version() {
    local v out=""
    while read -r v; do
        [[ -z $v ]] && continue
        [[ -n $out ]] && ! version_gt "$v" "$out" && continue
        out=$v
    done < <(catalog_versions)
    [[ -n $out ]] && printf '%s\n' "$out"
}

# Highest catalog version strictly below $1 whose major.minor differs.
previous_minor_version() {
    local target=$1 tminor v out=""
    tminor=$(minor_of "$target")
    while read -r v; do
        [[ -z $v ]] && continue
        [[ $(minor_of "$v") == "$tminor" ]] && continue
        version_lt "$v" "$target" || continue
        [[ -z $out ]] || version_gt "$v" "$out" || continue
        out=$v
    done < <(catalog_versions)
    [[ -n $out ]] && printf '%s\n' "$out"
}

# Highest catalog version strictly between $1 and $2.
in_graph_between() {
    local from=$1 to=$2 v out=""
    [[ -n $from && -n $to ]] || return 0
    while read -r v; do
        [[ -z $v ]] && continue
        if ! version_gt "$v" "$from" || ! version_lt "$v" "$to"; then continue; fi
        [[ -z $out ]] || version_gt "$v" "$out" || continue
        out=$v
    done < <(catalog_versions)
    [[ -n $out ]] && printf '%s\n' "$out"
}

# ---------- catalog bundle metadata ----------
# Map of bundle name -> version, written by the catalog phase. Bundle names
# (which OLMv0 uses as CSV names) do not always follow "<pkg>.v<version>".
bundle_name_for_version() { # version -> bundle name (empty when unknown)
    local f="${EVIDENCE_DIR:-}/catalog/bundle-versions.tsv"
    [[ -s $f ]] || return 0
    awk -F'\t' -v v="$1" '$2==v{print $1; exit}' "$f"
}

version_for_bundle() { # bundle name -> version (empty when unknown)
    local f="${EVIDENCE_DIR:-}/catalog/bundle-versions.tsv"
    [[ -s $f ]] || return 0
    awk -F'\t' -v n="$1" '$1==n{print $2; exit}' "$f"
}

# Versions of a channel's entries. Standard olm.channel entries carry a
# bundle *name*, not a version; resolve them through the bundle-version map.
channel_entry_versions() { # channel
    local f="${EVIDENCE_DIR:-}/catalog/channels.jsonl" m="${EVIDENCE_DIR:-}/catalog/bundle-versions.tsv"
    [[ -s $f ]] || return 0
    if [[ -s $m ]]; then
        jq -r --arg c "$1" --rawfile map "$m" '
          ($map | split("\n") | map(select(index("\t") != null) | split("\t")) | map({(.[0]): .[1]}) | add // {}) as $mv
          | select(.name == $c) | .entries[]? | $mv[.name] // empty' "$f" 2>/dev/null
    else
        jq -r --arg c "$1" 'select(.name == $c) | .entries[]?.version // empty' "$f" 2>/dev/null
    fi
}

# Name of the catalog channel that lists version $1 (channels.jsonl from the
# catalog phase).
channel_for_version() {
    local f="${EVIDENCE_DIR:-}/catalog/channels.jsonl" ch v
    [[ -s $f ]] || return 0
    while read -r ch; do
        [[ -z $ch ]] && continue
        while read -r v; do
            [[ $v == "$1" ]] && { printf '%s\n' "$ch"; return 0; }
        done < <(channel_entry_versions "$ch")
    done < <(jq -r '.name' "$f" 2>/dev/null)
    return 0
}

# Highest version in FROM's channel strictly between FROM and TO (an upgrade
# step the catalog graph is expected to allow).
channel_step_version() { # from to
    local from=$1 to=$2 ch v out=""
    ch=$(channel_for_version "$from")
    [[ -n $ch ]] || return 0
    while read -r v; do
        [[ -z $v ]] && continue
        if ! version_gt "$v" "$from" || ! version_lt "$v" "$to"; then continue; fi
        [[ -z $out ]] || version_gt "$v" "$out" || continue
        out=$v
    done < <(channel_entry_versions "$ch")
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
# objectDetails rows from the ClusterObjectSets that belong to ClusterExtension
# $1, as "resource<TAB>namespace<TAB>name". Scoping to the tested extension
# keeps a preinstalled dependency operator's objects out of discovery.
cos_object_rows() { # ce-name
    oc get clusterobjectset -o json 2>/dev/null \
        | jq -r --arg name "$1" '
            .items[]?
            | select(
                (.metadata.labels["olm.operatorframework.io/owner-kind"]=="ClusterExtension"
                 and .metadata.labels["olm.operatorframework.io/owner-name"]==$name)
                or any(.metadata.ownerReferences[]?; .kind=="ClusterObjectDeployment" and .name==$name))
            | .status.observedPhases[]?.objectDetails[]?
            | [.resource, (.namespace // ""), .name] | @tsv' 2>/dev/null
}

# Namespaced objects known to the ClusterExtension, as "ns/name".
operator_deployments() {
    local found=""
    found=$(cos_object_rows "$CE_NAME" | awk -F'\t' '$1 ~ /^deployments?$/ && $3!=""{print $2"/"$3}' | sort -u)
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

# Pod selectors of the operator's deployments, as "ns|selector". Capture these
# before uninstall: the deployments (and the metadata they are discovered from)
# are gone afterwards. Fails when no deployment or selector can be read.
operator_pod_selectors() {
    local d sel found=0
    while read -r d; do
        [[ -z $d ]] && continue
        sel=$(oc get "deploy/${d#*/}" -n "${d%/*}" -o json | jq -r '
            .spec.selector
            | [(.matchLabels // {} | to_entries[] | "\(.key)=\(.value)"),
               (.matchExpressions[]?
                | if .operator == "In" then "\(.key) in (\(.values | join(",")))"
                  elif .operator == "NotIn" then "\(.key) notin (\(.values | join(",")))"
                  elif .operator == "Exists" then .key
                  else "!\(.key)" end)]
            | join(",")') || return 1
        [[ -n $sel ]] || return 1
        printf '%s|%s\n' "${d%/*}" "$sel"
        found=1
    done < <(operator_deployments)
    ((found == 1))
}

# Count the live pods matching selectors from operator_pod_selectors, so
# unrelated pods in the namespace are ignored. Fails when a query fails: that
# must not be mistaken for "no pods left".
count_operator_pods() { # selectors
    local ns sel pods n total=0
    while IFS='|' read -r ns sel; do
        [[ -z $sel ]] && continue
        pods=$(oc get pods -n "$ns" -l "$sel" --no-headers) || return 1
        n=$(sed '/^$/d' <<<"$pods" | grep -cvE 'Terminating|Succeeded|Completed' || true)
        total=$((total + n))
    done <<<"$1"
    printf '%s\n' "$total"
}

# Namespace the extension actually installed into.
install_namespace() { # [ce-name]
    local name=${1:-$CE_NAME} ns
    ns=$(oc get clusterextension "$name" -o jsonpath='{.spec.namespace}' 2>/dev/null)
    [[ -n $ns ]] && { printf '%s\n' "$ns"; return 0; }
    ns=$(oc get ns -l "olm.operatorframework.io/owner-name=${name}" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
    [[ -n $ns ]] && { printf '%s\n' "$ns"; return 0; }
    # Most common namespace among the extension's own objects.
    cos_object_rows "$name" | awk -F'\t' '$2!=""{print $2}' | sort | uniq -c | sort -rn | awk 'NR==1{print $2}'
}

# CRDs the operator owns, cached in the evidence dir. Only the tested
# extension's ClusterObjectSets are read, so CRDs of a preinstalled dependency
# operator are never mistaken for (and deleted as) this package's. The
# evidence directory is per-run and records one package on one cluster; when
# it is reused (e.g. for --phase cleanup after the extension is gone),
# previously attributed entries are retained so ownership is not lost, and
# only positively attributed discoveries are added.
capture_owned_crds() {
    local out="${EVIDENCE_DIR}/owned-crds.txt" discovered
    discovered=$(cos_object_rows "$CE_NAME" | awk -F'\t' '$1 ~ /^customresourcedefinitions?$/{print $3}' | sort -u)
    if [[ -z $discovered ]]; then
        # OLMv0 fallback: CRDs declared owned by a CSV for this package.
        discovered=$(oc get csv -A -o json 2>/dev/null \
            | jq -r --arg p "$PKG" '.items[]|select(.metadata.name|startswith($p+"."))|.spec.customresourcedefinitions.owned[]?.name' \
            | sort -u)
    fi
    if [[ -s $out ]]; then
        # Retain previously attributed entries; discovery may find nothing once
        # the extension and CSV are gone, but the saved ownership record is
        # still needed to clean up the operator's CRDs.
        discovered=$(printf '%s\n%s\n' "$discovered" "$(cat "$out")" | sed '/^$/d' | sort -u)
    fi
    if [[ -z $discovered ]]; then
        # Do NOT fall back to the cluster-wide CRD diff: an addition since the
        # baseline is not proof of ownership and must never feed the deletion
        # list. Report unattributed additions instead.
        diff_crds | sed 's|^[^/]*/||' | sort -u >"${EVIDENCE_DIR}/unattributed-crds.txt"
        if [[ -s ${EVIDENCE_DIR}/unattributed-crds.txt ]]; then
            warn "CRDs appeared since the baseline but cannot be attributed to ${PKG} - not treating them as operator-owned (see unattributed-crds.txt)"
        fi
    fi
    printf '%s\n' "$discovered" | sed '/^$/d' >"$out"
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

# Delete exactly the objects recorded in a backup dir (as produced by
# backup_operand_crs). Unlike delete_operand_crs --all, this cannot remove
# CRs that were created after the backup was taken.
delete_backed_up_operand_crs() { # dir [attempts] [wait-seconds]
    local dir=$1 attempt f crd obj kind name ns rc
    for attempt in $(seq 1 "${2:-2}"); do
        for f in "$dir"/*.json; do
            [[ -f $f ]] || continue
            crd=${f##*/}; crd=${crd%.json}
            while IFS= read -r obj; do
                [[ -z $obj ]] && continue
                name=$(jq -r '.metadata.name' <<<"$obj"); ns=$(jq -r '.metadata.namespace // ""' <<<"$obj")
                oc delete "$crd" "$name" ${ns:+-n "$ns"} --ignore-not-found --wait --timeout="${3:-90}s" >&2 || true
            done < <(jq -c '.[]' "$f" 2>/dev/null)
        done
        rc=0
        for f in "$dir"/*.json; do
            [[ -f $f ]] || continue
            crd=${f##*/}; crd=${crd%.json}
            while IFS= read -r obj; do
                [[ -z $obj ]] && continue
                kind=$(jq -r '.kind' <<<"$obj"); name=$(jq -r '.metadata.name' <<<"$obj"); ns=$(jq -r '.metadata.namespace // ""' <<<"$obj")
                if oc get "$kind" "$name" ${ns:+-n "$ns"} >/dev/null 2>&1; then
                    warn "backed-up operand CR ${kind} ${ns}/${name} still present"
                    rc=1
                fi
            done < <(jq -c '.[]' "$f" 2>/dev/null)
        done
        ((rc == 0)) && return 0
        sleep 5
    done
    return 1
}

# Back up every operand CR of every owned CRD. Fails when any CRD cannot be
# read or written, so callers can refuse destructive steps that would delete
# objects without a recoverable backup.
backup_operand_crs() { # dir
    local dir=$1 crd tmp rc=0
    mkdir -p "$dir" || return 1
    while read -r crd; do
        [[ -z $crd ]] && continue
        tmp="${dir}/.${crd}.tmp"
        # Keep the whole object: required configuration may live outside spec.
        # Strip only server-managed fields that must not be replayed.
        if ! oc get "$crd" -A -o json 2>/dev/null \
            | jq '[.items[]|del(.status,.metadata.uid,.metadata.resourceVersion,.metadata.generation,.metadata.creationTimestamp,.metadata.deletionTimestamp,.metadata.managedFields,.metadata.ownerReferences,.metadata.finalizers)]' \
            >"$tmp" 2>/dev/null; then
            warn "could not back up ${crd} CRs"
            rm -f "$tmp"
            rc=1
            continue
        fi
        if ! mv "$tmp" "${dir}/${crd}.json"; then
            warn "could not write backup for ${crd} CRs to ${dir}"
            rm -f "$tmp"
            rc=1
            continue
        fi
        log "backed up $(jq 'length' "${dir}/${crd}.json" 2>/dev/null) ${crd} object(s)"
    done < <(owned_crds)
    return $rc
}

# Restore operand CRs from a backup. Fails (and says which object) when an
# object cannot be reapplied or is not present afterwards.
restore_operand_crs() { # dir
    local dir=$1 f obj kind name ns rc=0
    for f in "$dir"/*.json; do
        [[ -f $f ]] || continue
        if ! jq -e 'type == "array"' "$f" >/dev/null 2>&1; then
            warn "backup file ${f} is missing or not a valid JSON array - refusing to restore from it"
            rc=1
            continue
        fi
        while IFS= read -r obj; do
            [[ -z $obj ]] && continue
            if ! printf '%s\n' "$obj" | oc apply -f - >&2; then
                warn "could not restore ${obj}"
                rc=1
                continue
            fi
            kind=$(jq -r '.kind' <<<"$obj"); name=$(jq -r '.metadata.name' <<<"$obj"); ns=$(jq -r '.metadata.namespace // ""' <<<"$obj")
            if ! oc get "$kind" "$name" ${ns:+-n "$ns"} >/dev/null 2>&1; then
                warn "restored ${kind} ${ns}/${name} is not present"
                rc=1
            fi
        done < <(jq -c '.[]' "$f" 2>/dev/null)
    done
    return $rc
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

# Remove what OLM does not own: orphaned finalizers and owned CRDs left over
# from this run. CRDs that appeared since the baseline snapshot but are not
# owned by the tested operator are only reported, never deleted: another
# controller may have created them.
purge_leftovers() { # [keep-ns]
    release_orphaned_finalizers
    local c name owned
    owned=$(owned_crds)
    while read -r c; do
        [[ -z $c ]] && continue
        name=${c##*/}
        if grep -qx "$name" <<<"$owned"; then
            oc delete "$c" --ignore-not-found --wait --timeout=120s >&2 || true
        else
            warn "CRD ${name} appeared since the baseline but is not owned by ${PKG} - not deleting it"
        fi
    done < <(diff_crds)
    [[ ${1:-} == keep-ns ]] || oc delete ns "$NS" --ignore-not-found --wait --timeout=300s >&2 || true
    if [[ -n ${EVIDENCE_DIR:-} ]]; then
        oc get crd -o name 2>/dev/null | sort -u >"${EVIDENCE_DIR}/crd-baseline.txt"
    fi
}

# ---------- failure diagnostics ----------
# Snapshot the state needed to diagnose a failed check, before uninstall or
# namespace cleanup removes it: extension and ClusterObjectSet YAML, events
# and operator pod logs from the install namespace.
capture_failure_diagnostics() { # label
    local label=$1 d ns pod
    d="${EVIDENCE_DIR}/diagnostics/${label}"
    mkdir -p "${d}/pod-logs"
    oc get clusterextension "$CE_NAME" -o yaml >"${d}/clusterextension.yaml" 2>&1 || true
    oc get clusterobjectset -o yaml >"${d}/clusterobjectset.yaml" 2>&1 || true
    oc get events -n "$NS" --sort-by=.lastTimestamp >"${d}/events.txt" 2>&1 || true
    ns=$(install_namespace "$CE_NAME" 2>/dev/null)
    [[ -n $ns ]] || ns=$NS
    while read -r pod; do
        [[ -z $pod ]] && continue
        oc logs "$pod" -n "$ns" --tail=200 >"${d}/pod-logs/${pod#pod/}.log" 2>&1 || true
    done < <(oc get pods -n "$ns" -o name 2>/dev/null)
    log "failure diagnostics saved to ${d}"
}

# ---------- OLMv0 ----------
# Install the package through OLMv0 (OperatorGroup + Subscription) into $NS
# and wait for the CSV providing $VERSION. Prints the CSV name. The
# startingCSV is the catalog bundle name for $VERSION, because CSV names do
# not always follow the "<package>.v<version>" convention.
install_olmv0() {
    local starting_csv
    starting_csv=$(bundle_name_for_version "$VERSION")
    [[ -n $starting_csv ]] || starting_csv="${PKG}.v${VERSION}"
    log "OLMv0 install: subscription ${PKG} channel=${CHANNEL} startingCSV=${starting_csv}"
    oc create ns "$NS" --dry-run=client -o yaml | oc apply -f - >&2
    cat <<EOF | oc apply -f - >&2
apiVersion: operators.coreos.com/v1
kind: OperatorGroup
metadata:
  name: ${NS}
  namespace: ${NS}
spec: {}
---
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: ${PKG}
  namespace: ${NS}
spec:
  channel: ${CHANNEL}
  name: ${PKG}
  source: ${SOURCE}
  sourceNamespace: ${SOURCE_NS}
  installPlanApproval: Automatic
  startingCSV: ${starting_csv}
EOF
    wait_csv_succeeded 600
}

# Name of the CSV the test Subscription is installing (installedCSV, falling
# back to currentCSV and then to the requested startingCSV). Scoping the wait
# to the Subscription keeps a preinstalled dependency's CSV at the same
# version from satisfying the wait.
subscribed_csv() {
    local csv
    csv=$(oc get subscription "$PKG" -n "$NS" -o jsonpath='{.status.installedCSV}' 2>/dev/null)
    [[ -z $csv ]] && csv=$(oc get subscription "$PKG" -n "$NS" -o jsonpath='{.status.currentCSV}' 2>/dev/null)
    [[ -z $csv ]] && csv=$(bundle_name_for_version "$VERSION")
    printf '%s\n' "$csv"
}

# Wait for the CSV the test Subscription installs, print its name.
wait_csv_succeeded() { # [timeout-seconds]
    local timeout=${1:-600} csv
    for _ in $(seq 1 $((timeout / 6))); do
        csv=$(subscribed_csv)
        if [[ -n $csv && $(oc get csv "$csv" -n "$NS" -o jsonpath='{.status.phase}' 2>/dev/null) == Succeeded ]]; then
            printf '%s\n' "$csv"
            return 0
        fi
        sleep 6
    done
    return 1
}
