#!/usr/bin/env bash
set -euo pipefail

owned_crds() {
  # One "name|version|kind" line per CRD owned by an installed OLMv0
  # operator. Empty output means there is nothing to verify yet.
  oc get csv -A -l '!olm.copiedFrom' -o jsonpath=\
'{range .items[*]}{range .spec.customresourcedefinitions.owned[*]}{.name}{"|"}{.version}{"|"}{.kind}{"\n"}{end}{end}'
}

enable_api_exceptions() {
  # CRDs listed in enableAPIs keep their aggregation on purpose and are
  # exempt from verification.
  oc get olmconfig cluster -o jsonpath=\
'{range .spec.features.roleAggregation.enableAPIs[*]}{.group}{"|"}{.kind}{"\n"}{end}'
}

is_write() {
  [[ "$1" == *'"create"'* || "$1" == *'"update"'* || "$1" == *'"patch"'* ||
     "$1" == *'"delete"'* || "$1" == *'"deletecollection"'* || "$1" == *'"*"'* ]]
}

collect_pending() {
  # OLM generates <crd>-<version>-(edit|admin) roles for every owned CRD.
  # Roles created after the patch never receive the aggregation labels,
  # so only roles that already exist and are still labeled are pending.
  local exceptions crds crdname crdversion crdkind crdgroup
  exceptions=$(enable_api_exceptions)
  crds=$(owned_crds)
  while IFS='|' read -r crdname crdversion crdkind; do
    [[ -n "$crdname" ]] || continue
    crdgroup=${crdname#*.}
    if [[ -n "$exceptions" ]] && grep -Fxq "$crdgroup|$crdkind" <<< "$exceptions"; then
      continue
    fi
    for suffix in edit admin; do
      local role="$crdname-$crdversion-$suffix"
      local labels
      labels=$(oc get clusterrole "$role" --ignore-not-found -o jsonpath='{.metadata.labels}')
      [[ -n "$labels" ]] || continue
      if [[ "$labels" == *'"rbac.authorization.k8s.io/aggregate-to-edit":"true"'* ||
            "$labels" == *'"rbac.authorization.k8s.io/aggregate-to-admin":"true"'* ]]; then
        echo "$role"
      fi
    done
  done <<< "$crds"
}

report_residual() {
  # Informational only. Operator-provided ClusterRoles with aggregation
  # labels baked into their CSV RBAC are outside the reach of the
  # OLMConfig patch and converge only when the affected operator ships
  # a fix (see the operator-specific RHSB-2026-022 advisories). Read-only
  # discovery permissions that OLM intentionally keeps aggregated are
  # never reported here because only write verbs are matched.
  local labeled name rules groups resources verbs
  local crds crdname crdgroup crdplural
  labeled=$({
    oc get clusterrole -l 'rbac.authorization.k8s.io/aggregate-to-edit=true' -o name
    oc get clusterrole -l 'rbac.authorization.k8s.io/aggregate-to-admin=true' -o name
  } | sort -u)
  [[ -n "$labeled" ]] || return 0
  crds=$(owned_crds)
  [[ -n "$crds" ]] || return 0
  while read -r name; do
    name=${name##*/}
    [[ -n "$name" ]] || continue
    # The default roles carry their own aggregation labels and merely
    # hold the aggregated result, they are not a source of exposure.
    [[ "$name" == edit || "$name" == admin || "$name" == view ]] && continue
    rules=$(oc get clusterrole "$name" -o jsonpath=\
'{range .rules[*]}{.apiGroups}{"|"}{.resources}{"|"}{.verbs}{"\n"}{end}')
    while IFS='|' read -r groups resources verbs; do
      is_write "$verbs" || continue
      while IFS='|' read -r crdname _crdversion _crdkind; do
        [[ -n "$crdname" ]] || continue
        crdgroup=${crdname#*.}
        crdplural=${crdname%%.*}
        if [[ ( "$groups" == *"\"$crdgroup\""* || "$groups" == *'"*"'* ) &&
              ( "$resources" == *"\"$crdplural\""* || "$resources" == *'"*"'* ) ]]; then
          echo "INFO: residual aggregated write access: ClusterRole/$name still grants write on $crdplural.$crdgroup through the default admin/edit roles (operator-provided RBAC, unaffected by the OLMConfig patch)"
          break
        fi
      done <<< "$crds"
    done <<< "$rules"
  done <<< "$labeled"
}

verify_role_aggregation() {
  # Poll until OLM has stripped the aggregation labels from the roles it
  # generated for installed operators' CRDs. Fails closed after a bounded
  # timeout, reporting the roles that did not converge.
  local timeout=${VERIFY_TIMEOUT_SECONDS:-240}
  local waited=0 pending
  while :; do
    pending=$(collect_pending)
    if [[ -z "$pending" ]]; then
      break
    fi
    if (( waited >= timeout )); then
      echo "OLM-generated roles still carry aggregation labels after ${timeout}s:" >&2
      echo "$pending" >&2
      echo "Review operator reconciliation and the OLMConfig enableAPIs exceptions, then retry." >&2
      exit 1
    fi
    echo "Waiting for OLM to strip aggregation labels (${waited}/${timeout}s):"
    echo "$pending"
    sleep 5
    waited=$((waited + 5))
  done
  report_residual
}

# Do not use the desired release or Validated Patterns' major.minor value.
# The newest completed update is first in the filtered CVO history.
versions=$(oc get clusterversion version \
  -o jsonpath='{.status.history[?(@.state=="Completed")].version}')
read -r version _ <<< "$versions"

if [[ ! "$version" =~ ^([0-9]+\.[0-9]+)\.(0|[1-9][0-9]*)$ ]]; then
  echo "Skipping OLM hardening: no recognized completed OpenShift release (${version:-none})."
  exit 0
fi
stream=${BASH_REMATCH[1]}
patch=${BASH_REMATCH[2]}

# First compatible z-stream releases: https://access.redhat.com/kb/7151111
# Unlisted streams are intentionally not assumed to include the change.
case "$stream" in
  4.12) minimum=106 ;;
  4.14) minimum=81 ;;
  4.16) minimum=79 ;;
  4.18) minimum=64 ;;
  4.19) minimum=59 ;;
  4.20) minimum=50 ;;
  4.21) minimum=46 ;;
  4.22) minimum=26 ;;
  5.0) minimum=4 ;;
  *) minimum=-1 ;;
esac
if (( minimum < 0 || patch < minimum )); then
  echo "Skipping OLM hardening: OpenShift $version is not in a verified fixed release range."
  exit 0
fi

apis=$(oc api-resources --api-group=operators.coreos.com -o name)
if ! grep -Fxq olmconfigs.operators.coreos.com <<< "$apis"; then
  echo "Skipping OLM hardening: the OLMv0 configuration API is not served."
  exit 0
fi
oc explain olmconfig.spec.features.roleAggregation.disable --api-version=operators.coreos.com/v1 >/dev/null

# Patch only the disable flag. Do not manage the CVO object's lifecycle or
# overwrite existing enableAPIs exceptions and unrelated configuration.
disabled=$(oc get olmconfig cluster -o jsonpath='{.spec.features.roleAggregation.disable}')
if [[ "$disabled" != true ]]; then
  oc patch olmconfig cluster --type=merge \
    -p '{"spec":{"features":{"roleAggregation":{"disable":true}}}}'
fi

verify_role_aggregation
echo "OLMv0 role aggregation is disabled in OLMConfig/cluster and verified."
