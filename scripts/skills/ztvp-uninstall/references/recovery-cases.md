# ZTVP uninstall recovery cases

Read this when the helper reports a blocker or the administrator asks what to do after an interrupted run. Use [`docs/uninstall.md`](../../../../docs/uninstall.md) for the full workflow and command syntax.

## Saved plan and operation state

- A plan is a private live inventory, not a pre-install baseline.
- Before creating another plan, check whether the current uninstall already has a saved plan or an active helper process. Do not overwrite a plan used by an active uninstall.
- `uninstall` starts the ordered deletion. `resume` continues a started, incomplete deletion with the original plan and digest. Never run either command concurrently with another helper for the same Pattern.
- If Pattern deletion has begun, do not create a new plan or restart `uninstall`. If the process has stopped, inspect the live state and use `resume` with the same plan and digest.
- If an `oc` write timed out, its result may be uncertain. Inspect the live state before retrying; never replay a write blindly.

## ACS SecurityPolicy finalizer

- The helper removes tracked ACS policies through the Argo sequence so ACS Central can process their controller finalizers. Do not pre-delete policies from Central while their Argo Application can reconcile them again.
- If an exact `SecurityPolicy` remains deleting with its ACS finalizer, check the connected Central instance, cluster, filters, and administrator permissions. Remove the policy through Central only when the ACS administrator confirms that the exact object is ZTVP-owned.
- If no matching policy is visible, ask an ACS administrator to confirm the correct Central and whether a matching record exists. Do not remove the Kubernetes finalizer while that is uncertain.
- Only when an ACS administrator confirms there is no matching Central record may the cluster administrator use `force-finalizer` with `--allow-controller-finalizer-removal` and `--confirm-acs-policy-absent-from-central`. This bypasses controller cleanup and requires separate authorization. Verify Central afterward, then resume with the same plan and digest.
- The helper's `verify` command checks Kubernetes resources; it does not query ACS Central.

## API access expires

The helper may pause for re-login in an interactive terminal. Have the administrator authenticate in another terminal to the same API server without sharing credentials. If a write result was uncertain, inspect the live state and continue with `resume` only after identifying which step took effect.

## Other blockers

- **Pattern recreates a child Application:** Do not delete it manually again. Use the helper's ordered workflow and resume the in-progress plan.
- **Completed Tekton pods retain PVCs:** Review the exact completed pods in the plan. The optional flag applies only to those pods. Active PipelineRuns remain blockers.
- **NooBaa cleanup:** The helper changes the cleanup policy only for the NooBaa resource recorded in the reviewed plan.
- **Older or shared tracked resources:** Creation time alone does not prove ownership. Use acknowledgement options only after reviewing and confirming the exact resources.
- **Trust references:** Clear Proxy/Image trust only with the explicit option and after the plan confirms the source names and installation-owned ConfigMaps. Without a baseline, unknown earlier values cannot be restored.
- **Dedicated Argo CD:** Remove it only when the plan confirms it is dedicated and no unrelated Applications use it.
- **Controller finalizers:** Do not strip ACS, RHTAS, workload identity, or Compliance finalizers generically. Diagnose the owning controller and use only a documented, resource-specific helper recovery.
- **OLM or shared resources remain:** The helper can retain CRDs and shared operators. Do not remove them manually to make verification appear clean; report why they remain.
- **Replacement source CSV remains:** Run `resume --force` with the same plan and digest. The helper removes a replacement only when the saved package identifies a unique post-Pattern CSV, no Subscription or target Application references it, its Deployment owner UID matches, and its owned CRDs have no custom resources. Verification reports replacement CSVs that remain; ambiguous or still-used operators are retained.

## Reporting

Give a concise status: whether the Pattern and target Applications remain, whether a helper process is active, the exact blocker, the next safe command, retained shared or OLM resources, and whether ACS Central needs an independent check. Do not include credentials, Secret values, kubeconfig content, or the private plan.
