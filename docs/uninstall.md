# Uninstalling Layered Zero Trust

This procedure removes a Layered Zero Trust Validated Pattern (ZTVP) installation from an OpenShift cluster. The helper inventories the live installation, checks its deployed Git source, removes the Pattern-managed Argo CD Applications in reverse sync-wave order, and verifies the resulting cluster state.

Run the commands from the root of the Layered Zero Trust repository. The automation is [`scripts/ztvp_uninstall.py`](../scripts/ztvp_uninstall.py); its implementation is split into modules under `scripts/ztvp_uninstall_modules/`.

## Requirements and limits

- Cluster-admin access to the target OpenShift cluster through the `oc` CLI.
- Python 3.10 or newer and Git. Install Python dependencies with `python3 -m pip install -r scripts/requirements.txt`.
- Patterns Operator 0.0.84 or newer, with its CSV in the `Succeeded` phase.
- Read access to the repository and commit recorded by the live root Application.

A pre-install baseline is not required. The helper creates a private inventory of the currently installed Pattern and uses it to guide cleanup. Without a baseline, it cannot restore unknown earlier values or prove that every shared resource was created by ZTVP. The final report must identify retained or ambiguous resources; do not describe the result as an exact return to the cluster's pre-install state.

The Pattern Operator coordinates removal of the root and child Applications. Cluster-wide framework operators, shared platform resources, and OLM-owned CRDs may remain. The helper does not delete CRDs, infer ownership from age alone, or remove external resources such as identity-provider registrations or an external registry. Back up application data that must survive; deleting a Pattern-managed namespace can delete its PVCs and application data.

Feature variants and local values change the installed components. Use the deployed Git commit and live inventory as the source of truth rather than assuming the default component set.

## Protect the inventory

The generated plan contains private cluster, Git, resource, namespace, and UID metadata. Keep it in a location accessible only to the administrator, outside source control. The helper creates the file with restrictive permissions. Do not attach or paste the plan or raw cluster logs into tickets, chat, or external services. Never share credentials, Secret payloads, or kubeconfig contents.

## 1. Check the target cluster

Use the administrator's existing `oc` login and confirm the active identity and API server:

```sh
oc whoami
oc whoami --show-server
oc get patterns.gitops.hybrid-cloud-patterns.io -A
```

If the login has expired, authenticate again to the same API server before proceeding. Do not provide access tokens to an assistant or include them in a command transcript.

## 2. Create and review a live plan

Choose the Pattern name and namespace from the live cluster. Set `PLAN_FILE` to a private file path that is not tracked by Git:

```sh
PATTERN_NAME="layered-zero-trust"
PATTERN_NAMESPACE="patterns-operator"
PLAN_FILE=/path/to/private/ztvp-uninstall-plan.json
python3 scripts/ztvp_uninstall.py plan \
  --pattern "$PATTERN_NAME" \
  --namespace "$PATTERN_NAMESPACE" \
  --output "$PLAN_FILE"
```

These are the ZTVP defaults. If the installation uses a custom Pattern name or namespace, replace them with the exact values shown by the cluster inventory command above.

Plan creation is read-only. It records the Pattern and Application identities, deployed source revision, enabled Applications, resource ownership evidence, possible blockers, shared objects, trust references, and OLM state. It prints a digest used to confirm later commands. A non-zero plan result can indicate blockers; review them and resolve them before starting deletion.

Review the plan before proceeding:

1. Confirm the Pattern, namespace, cluster, Git source, and deployed commit are the intended installation.
2. Review enabled child Applications and the proposed reverse sync-wave order. Optional features and custom values can change this list.
3. Resolve blockers and review shared or older tracked resources. Creation time alone does not prove ownership. Use explicit acknowledgement options only for resources that have been confirmed to belong to this installation.
4. Review any optional cleanup actions, including clearing ZTVP trust references or removing a dedicated Argo CD instance. Those actions require their corresponding explicit options.
5. Confirm no required data or workloads will be lost with the target namespaces and PVCs.

If the plan is wrong or incomplete, stop and correct the source or inventory before uninstalling. Do not create a new plan after Pattern deletion has started; continue with the saved plan instead.

## 3. Start the uninstall

Copy at least the first 12 characters of the plan digest printed by the helper:

```sh
python3 scripts/ztvp_uninstall.py uninstall \
  --plan "$PLAN_FILE" \
  --confirm-digest "replace-with-at-least-12-digest-characters"
```

The helper freezes automatic sync where required, removes target child Applications in reverse sync-wave order, then allows the Pattern Operator to remove the root Application and Pattern. Do not manually delete Pattern-owned Applications, subscriptions, namespaces, or resources while this sequence is running; controllers can recreate them or lose the ownership information needed for safe cleanup.

Some installations need additional, reviewed options:

- `--allow-older-tracked-resources` permits pruning resources that are still tracked by the target Applications but predate the Pattern. Use it only after reviewing the exact resources in the plan and confirming they belong to this installation.
- `--clear-ztvp-trust` removes populated Proxy/Image trust references and matching installation-owned CA ConfigMaps only when the plan proves the names and ownership conditions.
- `--remove-dedicated-argocd` removes the dedicated Argo CD instance after its target Applications are gone. Use it only when the plan confirms it is dedicated and no unrelated Applications depend on it. Removing its namespace when ownership is uncertain requires the separate namespace-ownership acknowledgement.
- `--confirm-dedicated-argocd-namespace-ownership` confirms that an otherwise-empty dedicated Argo CD namespace belongs to this installation even when it predates the Pattern. Use it only when the administrator can confirm that ownership.
- `--delete-completed-tekton-pods` removes only the completed Tekton pods listed as blockers. Active PipelineRuns remain blockers.
- `--force` enables only the helper's documented, guarded recovery paths. It is not a general bypass for ownership checks, finalizers, or blockers.

Do not add optional flags automatically. Review the plan and intended impact first.

## 4. Resume an interrupted uninstall

Do not run a second helper process while one is active. If a run exits after deletion has started, inspect the live state and resolve its blocker, then continue with the same private plan and digest:

```sh
python3 scripts/ztvp_uninstall.py resume \
  --plan "$PLAN_FILE" \
  --confirm-digest "replace-with-at-least-12-digest-characters"
```

If API access expires, log in again to the same cluster in another terminal. The helper can pause for this in interactive use. If a write timed out and its result is uncertain, inspect the live object before retrying; do not blindly repeat a write. Use `resume` only after confirming the previous action's state.

### ACS SecurityPolicy finalizer

The helper removes Pattern-managed ACS policies through the normal Argo sequence while ACS Central is available to process their finalizers. Do not pre-delete policies from Central while their Argo Application is active; Git reconciliation can recreate them.

If an inventoried `SecurityPolicy` remains deleting with an ACS finalizer beyond the helper's timeout threshold, the helper stops and reports the exact resource. Keep the finalizer while the ACS controller is expected to process it. Check the matching ACS Central instance, cluster selection, filters, and administrator permissions. If the exact ZTVP-owned policy appears in the connected Central, remove it there and allow the Kubernetes resource to disappear. Never delete a similarly named system policy.

If the policy is not visible in Central, ask an ACS administrator to confirm that the correct Central was checked and whether a matching record exists. Only when the administrator confirms that this exact policy has no matching Central record may a cluster administrator use the helper's guarded finalizer recovery:

```sh
python3 scripts/ztvp_uninstall.py force-finalizer \
  --plan "$PLAN_FILE" \
  --confirm-digest "replace-with-at-least-12-digest-characters" \
  --resource "SecurityPolicy/<namespace>/<policy-name>" \
  --finalizer securitypolicies.config.stackrox.io/finalizer \
  --allow-controller-finalizer-removal \
  --confirm-acs-policy-absent-from-central
```

This bypasses ACS controller cleanup. The helper checks the saved cluster, plan digest, UID, Argo tracking ID, deletion timestamp, exact finalizer, and minimum deletion age. It cannot query Central; the acknowledgement records the administrator's confirmation. After the exact Kubernetes object is gone, check Central again and continue with `resume` using the same plan and digest. The `verify` command does not query ACS Central.

### Replacement source CSV after cleanup

An operator may replace an OLM ClusterServiceVersion (CSV) after the original inventory was captured. If verification reports a replacement source CSV, run `resume --force` with the same plan and digest:

```sh
python3 scripts/ztvp_uninstall.py resume \
  --plan "$PLAN_FILE" \
  --confirm-digest "replace-with-at-least-12-digest-characters" \
  --force
```

The helper removes a replacement only when it is the unique post-Pattern CSV for a package in the saved plan, has no matching Subscription or target Application, its Deployment owner UID matches the CSV, and its owned CRDs contain no custom resources. It records the replacement identity and evidence before asking OLM to remove it. Ambiguous or still-used operators are retained for review. Run `verify` again afterward.

## 5. Verify the result

After the helper completes, verify with the same plan:

```sh
python3 scripts/ztvp_uninstall.py verify --plan "$PLAN_FILE"
```

The report checks the Pattern, target Applications, inventoried Argo resources, trust references and ConfigMaps, source Subscriptions and CSVs (including replacement versions), and any selected dedicated Argo CD cleanup. Exit status `0` means no inventoried target residue remains; protected shared resources may still be present and are reported. Exit status `2` means review the remaining inventory. Exit status `1` indicates an inventory or execution error.

The helper intentionally preserves shared platform resources and does not delete CRDs. OLM may retain APIs or operators when another Subscription, custom resource, or cluster consumer remains. Report these retained items and why they remain. Verify ACS Central separately with its administrator before describing ACS policy cleanup as complete.

## Optional AI-assisted operation

The repository includes the `ztvp-uninstall` assistant skill at [`scripts/skills/ztvp-uninstall/SKILL.md`](../scripts/skills/ztvp-uninstall/SKILL.md). In an assistant that supports repository skills, install or make that folder available using the assistant's documented skill mechanism, then invoke `$ztvp-uninstall`. The skill guides discovery, plan review, blocker recovery, resume, and verification; the Python helper remains the authority for cluster changes.

The packaged skill was scanned with [Cisco AI Defense's skill-scanner](https://github.com/cisco-ai-defense/skill-scanner) and returned **SAFE** with zero findings.

The skill uses the administrator's existing `oc` login. It must not request or expose passwords, tokens, kubeconfig contents, Secret payloads, or private plan files. A live uninstall requires the administrator's explicit authorization; optional force or finalizer recovery requires authorization for that specific action.
