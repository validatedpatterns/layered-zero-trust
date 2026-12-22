#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
script="$repo/charts/olm-hardening/files/disable-role-aggregation.sh"

# Mock the API responses. State variables are exported so the mocks see
# them. No cluster is needed. MOCK_PENDING holds "name|labels" lines for
# named role lookups and is flipped to MOCK_PENDING_AFTER on sleep to
# simulate delayed OLM reconciliation. MOCK_RULES holds
# "role|groups|resources|verbs" lines for residual reporting.
oc() {
  case "$1" in
    get)
      case "$2" in
        clusterversion) printf '%s\n' "$MOCK_VERSIONS" ;;
        olmconfig)
          case "$*" in
            *'roleAggregation.disable'*) printf '%s\n' "$MOCK_DISABLED" ;;
            *enableAPIs*) printf '%s' "$MOCK_EXCEPTIONS" ;;
          esac
          ;;
        csv)
          if [[ "${MOCK_CSV_FAIL:-0}" == 1 ]]; then return 2; fi
          printf '%s' "$MOCK_CRDS"
          ;;
        clusterrole)
          case "$3" in
            -l)
              case "$*" in
                *aggregate-to-edit*) printf '%s' "$MOCK_LABELED_EDIT" ;;
                *aggregate-to-admin*) printf '%s' "$MOCK_LABELED_ADMIN" ;;
              esac
              ;;
            *)
              case "$*" in
                *'.metadata.labels'*)
                  entry=$(grep -m1 "^$3|" <<< "$MOCK_PENDING" || true)
                  printf '%s' "${entry#*|}"
                  ;;
                *'.rules'*)
                  grep "^$3|" <<< "$MOCK_RULES" | cut -d'|' -f2- || true
                  ;;
              esac
              ;;
          esac
          ;;
      esac
      ;;
    api-resources) printf '%s\n' "$MOCK_API" ;;
    explain) return "${MOCK_SCHEMA_STATUS:-0}" ;;
    patch)
      [[ "$*" == 'patch olmconfig cluster --type=merge -p {"spec":{"features":{"roleAggregation":{"disable":true}}}}' ]]
      echo PATCH
      ;;
    *) echo "Unexpected oc call: $*" >&2; return 1 ;;
  esac
}
sleep() { MOCK_PENDING="$MOCK_PENDING_AFTER"; }
export -f oc sleep
export MOCK_API=olmconfigs.operators.coreos.com MOCK_SCHEMA_STATUS=0 MOCK_DISABLED=false \
  MOCK_EXCEPTIONS='' MOCK_CRDS='' MOCK_LABELED_EDIT='' MOCK_LABELED_ADMIN='' MOCK_RULES='' \
  MOCK_PENDING='' MOCK_PENDING_AFTER='' MOCK_CSV_FAIL=0

check() {
  local expected="$1" write="$2" pattern="${3:-}" output status=0
  output=$(bash "$script" 2>&1) || status=$?
  if [[ "$expected" == nonzero ]]; then
    if [[ "$status" == 0 ]]; then
      printf 'Expected a nonzero exit but the script succeeded:\n%s\n' "$output" >&2
      exit 1
    fi
    expected=$status
  fi
  if [[ "$status" != "$expected" ||
        ( "$write" == yes && "$output" != *PATCH* ) ||
        ( "$write" == no && "$output" == *PATCH* ) ]]; then
    printf 'Unexpected result for history "%s" (exit %s):\n%s\n' "$MOCK_VERSIONS" "$status" "$output" >&2
    exit 1
  fi
  if [[ -n "$pattern" ]]; then
    if [[ "$pattern" == '!'* ]]; then
      if [[ "$output" == *"${pattern#!}"* ]]; then
        printf 'Output unexpectedly contains "%s":\n%s\n' "${pattern#!}" "$output" >&2
        exit 1
      fi
    elif [[ "$output" != *"$pattern"* ]]; then
      printf 'Output is missing "%s":\n%s\n' "$pattern" "$output" >&2
      exit 1
    fi
  fi
}

export MOCK_VERSIONS

# --- Version gate -----------------------------------------------------------
for MOCK_VERSIONS in '' 4.20.49 4.21.45 4.22.25 4.22.26-rc.0 4.23.99 5.0.3; do
  check 0 no
done
for MOCK_VERSIONS in 4.12.106 4.14.81 4.16.79 4.18.64 4.19.59 4.20.50 4.21.46 4.22.26 4.22.27 5.0.4; do
  check 0 yes 'verified'
done

MOCK_VERSIONS='4.22.26 4.22.25'
check 0 yes 'verified'
MOCK_VERSIONS=4.22.26
MOCK_API=''
check 0 no
MOCK_API=olmconfigs.operators.coreos.com
MOCK_SCHEMA_STATUS=1
check 1 no
MOCK_SCHEMA_STATUS=0
MOCK_DISABLED=true
check 0 no 'verified'
MOCK_DISABLED=false

# --- Convergence verification ----------------------------------------------
export MOCK_VERSIONS=4.22.26
export VERIFY_TIMEOUT_SECONDS=10
LABELED_EDIT=$'centrals.platform.stackrox.io-v1alpha1-edit|{"rbac.authorization.k8s.io/aggregate-to-edit":"true"}'
MOCK_CRDS=$'centrals.platform.stackrox.io|v1alpha1|Central\nsecuredclusters.platform.stackrox.io|v1alpha1|SecuredCluster'

# Delayed reconciliation: labels disappear after the first poll
MOCK_PENDING=$LABELED_EDIT
MOCK_PENDING_AFTER=''
check 0 yes 'verified'

# Timeout: labels never disappear and the job fails with the role listed
MOCK_PENDING=$LABELED_EDIT
MOCK_PENDING_AFTER=$LABELED_EDIT
VERIFY_TIMEOUT_SECONDS=0
export VERIFY_TIMEOUT_SECONDS
check 1 yes 'centrals.platform.stackrox.io-v1alpha1-edit'
VERIFY_TIMEOUT_SECONDS=10
export VERIFY_TIMEOUT_SECONDS

# enableAPIs exceptions are exempt from verification
MOCK_EXCEPTIONS=$'platform.stackrox.io|Central'
MOCK_PENDING=$LABELED_EDIT
MOCK_PENDING_AFTER=$LABELED_EDIT
VERIFY_TIMEOUT_SECONDS=0
export VERIFY_TIMEOUT_SECONDS
check 0 yes 'verified'
MOCK_PENDING=$'securedclusters.platform.stackrox.io-v1alpha1-edit|{"rbac.authorization.k8s.io/aggregate-to-edit":"true"}'
MOCK_PENDING_AFTER=$MOCK_PENDING
check 1 yes 'securedclusters.platform.stackrox.io-v1alpha1-edit'
VERIFY_TIMEOUT_SECONDS=10
export VERIFY_TIMEOUT_SECONDS

# Read-only discovery roles are never flagged (OLM keeps them aggregated)
MOCK_PENDING=$'centrals.platform.stackrox.io-v1alpha1-crdview|{"rbac.authorization.k8s.io/aggregate-to-view":"true"}'
MOCK_PENDING_AFTER=$MOCK_PENDING
check 0 yes 'verified'
MOCK_PENDING=''
MOCK_PENDING_AFTER=''

# --- Residual exposure reporting (informational, never gating) -------------
unset VERIFY_TIMEOUT_SECONDS

# Operator-shipped labeled role with write access on an owned CRD
MOCK_CRDS=$'certificates.cert-manager.io|v1|Certificate\nissuers.cert-manager.io|v1|Issuer'
MOCK_LABELED_EDIT='clusterrole.rbac.authorization.k8s.io/cert-manager-edit'
MOCK_RULES=$'cert-manager-edit|["cert-manager.io"]|["certificates","issuers"]|["create","delete"]|'
check 0 yes 'residual aggregated write access: ClusterRole/cert-manager-edit'

# Wildcard grants are detected as residual exposure
MOCK_RULES=$'cert-manager-edit|["*"]|["*"]|["*"]|'
check 0 yes 'residual'

# Read-only grants on owned CRDs are not reported
MOCK_RULES=$'cert-manager-edit|["cert-manager.io"]|["certificates"]|["get","list","watch"]|'
check 0 yes '!residual'

# Roles granting write outside owned CRD groups are not reported
MOCK_LABELED_EDIT=''
MOCK_LABELED_ADMIN='clusterrole.rbac.authorization.k8s.io/registry-editor'
MOCK_RULES=$'registry-editor|["image.openshift.io"]|["imagestreams"]|["create"]|'
check 0 yes '!residual'

# The default edit/admin roles are aggregation targets, not sources
MOCK_LABELED_ADMIN='clusterrole.rbac.authorization.k8s.io/edit'
MOCK_RULES=$'edit|["cert-manager.io"]|["certificates"]|["create"]|'
check 0 yes '!residual'

# --- API failures -----------------------------------------------------------
MOCK_CSV_FAIL=1
export MOCK_CSV_FAIL
check nonzero yes

echo 'OLM hardening tests passed.'
