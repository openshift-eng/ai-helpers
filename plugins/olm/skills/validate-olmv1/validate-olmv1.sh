#!/bin/bash
# Validate OLMv1 (ClusterExtension) lifecycle support for any operator package.
# See SKILL.md for the scenario map, options and operator profiles.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

PHASE=all
PKG=""
CATALOG=openshift-redhat-operators
VERSION=""
FROM_VERSION=""
IN_GRAPH_VERSION=""
CHANNEL=""
NS=""
CE_NAME=""
PROFILE=""
INCLUDE_HAZARD=false
CUSTOM_CATALOG=false
EVIDENCE_DIR=""
ASSUME_YES=false
RESTORE_FAILED=false

usage() {
    cat <<EOF
Usage: $0 --package NAME [options]

  --package NAME       operator package (olm.bundle package name) [required]
  --phase P            preflight|catalog|install|console|upgrade|migration|cleanup|all
                       (default: all)
  --namespace NS       install namespace (default: the package name)
  --name NAME          ClusterExtension name (default: the package name)
  --version V          target bundle version (default: highest in catalog)
  --from-version V     upgrade starting bundle (default: highest previous-minor)
  --in-graph-version V upgrade step the catalog graph allows (default: derived)
  --channel C          OLMv0 channel for the migration phase (default: derived)
  --catalog C          ClusterCatalog to read (default: ${CATALOG})
  --profile DIR        optional operator profile (operand.yaml, verify.sh, cleanup.sh)
  --custom-catalog     also create a ClusterCatalog for the cluster's OCP minor
  --include-hazard     reproduce ClusterExtension-deleted-before-operand-CR (auto-recovers)
  --evidence-dir D     output directory (default: ./olmv1-evidence/<timestamp>)
  -y, --yes            do not ask for confirmation
  -h, --help           show this help
EOF
}

while (($#)); do
    case "$1" in
        --phase) PHASE=$2; shift;;
        --package) PKG=$2; shift;;
        --catalog) CATALOG=$2; shift;;
        --version) VERSION=$2; shift;;
        --from-version) FROM_VERSION=$2; shift;;
        --in-graph-version) IN_GRAPH_VERSION=$2; shift;;
        --channel) CHANNEL=$2; shift;;
        --namespace) NS=$2; shift;;
        --name) CE_NAME=$2; shift;;
        --profile) PROFILE=$2; shift;;
        --custom-catalog) CUSTOM_CATALOG=true;;
        --include-hazard) INCLUDE_HAZARD=true;;
        --evidence-dir) EVIDENCE_DIR=$2; shift;;
        -y|--yes) ASSUME_YES=true;;
        -h|--help) usage; exit 0;;
        *) usage; die "unknown argument $1";;
    esac
    shift
done

[[ -n $PKG ]] || { usage; die "--package is required"; }
NS="${NS:-$PKG}"
CE_NAME="${CE_NAME:-$PKG}"
[[ -n $PROFILE ]] && PROFILE="$(cd "$PROFILE" && pwd)" || true

EVIDENCE_DIR="${EVIDENCE_DIR:-./olmv1-evidence/$(date +%Y%m%d-%H%M%S)}"
mkdir -p "$EVIDENCE_DIR"
EVIDENCE_DIR="$(cd "$EVIDENCE_DIR" && pwd)"
RESULTS="${EVIDENCE_DIR}/results.tsv"
touch "$RESULTS"
exec > >(tee -a "${EVIDENCE_DIR}/run.log") 2>&1

export PKG CATALOG NS CE_NAME PROFILE CRD_SAFETY SOURCE SOURCE_NS EVIDENCE_DIR RESULTS VERSION

resolve_versions() {
    [[ -s ${EVIDENCE_DIR}/catalog/versions.txt ]] || die "catalog/versions.txt is missing - run --phase catalog first"
    if [[ -z $VERSION ]]; then
        VERSION=$(highest_version)
    fi
    if [[ -z $FROM_VERSION ]]; then
        FROM_VERSION=$(previous_minor_version "$VERSION")
    fi
    if [[ -z $IN_GRAPH_VERSION ]]; then
        # Prefer a step inside the from-version's own channel: that is what
        # CatalogProvided is expected to allow.
        IN_GRAPH_VERSION=$(channel_step_version "$FROM_VERSION" "$VERSION")
        [[ -n $IN_GRAPH_VERSION ]] || IN_GRAPH_VERSION=$(in_graph_between "$FROM_VERSION" "$VERSION")
    fi
    if [[ -z $CHANNEL ]]; then
        CHANNEL=$(channel_for_version "$VERSION")
    fi
    export VERSION FROM_VERSION IN_GRAPH_VERSION CHANNEL
    log "package=${PKG} catalog=${CATALOG} target=${VERSION} from=${FROM_VERSION:-<none>} in-graph=${IN_GRAPH_VERSION:-<none>} channel=${CHANNEL:-<none>} ns=${NS}"
}

# Die when the package is already installed (ClusterExtension, Subscription or
# CSV). Used by the phases that create resources, so a direct invocation
# cannot silently modify an existing install.
existing_install_guard() {
    if oc get clusterextension -o json 2>/dev/null | jq -e --arg p "$PKG" '.items[]|select(.spec.source.catalog.packageName==$p or .metadata.name==$p)' >/dev/null \
        || oc get subscription -A -o json 2>/dev/null | jq -e --arg p "$PKG" '.items[]|select(.spec.name==$p)' >/dev/null \
        || oc get csv -A -o json 2>/dev/null | jq -e --arg p "$PKG" '.items[]|select(.metadata.name|startswith($p+"."))' >/dev/null; then
        die "an existing install of ${PKG} was found (ClusterExtension, Subscription or CSV) - run on a clean cluster or use --phase cleanup first"
    fi
}

# Confirm a destructive run unless -y was passed. -y skips only this prompt,
# never the existing-install check.
confirm_destructive() {
    if ! $ASSUME_YES && [[ -t 0 ]]; then
        read -r -p "This is DESTRUCTIVE (installs/uninstalls ${PKG}, deletes ${NS}). Proceed? [y/N] " a
        [[ $a == [yY]* ]] || die "aborted"
    fi
}

# ================= preflight =================
phase_preflight() {
    require_cmds oc jq curl
    require_reachable_cluster
    local ver fs apis
    ver=$(oc get clusterversion version -o jsonpath='{.status.desired.version}')
    fs=$(oc get featuregate cluster -o jsonpath='{.spec.featureSet}')
    log "cluster: $(oc whoami --show-server) version=${ver} featureSet=${fs:-<default>}"
    printf 'cluster_version\t%s\nfeature_set\t%s\n' "$ver" "$fs" >"${EVIDENCE_DIR}/cluster.tsv"
    # Capture first: under pipefail `cmd | grep -q` fails when grep exits early.
    apis=$(oc api-resources --api-group=olm.operatorframework.io 2>/dev/null)
    grep -q ClusterExtension <<<"$apis" \
        || die "ClusterExtension API not served - is this OCP >= 4.18 / OLMv1 enabled?"
    [[ $fs == TechPreviewNoUpgrade ]] || warn "featureSet is not TechPreviewNoUpgrade: console scenarios (011-013) cannot be verified"
    # upgrade/migration purge leftovers after preflight, so only guard the
    # phases that assume an empty cluster.
    if [[ $PHASE == install || $PHASE == all || $PHASE == preflight ]]; then
        existing_install_guard
    fi
    [[ -f ${EVIDENCE_DIR}/crd-baseline.txt ]] || oc get crd -o name 2>/dev/null | sort -u >"${EVIDENCE_DIR}/crd-baseline.txt"
    confirm_destructive
}

# ================= catalog inspection =================
PF_PID=""
stop_pf() { [[ -n $PF_PID ]] && kill "$PF_PID" 2>/dev/null; PF_PID=""; }

phase_catalog() {
    local port=18443 out="${EVIDENCE_DIR}/catalog"
    mkdir -p "$out"
    oc port-forward -n openshift-catalogd svc/catalogd-service ${port}:443 >/dev/null 2>&1 &
    PF_PID=$!
    sleep 3
    if ! curl -skf "https://localhost:${port}/catalogs/${CATALOG}/api/v1/all" -o "${out}/all.jsonl"; then
        stop_pf
        die "could not read catalog ${CATALOG}; available catalogs: $(oc get clustercatalog -o jsonpath='{.items[*].metadata.name}' 2>/dev/null)"
    fi
    stop_pf
    jq -c --arg p "$PKG" 'select(.schema=="olm.channel" and .package==$p)|{name,entries}' "${out}/all.jsonl" >"${out}/channels.jsonl"
    jq -r --arg p "$PKG" 'select(.schema=="olm.bundle" and .package==$p)|.name as $b|.properties[]|select(.type=="olm.package")|"\($b)\t\(.value.version)"' "${out}/all.jsonl" | sort -u >"${out}/bundle-versions.tsv"
    jq -r --arg p "$PKG" 'select(.schema=="olm.bundle" and .package==$p)|.properties[]|select(.type=="olm.package")|.value.version' "${out}/all.jsonl" | sort -V >"${out}/versions.txt"
    rm -f "${out}/all.jsonl"
    if [[ ! -s ${out}/versions.txt ]]; then
        die "package ${PKG} not found in catalog ${CATALOG}; use --catalog <name> (oc get clustercatalog)"
    fi
    log "catalog ${CATALOG}: package ${PKG} versions: $(tr '\n' ' ' <"${out}/versions.txt")"
    log "channels:"; cat "${out}/channels.jsonl" >&2
    resolve_versions
}

# ================= install / uninstall: OLMV1-001..010 =================
phase_install() {
    # --- 001: custom ClusterCatalog ---
    if $CUSTOM_CATALOG; then
        local minor ref name="${CE_NAME}-catalog"
        minor=$(oc get clusterversion version -o jsonpath='{.status.desired.version}' | cut -d. -f1,2)
        ref="registry.redhat.io/redhat/redhat-operator-index:v${minor}"
        printf 'apiVersion: olm.operatorframework.io/v1\nkind: ClusterCatalog\nmetadata:\n  name: %s\nspec:\n  source:\n    type: Image\n    image:\n      ref: %s\n' "$name" "$ref" | oc apply -f - >&2
        if oc wait clustercatalog "$name" --for=condition=Serving --timeout=300s >/dev/null 2>&1 \
           && [[ -n $(oc get clustercatalog "$name" -o jsonpath='{.status.lastUnpacked}') ]]; then
            record OLMV1-001 PASS "ClusterCatalog ${name} (${ref}) Serving"
        else
            record OLMV1-001 FAIL "ClusterCatalog ${name} (${ref}) not Serving"
        fi
    else
        record OLMV1-001 SKIPPED "built-in catalog used (pass --custom-catalog to exercise ClusterCatalog creation)"
    fi

    oc create ns "$NS" --dry-run=client -o yaml | oc apply -f - >&2

    # --- 002-BADPKG: unknown package is rejected on Progressing ---
    local realpkg=$PKG
    PKG="${realpkg}-does-not-exist"
    ce_apply "${CE_NAME}-badpkg" "$VERSION" "$NS"
    PKG=$realpkg
    if ce_wait_retrying "${CE_NAME}-badpkg" && ce_progressing_msg "${CE_NAME}-badpkg" | grep -q 'not found'; then
        record OLMV1-002-BADPKG PASS "unknown package rejected on Progressing: $(ce_progressing_msg "${CE_NAME}-badpkg")"
    else
        record OLMV1-002-BADPKG INFO "unknown package did not report 'not found': $(ce_cond "${CE_NAME}-badpkg" Progressing)"
    fi
    oc delete clusterextension "${CE_NAME}-badpkg" --ignore-not-found --wait >&2

    # --- 002: explicit install ---
    ce_apply "$CE_NAME" "$VERSION" "$NS"
    if ce_wait_installed "$CE_NAME" && [[ $(ce_version "$CE_NAME") == "$VERSION" ]]; then
        record OLMV1-002 PASS "installed ${PKG} $(ce_version "$CE_NAME") into ${NS}; Progressing=$(ce_cond "$CE_NAME" Progressing | cut -d'|' -f1,2)"
    else
        capture_failure_diagnostics olmv1-002
        record OLMV1-002 FAIL "Installed=$(ce_cond "$CE_NAME" Installed) Progressing=$(ce_cond "$CE_NAME" Progressing)"
        return 1
    fi
    capture_owned_crds

    # --- 003: operator healthy, CRDs Established, operand profile ---
    local est ok total summary deploy_ok=true crd_ok=true prof_ok=true operand_ok=true prof_note="no verify.sh in profile"
    est=$(crds_established); ok=${est%%/*}; total=${est##*/}
    summary=$(operator_status_summary)
    operator_ready || deploy_ok=false
    ((total == 0)) || ((ok == total)) || crd_ok=false
    apply_operand || operand_ok=false
    if [[ -n $PROFILE && -f ${PROFILE}/verify.sh ]]; then
        if run_profile_script verify.sh install; then
            prof_note="profile verify.sh passed"
        else
            prof_ok=false; prof_note="profile verify.sh failed"
        fi
    fi
    if $deploy_ok && $crd_ok && $prof_ok && $operand_ok; then
        record OLMV1-003 PASS "deployments ready: ${summary}; CRDs Established: ${est}; ${prof_note}"
    else
        capture_failure_diagnostics olmv1-003
        record OLMV1-003 FAIL "deployments ready: ${summary} (ok=${deploy_ok}); CRDs Established: ${est}; operand apply ok=${operand_ok}; ${prof_note}"
    fi

    # --- 006: spec.namespace is immutable ---
    local e1 e2
    e1=$(oc patch clusterextension "$CE_NAME" --type=merge -p '{"spec":{"namespace":"different-namespace"}}' 2>&1)
    e2=$(oc patch clusterextension "$CE_NAME" --type=json -p '[{"op":"remove","path":"/spec/namespace"}]' 2>&1)
    if grep -q immutable <<<"$e1" && grep -q immutable <<<"$e2"; then
        record OLMV1-006 PASS "change and removal rejected: ${e1##*: }"
    else
        record OLMV1-006 FAIL "patch result: ${e1} / ${e2}"
    fi

    # --- 009-HAZARD: delete the extension while operand CRs exist ---
    if $INCLUDE_HAZARD; then
        if [[ -z $(operand_cr_rows) ]]; then
            record OLMV1-009-HAZARD SKIPPED "no operand CRs to strand (supply --profile with operand.yaml)"
        else
            local bdir="${EVIDENCE_DIR}/hazard-backup" stranded=false prog crd
            if ! backup_operand_crs "$bdir"; then
                record OLMV1-009-HAZARD SKIPPED "operand CR backup failed; hazard test not attempted (deletion would be unrecoverable)"
            else
            oc delete clusterextension "$CE_NAME" --wait >&2
            sleep 20
            [[ -n $(operand_cr_rows) ]] && stranded=true
            while read -r crd; do
                [[ -z $crd ]] && continue
                [[ -n $(oc get crd "$crd" -o jsonpath='{.metadata.deletionTimestamp}' 2>/dev/null) ]] && stranded=true
            done < <(owned_crds)
            ce_apply "$CE_NAME" "$VERSION" "$NS"
            sleep 30
            prog=$(ce_cond "$CE_NAME" Progressing)
            if $stranded && ! ce_wait_installed "$CE_NAME" 30s; then
                record OLMV1-009-HAZARD FAIL "extension deleted before operand CRs: CR/CRD stranded, reinstall conflict: ${prog##*|}"
            else
                record OLMV1-009-HAZARD INFO "not reproduced (stranded=${stranded}, reinstall: ${prog})"
            fi
            warn "recovering: releasing orphaned finalizers"
            release_orphaned_finalizers
            delete_operand_crs || true
            ce_wait_installed "$CE_NAME" 300s || die "could not recover after hazard test"
            restore_operand_crs "$bdir" || warn "operand CR restoration after hazard recovery failed"
            run_profile_script verify.sh hazard || warn "operand not healthy after hazard recovery"
            fi
        fi
    fi

    # --- 009: uninstall in the safe order ---
    local left_crds crd ns_ok leftovers left_pods pod_selectors
    # Identify the operator's pods while its deployments still exist.
    pod_selectors=$(operator_pod_selectors) || pod_selectors=""
    safe_uninstall "$CE_NAME"
    left_crds=""
    while read -r crd; do
        [[ -z $crd ]] && continue
        oc get crd "$crd" >/dev/null 2>&1 && left_crds+="${crd} "
    done < <(owned_crds)
    oc get ns "$NS" >/dev/null 2>&1 && ns_ok=yes || ns_ok=no
    if [[ -z $pod_selectors ]]; then
        left_pods="unknown (operator pod selectors could not be read before uninstall)"
    elif ! left_pods=$(count_operator_pods "$pod_selectors"); then
        left_pods="unknown (pod query failed, see run.log)"
    fi
    leftovers=$(diff_crds | wc -l | tr -d ' ')
    if [[ -z $left_crds && $ns_ok == yes && $left_pods == 0 ]]; then
        record OLMV1-009 PASS "operand CRs -> ClusterExtension removed operator and owned CRDs, namespace kept; runtime-created CRDs left behind: ${leftovers}"
    else
        record OLMV1-009 FAIL "CRDs still present: ${left_crds:-none}; namespace kept=${ns_ok}; operator pods left: ${left_pods}; runtime-created CRDs: ${leftovers}"
    fi

    # --- 010: reinstall into the existing namespace ---
    ce_apply "$CE_NAME" "$VERSION" "$NS"
    if ce_wait_installed "$CE_NAME"; then
        apply_operand
        if [[ -n $PROFILE && -f ${PROFILE}/verify.sh ]]; then
            run_profile_script verify.sh reinstall || warn "operand not healthy after reinstall"
        fi
        record OLMV1-010 PASS "reinstalled into existing ${NS}"
    else
        record OLMV1-010 FAIL "Progressing=$(ce_cond "$CE_NAME" Progressing)"
    fi
    safe_uninstall "$CE_NAME"

    # --- 007: missing namespace reported on Progressing ---
    ce_apply "${CE_NAME}-badns" "$VERSION" "this-namespace-does-not-exist"
    if ce_wait_retrying "${CE_NAME}-badns" && ce_progressing_msg "${CE_NAME}-badns" | grep -q 'not found'; then
        record OLMV1-007 PASS "error on Progressing (not Installed): $(ce_progressing_msg "${CE_NAME}-badns")"
    else
        record OLMV1-007 FAIL "$(ce_cond "${CE_NAME}-badns" Progressing)"
    fi
    oc delete clusterextension "${CE_NAME}-badns" --ignore-not-found --wait >&2

    # --- 008: deprecated spec.serviceAccount is ignored with a warning ---
    local warnout
    warnout=$(cat <<EOF | oc apply -f - 2>&1
apiVersion: olm.operatorframework.io/v1
kind: ClusterExtension
metadata:
  name: ${CE_NAME}-sa
spec:
  namespace: ${NS}
  serviceAccount:
    name: does-not-exist-sa
  source:
    sourceType: Catalog
    catalog:
      packageName: ${PKG}
      version: "${VERSION}"
EOF
)
    if ce_wait_installed "${CE_NAME}-sa"; then
        record OLMV1-008 PASS "non-existent serviceAccount ignored; warning: $(grep -o 'spec.serviceAccount is deprecated[^.]*' <<<"$warnout" | head -1)"
    else
        record OLMV1-008 FAIL "$(ce_cond "${CE_NAME}-sa" Progressing)"
    fi
    safe_uninstall "${CE_NAME}-sa"

    # --- 005: no version resolves to the catalog's highest ---
    ce_apply "${CE_NAME}-noversion" - "$NS"
    if ce_wait_installed "${CE_NAME}-noversion"; then
        local got exp
        got=$(ce_version "${CE_NAME}-noversion"); exp=$(highest_version)
        if [[ -z $exp || $got == "$exp" ]]; then
            record OLMV1-005 PASS "resolved to ${got} (highest in catalog: ${exp:-unknown})"
        else
            record OLMV1-005 INFO "resolved to ${got}, highest in catalog ${exp}"
        fi
    else
        record OLMV1-005 FAIL "$(ce_cond "${CE_NAME}-noversion" Progressing)"
    fi
    safe_uninstall "${CE_NAME}-noversion"

    # --- 004: behaviour when spec.namespace is omitted ---
    # (a) namespace pre-exists -> OLM must not adopt it
    purge_leftovers keep-ns
    oc create ns "$NS" --dry-run=client -o yaml | oc apply -f - >&2
    ce_apply "${CE_NAME}-defaultns" "$VERSION" -
    sleep 20
    local collide=no s
    s=$(ce_cond "${CE_NAME}-defaultns" Progressing)
    grep -qiE 'ownership|already exists|collision' <<<"$s" && collide=yes
    oc delete clusterextension "${CE_NAME}-defaultns" --ignore-not-found --wait >&2
    # (b) namespace absent -> OLM creates and owns it
    purge_leftovers
    ce_apply "${CE_NAME}-defaultns" "$VERSION" -
    if ce_wait_installed "${CE_NAME}-defaultns"; then
        local dns owner nsdel=no
        dns=$(install_namespace "${CE_NAME}-defaultns")
        owner=""
        [[ -n $dns ]] && owner=$(oc get ns "$dns" -o jsonpath='{.metadata.labels.olm\.operatorframework\.io/owner-name}' 2>/dev/null)
        safe_uninstall "${CE_NAME}-defaultns"
        [[ -n $dns ]] && oc wait ns "$dns" --for=delete --timeout=180s >/dev/null 2>&1 && nsdel=yes
        record OLMV1-004 PASS "OLM-chosen namespace=${dns:-<unknown>} (owner-name=${owner:-none}; default request was ${NS}); pre-existing namespace rejected=${collide}; namespace deleted on uninstall=${nsdel}"
    else
        record OLMV1-004 FAIL "install without spec.namespace failed: $(ce_cond "${CE_NAME}-defaultns" Progressing)"
        safe_uninstall "${CE_NAME}-defaultns"
    fi
    purge_leftovers
}

# ================= console: OLMV1-011..013 (manual) =================
phase_console() {
    local url
    if [[ $PHASE == console ]]; then
        # Standalone run: guard before the first write, like the other
        # phases. -y skips only the confirmation prompt.
        existing_install_guard
        confirm_destructive
    fi
    # Install first so the console views have something to show; without an
    # installed extension the checks cannot be performed.
    oc create ns "$NS" --dry-run=client -o yaml | oc apply -f - >&2
    ce_apply "$CE_NAME" "$VERSION" "$NS"
    if ! ce_wait_installed "$CE_NAME"; then
        capture_failure_diagnostics olmv1-011-013
        record OLMV1-011..013 FAIL "could not install ${PKG} ${VERSION} for the console checks: $(ce_progressing_msg "$CE_NAME")"
        return 1
    fi
    url=$(oc whoami --show-console 2>/dev/null)
    log "Manual console checks (${PKG} ${VERSION} is installed as ${CE_NAME} in ${NS}):"
    log "  011  ${url}/k8s/cluster/olm.operatorframework.io~v1~ClusterExtension"
    log "  012  open ${CE_NAME}: expect Installed=True and Progressing=True/Succeeded (NOT False), plus version and namespace ${NS}"
    log "  013  ${url}/k8s/cluster/olm.operatorframework.io~v1~ClusterCatalog"
    if [[ $PHASE == console ]]; then
        record OLMV1-011..013 MANUAL "console URLs printed in run.log; ${CE_NAME} installed in ${NS} for the checks"
        if [[ -t 0 && $ASSUME_YES == false ]]; then
            read -r -p "Inspect the console now, then press Enter to uninstall (Ctrl+C to leave it installed) " _
            safe_uninstall "$CE_NAME"
            purge_leftovers
        else
            # Non-interactive (or -y): leave it installed so a human can still do
            # the checks; --phase cleanup removes it afterwards.
            warn "leaving ${CE_NAME} installed for the manual console checks - run --phase cleanup when done"
        fi
    elif [[ $PHASE == all && -t 0 && $ASSUME_YES == false ]]; then
        # Interactive full run: pause so the checks can actually be performed.
        record OLMV1-011..013 MANUAL "console URLs printed in run.log; inspect now; ${CE_NAME} installed in ${NS}"
        read -r -p "Inspect the console now, then press Enter to continue (Ctrl+C to leave it installed) " _
        safe_uninstall "$CE_NAME"
        purge_leftovers
    else
        # Non-interactive full run: the extension is removed before anyone can
        # look at the console, so do not present the URLs as available.
        record OLMV1-011..013 SKIPPED "not exercised in the non-interactive full run - run --phase console to perform the manual checks"
        safe_uninstall "$CE_NAME"
        purge_leftovers
    fi
}

# ================= upgrades: OLMV1-014..020 =================
ce_wait_version() { # name version timeout-seconds

    for _ in $(seq 1 $(( ${3:-180} / 3 ))); do
        [[ $(ce_version "$1") == "$2" ]] && return 0
        sleep 3
    done
    return 1
}

phase_upgrade() {
    [[ -n $FROM_VERSION ]] || { record OLMV1-014..020 SKIPPED "no previous version in the catalog; pass --from-version"; return 1; }
    purge_leftovers
    oc create ns "$NS" --dry-run=client -o yaml | oc apply -f - >&2
    CRD_SAFETY=None ce_apply "$CE_NAME" "$FROM_VERSION" "$NS"
    ce_wait_installed "$CE_NAME" || { record OLMV1-014..020 FAIL "could not install ${FROM_VERSION}"; return 1; }
    capture_owned_crds
    apply_operand
    run_profile_script verify.sh pre-upgrade || warn "operand not healthy before upgrade"

    # --- 015: off-graph jump under the default CatalogProvided policy ---
    if [[ $FROM_VERSION != "$VERSION" ]]; then
        oc patch clusterextension "$CE_NAME" --type=merge -p "{\"spec\":{\"source\":{\"catalog\":{\"version\":\"${VERSION}\"}}}}" >&2
        if ce_wait_retrying "$CE_NAME" && [[ $(ce_version "$CE_NAME") == "$FROM_VERSION" ]]; then
            record OLMV1-015 PASS "CatalogProvided blocked ${FROM_VERSION}->${VERSION}: $(ce_progressing_msg "$CE_NAME")"
        else
            ce_wait_installed "$CE_NAME"
            record OLMV1-015 INFO "${FROM_VERSION}->${VERSION} allowed by the catalog graph (now $(ce_version "$CE_NAME"))"
        fi
    else
        record OLMV1-015 SKIPPED "target and from versions are identical"
    fi

    # --- 014 / 018: in-graph upgrade with crdUpgradeSafety=None ---
    if [[ -n $IN_GRAPH_VERSION && $(ce_version "$CE_NAME") == "$FROM_VERSION" ]]; then
        oc patch clusterextension "$CE_NAME" --type=merge -p "{\"spec\":{\"source\":{\"catalog\":{\"version\":\"${IN_GRAPH_VERSION}\"}}}}" >&2
        if ce_wait_version "$CE_NAME" "$IN_GRAPH_VERSION" 180; then
            record OLMV1-014 PASS "${FROM_VERSION}->${IN_GRAPH_VERSION}; revisions: $(oc get clusterobjectset --no-headers 2>/dev/null | awk '{print $1":"$5}' | tr '\n' ' ')"
            record OLMV1-018 PASS "upgrade under crdUpgradeSafety None succeeded"
        else
            record OLMV1-014 FAIL "${FROM_VERSION}->${IN_GRAPH_VERSION} did not complete: $(ce_progressing_msg "$CE_NAME")"
        fi
    else
        record OLMV1-014 SKIPPED "no in-graph version between ${FROM_VERSION} and ${VERSION}"
    fi

    # --- 016 / 017: SelfCertified jump + Strict CRD safety ---
    if [[ $(ce_version "$CE_NAME") != "$VERSION" ]]; then
        oc patch clusterextension "$CE_NAME" --type=merge -p "{\"spec\":{\"install\":{\"preflight\":{\"crdUpgradeSafety\":{\"enforcement\":\"Strict\"}}},\"source\":{\"catalog\":{\"upgradeConstraintPolicy\":\"SelfCertified\",\"version\":\"${VERSION}\"}}}}" >&2
        if ce_wait_version "$CE_NAME" "$VERSION" 300; then
            record OLMV1-016 PASS "SelfCertified jump to ${VERSION} succeeded"
            record OLMV1-017 INCONCLUSIVE "Strict did not block: the bundle's CRD changes are compatible; a negative test needs a bundle with a breaking CRD change"
        else
            local p
            p=$(ce_cond "$CE_NAME" Progressing)
            if grep -qi crd <<<"$p"; then
                record OLMV1-017 PASS "Strict blocked the upgrade: $(ce_progressing_msg "$CE_NAME")"
                oc patch clusterextension "$CE_NAME" --type=merge -p '{"spec":{"install":{"preflight":{"crdUpgradeSafety":{"enforcement":"None"}}}}}' >&2
                if ce_wait_version "$CE_NAME" "$VERSION" 300; then
                    record OLMV1-016 PASS "SelfCertified + None reached ${VERSION}"
                else
                    record OLMV1-016 FAIL "$(ce_progressing_msg "$CE_NAME")"
                fi
            else
                record OLMV1-016 FAIL "$p"
            fi
        fi
    else
        record OLMV1-016 INFO "already on ${VERSION}; SelfCertified jump not exercised"
        record OLMV1-017 INCONCLUSIVE "needs an upgrade attempt with a breaking CRD change to test"
    fi

    # --- 020: operator and operand healthy after the upgrade ---
    local summary ready=true
    summary=$(operator_status_summary)
    operator_ready 300s || ready=false
    if ! $ready; then
        capture_failure_diagnostics olmv1-020
        record OLMV1-020 FAIL "operator NOT ready (${summary}) at $(ce_version "$CE_NAME")"
    elif [[ -n $PROFILE && -f ${PROFILE}/verify.sh ]]; then
        if run_profile_script verify.sh post-upgrade; then
            record OLMV1-020 PASS "operator ready (${summary}) at $(ce_version "$CE_NAME"); profile verify.sh passed"
        else
            capture_failure_diagnostics olmv1-020
            record OLMV1-020 FAIL "operator ready (${summary}) at $(ce_version "$CE_NAME"); profile verify.sh failed"
        fi
    else
        record OLMV1-020 PASS "operator ready (${summary}) at $(ce_version "$CE_NAME"); operand verification unavailable (no profile verify.sh)"
    fi

    # --- 019: downgrade is rejected ---
    local cur
    cur=$(ce_version "$CE_NAME")
    oc patch clusterextension "$CE_NAME" --type=merge -p "{\"spec\":{\"source\":{\"catalog\":{\"upgradeConstraintPolicy\":\"CatalogProvided\",\"version\":\"${FROM_VERSION}\"}}}}" >&2
    if [[ $cur == "$FROM_VERSION" ]]; then
        record OLMV1-019 SKIPPED "already on ${FROM_VERSION}; nothing to downgrade"
    elif ce_wait_retrying "$CE_NAME" && [[ $(ce_version "$CE_NAME") == "$VERSION" ]]; then
        record OLMV1-019 PASS "downgrade rejected on Progressing: $(ce_progressing_msg "$CE_NAME")"
    else
        record OLMV1-019 FAIL "installed=$(ce_version "$CE_NAME") $(ce_cond "$CE_NAME" Progressing)"
    fi
    oc patch clusterextension "$CE_NAME" --type=merge -p "{\"spec\":{\"source\":{\"catalog\":{\"version\":\"${VERSION}\"}}}}" >&2
    safe_uninstall "$CE_NAME"
    purge_leftovers
}

# ================= olm-0to1 migration CLI: OLMV1-023..026 =================
# Build migrate-operators-v0-to-v1 from operator-framework/olm-0to1. The
# project is still evolving, so build from HEAD of main rather than pinning
# a release. Prints the binary path, or nothing on failure.
build_migration_cli() {
    local dir="${EVIDENCE_DIR}/olm-0to1"
    local bin="${dir}/bin/migrate-operators-v0-to-v1"
    if [[ -x $bin ]]; then printf '%s\n' "$bin"; return 0; fi
    if ! command -v git >/dev/null 2>&1 || ! command -v go >/dev/null 2>&1 || ! command -v make >/dev/null 2>&1; then
        warn "git, a recent Go toolchain and make are required to build the olm-0to1 migration CLI"
        return 1
    fi
    rm -rf "$dir"
    git clone --depth 1 https://github.com/operator-framework/olm-0to1 "$dir" >&2 \
        || { warn "could not clone operator-framework/olm-0to1"; return 1; }
    git -C "$dir" rev-parse HEAD >"${EVIDENCE_DIR}/olm-0to1-commit.txt" 2>/dev/null || true
    (cd "$dir" && make build) >&2 \
        || { warn "could not build migrate-operators-v0-to-v1 (olm-0to1 needs a recent Go toolchain)"; return 1; }
    [[ -x $bin ]] || { warn "build did not produce ${bin}"; return 1; }
    printf '%s\n' "$bin"
}

# 023-026: migrate a fresh OLMv0 install with the olm-0to1 CLI.
run_olm_0to1_checks() {
    local mig csv crs
    mig=$(build_migration_cli)
    if [[ -z $mig ]]; then
        record OLMV1-023..026 BLOCKED "could not build migrate-operators-v0-to-v1 from operator-framework/olm-0to1 (needs git, a recent Go toolchain and make); see run.log"
        return 0
    fi
    log "olm-0to1 CLI: ${mig} (commit $(cat "${EVIDENCE_DIR}/olm-0to1-commit.txt" 2>/dev/null || echo unknown))"

    # Give the CLI a fresh OLMv0 installation to migrate.
    purge_leftovers
    csv=$(install_olmv0) || { record OLMV1-023..026 FAIL "OLMv0 install of ${VERSION} did not succeed"; return 1; }
    log "OLMv0 install for the CLI migration succeeded (CSV ${csv})"
    capture_owned_crds
    apply_operand
    run_profile_script verify.sh pre-migration || warn "operand not healthy under OLMv0"
    # Snapshot operand identities before the migration so preservation can be
    # verified per object afterwards.
    local pre_crs pre_count
    pre_crs=$(operand_cr_rows)
    pre_count=$(printf '%s\n' "$pre_crs" | sed '/^$/d' | wc -l | tr -d ' ')

    # check exits 0 even for an ineligible operator, so eligibility must be
    # read from the structured output, not the exit code.
    if "$mig" check "$PKG" -n "$NS" --output jsonl >"${EVIDENCE_DIR}/olm-0to1-check.txt" 2>&1; then
        local eligibility status reason
        eligibility=$(jq -r 'select(.type=="check") | [.data.status, (.data.reason // "")] | @tsv' "${EVIDENCE_DIR}/olm-0to1-check.txt" 2>/dev/null | tail -1)
        status=${eligibility%%$'\t'*}; reason=${eligibility#*$'\t'}
        case "$status" in
            Eligible)
                record OLMV1-023 PASS "migrate-operators-v0-to-v1 check: ${PKG} eligible to migrate (olm-0to1-check.txt)"
                ;;
            "")
                record OLMV1-023 FAIL "could not determine eligibility from olm-0to1-check.txt (no structured check result)"
                ;;
            *)
                record OLMV1-023 FAIL "migrate-operators-v0-to-v1 check: ${PKG} not eligible: ${status}${reason:+ - }${reason} (olm-0to1-check.txt)"
                ;;
        esac
    else
        record OLMV1-023 FAIL "migrate-operators-v0-to-v1 check failed (olm-0to1-check.txt): $(tail -n 1 "${EVIDENCE_DIR}/olm-0to1-check.txt")"
    fi
    if "$mig" convert "$PKG" -n "$NS" --dry-run >"${EVIDENCE_DIR}/olm-0to1-convert-dryrun.txt" 2>&1; then
        record OLMV1-024 PASS "convert --dry-run previewed the migration (olm-0to1-convert-dryrun.txt)"
    else
        record OLMV1-024 FAIL "convert --dry-run failed (olm-0to1-convert-dryrun.txt): $(tail -n 1 "${EVIDENCE_DIR}/olm-0to1-convert-dryrun.txt")"
    fi
    if "$mig" convert "$PKG" -n "$NS" --ce-name "$CE_NAME" --backup "${EVIDENCE_DIR}/olm-0to1-backup" >"${EVIDENCE_DIR}/olm-0to1-convert.txt" 2>&1 \
        && ce_wait_installed "$CE_NAME" 300s; then
        record OLMV1-025 PASS "convert migrated ${PKG} to ClusterExtension ${CE_NAME}: Installed $(ce_version "$CE_NAME") (olm-0to1-convert.txt)"
    else
        capture_failure_diagnostics olmv1-025
        record OLMV1-025 FAIL "convert did not result in an Installed ClusterExtension (olm-0to1-convert.txt): $(tail -n 1 "${EVIDENCE_DIR}/olm-0to1-convert.txt")"
    fi
    crs=$(operand_cr_rows | wc -l | tr -d ' ')
    local missing_cr=0
    if [[ -n $pre_crs ]]; then
        local ccrd cns cname
        while IFS='|' read -r ccrd cns cname; do
            [[ -z $cname ]] && continue
            oc get "$ccrd" "$cname" ${cns:+-n "$cns"} >/dev/null 2>&1 || missing_cr=$((missing_cr + 1))
        done <<<"$pre_crs"
    fi
    if ! operator_ready 180s; then
        record OLMV1-026 FAIL "operator deployments not ready after the CLI migration"
    elif [[ $pre_count -gt 0 && $missing_cr -gt 0 ]]; then
        record OLMV1-026 FAIL "operator ready but ${missing_cr}/${pre_count} pre-migration operand CR(s) missing after the CLI migration"
    elif [[ $pre_count -gt 0 ]]; then
        record OLMV1-026 PASS "operator ready after the CLI migration; all ${pre_count} pre-migration operand CR(s) still present"
    elif [[ -n $PROFILE && -f ${PROFILE}/operand.yaml && $crs -eq 0 ]]; then
        record OLMV1-026 FAIL "operator ready but no operand CRs present after the CLI migration"
    else
        record OLMV1-026 PASS "operator ready after the CLI migration; operand preservation unverified (no operand CRs before conversion)"
    fi
    run_profile_script verify.sh post-migration || warn "operand not healthy after the CLI migration"

    safe_uninstall "$CE_NAME"
    oc delete operatorgroup -n "$NS" --all --ignore-not-found >&2 2>/dev/null || true
    oc delete subscription "$PKG" -n "$NS" --ignore-not-found >&2 2>/dev/null || true
    purge_leftovers
}

# ================= migration: OLMV1-021..028 =================
phase_migration() {
    [[ -n $CHANNEL ]] || die "cannot derive an OLMv0 channel for ${VERSION}; pass --channel"
    purge_leftovers

    local csv
    csv=$(install_olmv0) || { record OLMV1-021 FAIL "OLMv0 install of ${VERSION} did not succeed"; return 1; }
    log "OLMv0 install succeeded (CSV ${csv})"
    capture_owned_crds
    apply_operand
    run_profile_script verify.sh pre-migration || warn "operand not healthy under OLMv0"

    local bdir="${EVIDENCE_DIR}/migration-backup"
    if ! backup_operand_crs "$bdir"; then
        record OLMV1-021 FAIL "operand CR backup incomplete - aborting migration before any deletion"
        return 1
    fi
    # Delete only the CRs recorded in the verified backup; objects created
    # after the backup must not be removed - they have no recoverable copy.
    delete_backed_up_operand_crs "$bdir" || warn "backed-up operand CRs did not delete under OLMv0"

    oc delete subscription "$PKG" -n "$NS" >&2
    oc delete csv "$csv" -n "$NS" >&2
    oc delete operatorgroup -n "$NS" --all >&2
    local d
    while read -r d; do
        [[ -z $d ]] && continue
        oc wait "deploy/${d#*/}" -n "${d%/*}" --for=delete --timeout=180s >/dev/null 2>&1 || true
    done < <(operator_deployments)

    # As most migrations are attempted: create the ClusterExtension straight
    # away. OLMv1 uses collisionProtection=Prevent and will not adopt the
    # objects OLMv0 left behind.
    ce_apply "$CE_NAME" "$VERSION" "$NS"
    if ce_wait_installed "$CE_NAME" 120s; then
        record OLMV1-021-DIRECT PASS "OLMv1 adopted the OLMv0 leftovers without intervention"
    else
        # Phases reconcile in order, so later phases can surface new collisions
        # once earlier ones clear: delete what is reported, repeat.
        local coll res grp nsp name all=""
        for _ in 1 2 3 4 5; do
            coll=$(oc get clusterobjectset -o json 2>/dev/null | jq -r '.items[].status.observedPhases[]?.objectDetails[]?|select(.messages[]?|test("collision"))|[.resource,(.group//""),(.namespace//""),.name]|join("|")' | sort -u)
            [[ -z $coll ]] && break
            all+="${coll}"$'\n'
            # "|" not tab: read collapses consecutive IFS-whitespace, losing the empty namespace.
            while IFS='|' read -r res grp nsp name; do
                [[ -z $name ]] && continue
                oc delete "${res}${grp:+.$grp}" "$name" ${nsp:+-n "$nsp"} --ignore-not-found --wait --timeout=180s >&2
            done <<<"$coll"
            ce_wait_installed "$CE_NAME" 60s && break
        done
        sort -u <<<"$all" | sed '/^$/d' >"${EVIDENCE_DIR}/migration-collisions.txt"
        record OLMV1-021-DIRECT FAIL "ObjectCollision on OLMv0 leftovers (deleted): $(sort -u <<<"$all" | awk -F'|' 'NF{printf "%s/%s ",$1,$4}')"
    fi
    if ! ce_wait_installed "$CE_NAME" 300s; then
        capture_failure_diagnostics olmv1-021
        record OLMV1-021 FAIL "ClusterExtension not Installed: $(ce_progressing_msg "$CE_NAME")"
        return 1
    fi
    local restored=true
    restore_operand_crs "$bdir" || restored=false
    local post_ok=true post_note="operand verification unavailable (no profile verify.sh)"
    if ! $restored; then
        # Do not tear down the migration target: the backup and the installed
        # extension are the only recovery path for the failed restore. The flag
        # also keeps a full run from continuing into phase_cleanup.
        RESTORE_FAILED=true
        record OLMV1-021 FAIL "ClusterExtension Installed $(ce_version "$CE_NAME") in ${NS}, but operand CR restoration from backup failed"
        record OLMV1-022 FAIL "operand CR restoration from backup failed; CRs restored=${restored}; CRs present: $(operand_cr_rows | wc -l | tr -d ' ')"
        # Shell-quote the values so the printed commands can be pasted as is.
        local bdir_q cleanup_cmd
        printf -v bdir_q '%q' "$bdir"
        printf -v cleanup_cmd '%q ' "${SCRIPT_DIR}/validate-olmv1.sh" --package "$PKG" --namespace "$NS" \
            --name "$CE_NAME" ${PROFILE:+--profile "$PROFILE"} --phase cleanup --evidence-dir "$EVIDENCE_DIR"
        cat >&2 <<EOF
OPERAND RESTORATION FAILED - leaving ${CE_NAME} installed and keeping the backup at ${bdir}.
To finish the restoration manually:
  1. Inspect what failed:  inspect the apply errors above; the backup objects are in ${bdir}/*.json
  2. Re-apply the backup:  for f in ${bdir_q}/*.json; do jq -c '.[]' "\$f" | while IFS= read -r obj; do printf '%s\n' "\$obj" | oc apply -f -; done; done
  3. Check each CR is back: for f in ${bdir_q}/*.json; do jq -c '.[]|{kind,name:.metadata.name,ns:.metadata.namespace}' "\$f"; done
  4. Once the operand CRs are restored and the operator is healthy, clean up with:
       ${cleanup_cmd% }
Do NOT run --phase cleanup until the operand CRs are restored; it deletes them.
EOF
        return 1
    fi
    if [[ -n $PROFILE && -f ${PROFILE}/verify.sh ]]; then
        if run_profile_script verify.sh post-migration; then
            post_note="profile verify.sh passed"
        else
            post_ok=false; post_note="profile verify.sh failed"
        fi
    fi
    record OLMV1-021 PASS "ClusterExtension Installed $(ce_version "$CE_NAME") in ${NS} after removing colliding objects; operand CRs restored from backup"

    # --- 022: operand still healthy / data preserved ---
    if $post_ok; then
        record OLMV1-022 PASS "${post_note}; CRs present: $(operand_cr_rows | wc -l | tr -d ' ')"
    else
        record OLMV1-022 FAIL "${post_note}; CRs restored=${restored}; CRs present: $(operand_cr_rows | wc -l | tr -d ' ')"
    fi

    # --- 027: AllNamespaces install has no OperatorGroup / targetNamespaces ---
    local og target
    og=$(oc get operatorgroup -n "$NS" --no-headers 2>/dev/null | wc -l | tr -d ' ')
    target=$(oc get deploy -n "$NS" -o jsonpath='{range .items[*]}{.spec.template.metadata.annotations.olm\.targetNamespaces}{"\n"}{end}' 2>/dev/null | sed '/^$/d' | head -1)
    if [[ $og == 0 && -z $target ]]; then
        record OLMV1-027 PASS "no OperatorGroup, no olm.targetNamespaces restriction (AllNamespaces)"
    else
        record OLMV1-027 FAIL "operatorgroups=${og} targetNamespaces='${target}'"
    fi

    # --- 028: ClusterExtension namespace matches the OLMv0 namespace ---
    if [[ $(oc get clusterextension "$CE_NAME" -o jsonpath='{.spec.namespace}') == "$NS" ]]; then
        record OLMV1-028 PASS "ClusterExtension spec.namespace matches the OLMv0 namespace ${NS}"
    else
        record OLMV1-028 FAIL "OLMv0 namespace ${NS} vs ClusterExtension $(oc get clusterextension "$CE_NAME" -o jsonpath='{.spec.namespace}')"
    fi
    safe_uninstall "$CE_NAME"
    purge_leftovers

    # --- 023-026: the same migration through the olm-0to1 CLI ---
    run_olm_0to1_checks
}

# ================= cleanup =================
phase_cleanup() {
    require_reachable_cluster
    # Discover the package's owned CRDs before any cleanup removes the
    # installation metadata (ClusterObjectSets / CSVs) they are derived from;
    # works with a fresh evidence directory, no prior run required.
    capture_owned_crds
    release_orphaned_finalizers
    local c
    for c in "$CE_NAME" "${CE_NAME}-badpkg" "${CE_NAME}-badns" "${CE_NAME}-sa" "${CE_NAME}-noversion" "${CE_NAME}-defaultns"; do
        safe_uninstall "$c" || true
    done
    release_orphaned_finalizers
    if [[ -n ${NS:-} ]]; then
        oc delete subscription "$PKG" -n "$NS" --ignore-not-found >&2 2>/dev/null || true
        oc get csv -n "$NS" -o name 2>/dev/null | grep -F "$PKG" | xargs -r oc delete -n "$NS" >&2 || true
        oc delete operatorgroup -n "$NS" --all --ignore-not-found >&2 2>/dev/null || true
        # OLMv0 leaves its CRD and cluster roles behind; OLMv1 never owned them.
        if ! oc get clusterextension -o json 2>/dev/null | jq -e --arg p "$PKG" '.items[]|select(.spec.source.catalog.packageName==$p)' >/dev/null; then
            while read -r c; do
                [[ -z $c ]] && continue
                oc delete crd "$c" --ignore-not-found --wait --timeout=180s >&2 || true
            done < <(owned_crds)
        fi
    fi
    purge_leftovers
    oc delete clustercatalog "${CE_NAME}-catalog" --ignore-not-found >&2
}

# ================= report =================
write_report() {
    local f="${EVIDENCE_DIR}/report.md"
    {
        echo "# OLMv1 lifecycle validation - ${PKG}"
        echo
        echo "Cluster: $(awk -F'\t' '$1=="cluster_version"{print $2}' "${EVIDENCE_DIR}/cluster.tsv" 2>/dev/null), featureSet $(awk -F'\t' '$1=="feature_set"{print $2}' "${EVIDENCE_DIR}/cluster.tsv" 2>/dev/null)  "
        echo "Namespace: ${NS}; ClusterExtension: ${CE_NAME}"
        echo "Bundles: from ${FROM_VERSION:-?}, in-graph ${IN_GRAPH_VERSION:-?}, target ${VERSION:-?}. Date: $(date -u +%F)"
        echo
        echo "| ID | Result | Notes |"
        echo "|----|--------|-------|"
        sort -V "$RESULTS" | awk -F'\t' '{gsub(/\|/,"\\|",$3); printf "| %s | %s | %s |\n",$1,$2,$3}'
    } >"$f"
    log "report: $f"
}

trap 'stop_pf; write_report' EXIT

case "$PHASE" in
    preflight) phase_preflight;;
    catalog)   require_reachable_cluster; phase_catalog;;
    install)   phase_preflight; phase_catalog; phase_install;;
    console)   require_reachable_cluster; phase_catalog; phase_console;;
    upgrade)   phase_preflight; phase_catalog; phase_upgrade;;
    migration) phase_preflight; phase_catalog; phase_migration;;
    cleanup)   phase_cleanup;;
    all)       phase_preflight; phase_catalog; phase_install; phase_console; phase_upgrade; phase_migration
               if $RESTORE_FAILED; then
                   warn "skipping cleanup: operand CR restoration failed - follow the recovery steps above"
               else
                   phase_cleanup
               fi;;
    *) usage; die "unknown phase ${PHASE}";;
esac
