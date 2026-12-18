#!/usr/bin/env bash
set -euo pipefail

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
echo "OLMv0 role aggregation is disabled in OLMConfig/cluster."
