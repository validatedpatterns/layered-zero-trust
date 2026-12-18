#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
script="$repo/charts/olm-hardening/files/disable-role-aggregation.sh"

# Mock the API responses and log any attempted write. No cluster is needed.
oc() {
  case "$1 $2" in
    'get clusterversion') printf '%s\n' "$versions" ;;
    'api-resources --api-group=operators.coreos.com') printf '%s\n' "$api" ;;
    'explain olmconfig.spec.features.roleAggregation.disable') return "$schema_status" ;;
    'get olmconfig') printf '%s\n' "$disabled" ;;
    'patch olmconfig')
      [[ "$*" == 'patch olmconfig cluster --type=merge -p {"spec":{"features":{"roleAggregation":{"disable":true}}}}' ]]
      echo 'PATCH'
      ;;
    *) echo "Unexpected oc call: $*" >&2; return 1 ;;
  esac
}
export -f oc
export api=olmconfigs.operators.coreos.com schema_status=0 disabled=false

check() {
  local expected="$1" write="$2" output status=0
  output=$(bash "$script" 2>&1) || status=$?
  if [[ "$status" != "$expected" ||
        ( "$write" == yes && "$output" != *PATCH* ) ||
        ( "$write" == no && "$output" == *PATCH* ) ]]; then
    printf 'Unexpected result for history "%s" (exit %s):\n%s\n' "$versions" "$status" "$output" >&2
    exit 1
  fi
}

export versions
for versions in '' 4.20.49 4.21.45 4.22.25 4.22.26-rc.0 4.23.99 5.0.3; do
  check 0 no
done
for versions in 4.12.106 4.14.81 4.16.79 4.18.64 4.19.59 4.20.50 4.21.46 4.22.26 4.22.27 5.0.4; do
  check 0 yes
done

versions='4.22.26 4.22.25' check 0 yes
versions=4.22.26 api='' check 0 no
versions=4.22.26 schema_status=1 check 1 no
versions=4.22.26 disabled=true check 0 no
echo 'OLM hardening tests passed.'
