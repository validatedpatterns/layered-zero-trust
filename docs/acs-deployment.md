# Red Hat Advanced Cluster Security in ZTVP

ZTVP consumes the shared `acs` Helm chart through one Argo CD Application named `acs` in `vp-gitops`. The Application deploys Central, a local SecuredCluster, and the four ZTVP policies into `stackrox`. The RHACS Operator Subscription remains in `values-hub.yaml`.

ACS is enabled by default. To install ZTVP without its ACS component, set all three existing `disabled` flags in `values-hub.yaml` to `true` before installation:

```yaml
clusterGroup:
  namespaces:
    stackrox:
      disabled: true
  subscriptions:
    rhacs-operator:
      disabled: true
  applications:
    acs:
      disabled: true
```

The cluster-group chart omits the ACS Application, RHACS Subscription, stackrox Namespace and its OperatorGroup. Other enabled ZTVP Applications remain present. Set all three flags to `false` to include ACS in a new installation.

These flags select components for installation; they are not an ACS uninstall procedure. Existing ACS resources on a reused cluster need separate ownership-aware cleanup. The shared Keycloak realm and generated Vault inputs still contain predefined ACS identity settings, which do not require a running ACS service. RHACS Argo health scripts do not require RHACS custom resources to exist.

`overrides/values-acs.yaml` holds resource sizing, Secret references, Keycloak settings, and policy scopes. The Application overrides supply the cluster name, UI hostname, and OIDC issuer. The Application pins the `acs` chart to version `0.1.0` from `https://charts.validatedpatterns.io`. This version must be published before adopting this configuration.

| Setting | Location |
| --- | --- |
| RHACS operator channel | `clusterGroup.subscriptions.rhacs-operator` in `values-hub.yaml` |
| Chart source and version | `clusterGroup.applications.acs` in `values-hub.yaml` |
| Component configuration | `overrides/values-acs.yaml` |
| ACS administrator source | `values-secret.yaml.template` and the ACS override file |
| Keycloak client and realm | `charts/rh-keycloak/values.yaml` |
| Issuer certificate trust | ZTVP certificate configuration |

The Central CR remains `stackrox-central-services`. The SecuredCluster CR remains `stackrox-secured-cluster-services`. Existing policy names, Secret references, and effective resources are preserved. Current RHACS stores Central data through `central.db.persistence` and scanner data through `central.scannerV4.db.persistence`. The former `central.persistence` field is obsolete and did not control storage in RHACS 4.11. Inspect actual PVC names and sizes before changing storage settings.

| Wave within the ACS Application | Resources |
| --- | --- |
| 32 | Bootstrap configuration, ServiceAccount, and namespaced RBAC |
| 36 | Optional ExternalSecrets |
| 41 | Central |
| 43 | Local cluster registration job |
| 44 | OIDC reconciliation job |
| 46 | SecuredCluster and ConsoleLink |
| 51 | SecurityPolicy resources |

The parent Application places ACS at wave 41. Component waves run within that Application. Bootstrap waits for authenticated Central availability and has finite deadlines. The operator must establish its CRDs before ACS resources can be created. The chart uses the supported `password` Secret input and operator-managed authentication processing, replacing the custom htpasswd job.

ZTVP uses one Argo CD instance, so `main.gitops.customHealthChecks` in `values-global.yaml` passes RHACS health checks to the patterns operator during bootstrap. The matching checks under `clusterGroup.argoCD.resourceHealthChecks` apply when the framework creates a separate cluster-group Argo CD instance. Both require deployed, available Central and SecuredCluster operands and policies accepted by Central. They report terminal operator failures as Degraded and prevent later waves inside the ACS Application from advancing on an unready operand. Re-run the bootstrap when changing `main.gitops` settings; ordinary chart synchronization does not configure the shared Argo CD instance.

Before the first sync, run the shared chart's `scripts/check_prerequisites.py --context YOUR_CONTEXT --namespace stackrox --policies`. RHACS 4.11.9 rejects Central/SecuredCluster resources when default `admin` or `edit` roles inherit write access to these APIs through OLM. Follow [RHSB-2026-022](https://access.redhat.com/security/vulnerabilities/RHSB-2026-022) for a supported OCP update and OLM aggregation configuration. Give trusted GitOps automation explicit ACS API permissions before disabling aggregation. The chart's `docs/prerequisites.md` explains the check and provides namespaced RBAC. This cluster-wide configuration belongs to installation prerequisites; the ACS chart does not silently change it. A resource already marked `Tainted` needs deliberate recovery, not an ordinary resync or automatic deletion of Central data.

The passthrough route carries sensor communication. The reencrypt route supplies the browser UI at `central.<localClusterDomain>`. The sensor endpoint defaults to `central-stackrox.<localClusterDomain>:443`. An explicit `securedCluster.centralEndpoint` takes precedence. The OIDC job discovers the actual UI route and verifies Central TLS through the public CA from `central-tls`. Central must trust the Keycloak issuer through ZTVP's certificate integration.

The administrator input remains `central-admin-htpasswd` with key `password`. The OIDC client input remains `keycloak-acs-client` with key `secret`. ZTVP currently shares the ACS Vault password property with its Keycloak ACS client and ACS user. Separating those credentials requires coordinated updates to the Keycloak values and secret template.

When rotating the administrator password, update its Vault source and wait for ESO to refresh the input Secret, then commit a new `central.customize.annotations.acs.validatedpatterns.io/password-revision` marker in the ACS values. RHACS 4.11.9 required an explicit Central reconciliation in the lab before the new Secret value changed API authentication. Confirm new-password acceptance and old-password rejection. This may roll operator-managed workloads; the chart no longer patches generated htpasswd data.

The generic chart's existing-Secret profile also supports rotation by switching `central.adminPassword.secretName` to a separately provisioned Secret, retaining the old Secret until authentication and Application health are verified. That rotation and rollback sequence passed on RHACS 4.11.9. ZTVP's Vault/ESO flow above remains a separate live test; account for its shared Keycloak credential before changing the Vault source.

Local registration uses a Cluster Registration Secret, or CRS. A new CRS allows one registration and expires after one hour by default. Complete existing TLS enrollment material is retained. The job does not revoke unrelated registrations. If interrupted after Central creates a CRS, a later attempt can generate a separately named, short-lived CRS. Remote clusters need their own registration material through their selected delivery mechanism.

OIDC reconciliation manages the exact `OIDC` provider and maps `roles=acs-admin` to `Admin`. It records managed state in `acs-oidc-state`, retries partial failures, and updates changed credentials or mappings. Setting `oidc.enabled: false` stops reconciliation and retains the provider. Set `oidc.providerEnabled: false` to disable the provider through continued reconciliation.

All four policies remain scoped to `qtodo` and `qtodo-db`. Runtime policies retain pod-kill enforcement. Missing ingress and egress NetworkPolicy policies remain alerts. Set `policies.items.<resource-name>.spec.disabled: true` to retain and disable a policy. Set `enabled: false` to remove its Kubernetes resource from the desired configuration. Central's Config as Code controller processes the deletion finalizer and must remain available while policies are removed.

For development, use the cluster-group multi-source mechanism to fetch the chart from a tested Git revision. Supply an override such as the following after the commit is available remotely.

```yaml
clusterGroup:
  applications:
    acs:
      repoURL: https://github.com/validatedpatterns/acs-chart.git
      chart: null
      path: .
      chartVersion: REPLACE_WITH_TESTED_COMMIT
```

The cluster-group renderer uses `chartVersion` for the chart source revision and keeps a separate pattern Git source for values files. Verify both sources in the generated Application. The permanent consumer configuration should use the published package.

For an existing installation, transfer ownership before applying the new layout.

1. Save Application specifications, Git revisions, CR identities, PVC inventory, enrollment information, and a supported Central backup.
2. Stage the new configuration and retain the previous source for rollback. Pause automated reconciliation of both the parent and the three ACS child Applications.
3. Remove the old Applications through a non-cascading Argo CD deletion. Confirm their CRs, Secrets, policies, and PVCs remain present. Disabling automated pruning alone does not prevent Application finalizer deletion.
4. Sync the new `acs` Application against the preserved resource identities. Verify tracking annotations and resolve stale ownership or shared-resource restrictions.
5. Confirm Central data, enrollment, policies, and SSO before restoring automation.

Rollback requires the corresponding ownership transfer back to the old Applications and their preserved source. A Git revert alone does not address deletion finalizers or incompatible operator/database changes.

After a fresh installation, inspect the Application, workloads, jobs, storage, and policies.

```bash
oc get applications.argoproj.io acs -n vp-gitops
oc get central,securedcluster,securitypolicy -n stackrox
oc get deployments,daemonsets,jobs,pvc -n stackrox
oc get routes -n stackrox
```

Confirm successful bootstrap jobs, ready Central/scanners, and a healthy sensor reported by Central. Verify a controlled image scan, Keycloak login with the expected role, accepted policies, and runtime enforcement using disposable test workloads. Include an out-of-scope control namespace. Verify missing ingress and egress NetworkPolicy alerts separately. Repeat synchronization three times and confirm stable enrollment, provider identities, and data.

The chart repository contains a read-only `scripts/validate_cluster.py` helper and rendering/API reconciliation tests. Readiness checks complement image scanning, user login, policy enforcement, and cross-cluster enrollment tests. Record chart and pattern commits together with OCP and RHACS versions.

The former `charts/acs-central`, `charts/acs-policies`, and `charts/acs-secured-cluster` directories have been replaced by the external chart. Retain the pre-migration Git revision and a supported Central backup for rollback; follow the ownership-transfer procedure above when changing an existing installation.
