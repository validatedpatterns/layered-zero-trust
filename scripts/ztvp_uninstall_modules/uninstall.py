"""Ordered Pattern deletion, recovery, and guarded finalizer operations."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import time
from typing import Any

from .common import (
    ACS_POLICY_STUCK_SECONDS,
    FORCE_MIN_DELETE_AGE_SECONDS,
    PRUNE_ANNOTATION,
    SYNC_OPTIONS_ANNOTATION,
    TRACKING_ANNOTATION,
    UninstallError,
    access_pause_total,
    all_inventory_resources,
    app_revision,
    ensure_cluster_access,
    get_cluster_context,
    is_protected_resource,
    iso_time,
    oc_json,
    oc_run,
    query_tracked_refs,
    read_plan,
    resource_ref,
    run,
    set_expected_cluster_context,
    write_private,
)
from .plan import discover_operator_resources


def ensure_recovery_inventory(plan: dict[str, Any], plan_path: pathlib.Path) -> None:
    recovered = discover_operator_resources(
        plan.get("olmSubscriptions", []),
        plan.get("resources", []),
        plan.get("pattern", {}).get("created", ""),
    )
    dynamic = plan.setdefault("execution", {}).setdefault("recoveryResources", [])
    known = {resource_ref(x): x for x in plan.get("operatorResources", []) + dynamic}
    changed = False
    for item in recovered:
        key = resource_ref(item)
        saved = known.get(key)
        if saved and saved.get("uid") == item.get("uid"):
            continue
        dynamic_index = next(
            (i for i, x in enumerate(dynamic) if resource_ref(x) == key), None
        )
        if dynamic_index is None:
            dynamic.append(item)
        else:
            dynamic[dynamic_index] = item
        known[key] = item
        changed = True
    if changed:
        write_private(plan_path, plan)


def validate_inventory_object(
    plan: dict[str, Any],
    item: dict[str, Any],
    meta: dict[str, Any],
    live_apps: list[dict[str, Any]] | None = None,
) -> None:
    if meta.get("uid") != item.get("uid"):
        raise UninstallError(
            f"Resource UID changed; refusing to act on {item['kind']} {item['name']}"
        )
    saved_tracking = item.get("trackingId", "")
    current_tracking = meta.get("annotations", {}).get(TRACKING_ANNOTATION, "")
    if current_tracking:
        if current_tracking != saved_tracking:
            raise UninstallError(
                f"Resource tracking ID changed; refusing to act on {item['kind']} {item['name']}"
            )
        return

    evidence = saved_tracking or item.get("ownershipEvidence", "")
    if not evidence or meta.get("creationTimestamp") != item.get("created"):
        raise UninstallError(
            f"Resource lacks enough saved ownership evidence: {item['kind']} {item['name']}"
        )
    if live_apps is None:
        live_apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    owners = set(item.get("owners", []))
    foreign_references = [
        f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
        for a in live_apps
        if f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
        not in owners
        and any(
            resource_ref(r) == resource_ref(item)
            for r in a.get("status", {}).get("resources", [])
        )
    ]
    if foreign_references:
        raise UninstallError(
            f"Resource is also listed by another Argo Application: {', '.join(foreign_references)}"
        )


def current_app_identity(plan: dict[str, Any]) -> None:
    pattern = plan["pattern"]
    current = oc_json(
        "get",
        "pattern.gitops.hybrid-cloud-patterns.io",
        pattern["name"],
        "-n",
        pattern["namespace"],
    )
    if current.get("metadata", {}).get("uid") != pattern["uid"]:
        raise UninstallError("Pattern UID changed since plan; rerun plan")
    context = get_cluster_context()
    if context != {k: plan["cluster"][k] for k in ("user", "server")}:
        raise UninstallError("Cluster user or API server changed since plan")
    apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    by_ref = {
        f"{a['metadata'].get('namespace')}/{a['metadata'].get('name')}": a for a in apps
    }
    for old in plan["applications"]:
        ref = f"{old['namespace']}/{old['name']}"
        fresh = by_ref.get(ref)
        if not fresh or fresh["metadata"].get("uid") != old["uid"]:
            raise UninstallError(f"Application identity changed since plan: {ref}")
        if app_revision(fresh, pattern["repo"], old["root"]) != old["revision"]:
            raise UninstallError(f"Application revision changed since plan: {ref}")


def object_ref(resource: dict[str, Any]) -> list[str]:
    kind_group = resource["kind"] + (
        "." + resource["group"] if resource.get("group") else ""
    )
    argv = [kind_group, resource["name"]]
    if resource.get("namespace"):
        argv += ["-n", resource["namespace"]]
    return argv


def current_metadata(resource: dict[str, Any]) -> dict[str, str]:
    key = resource_ref(resource)
    row = query_tracked_refs([resource]).get(key)
    if not row:
        raise UninstallError(
            f"Could not refresh UID for {resource['kind']} {resource['namespace']}/{resource['name']}"
        )
    return row


def protect_resources(plan: dict[str, Any]) -> list[dict[str, str]]:
    changed = []
    for item in plan["resources"]:
        if not is_protected_resource(item) or not item.get("present"):
            continue
        result = oc_run(
            ["oc", "get", *object_ref(item), "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            if "not found" in (result.stderr or "").lower():
                continue
            raise UninstallError(
                f"Could not inspect protected resource {item['kind']} {item['name']}"
            )
        meta = json.loads(result.stdout).get("metadata", {})
        if meta.get("uid") != item.get("uid") or meta.get("deletionTimestamp"):
            print(
                f"Leaving changed or already-deleting protected {item['kind']} "
                f"{item['namespace']}/{item['name']} untouched.",
                flush=True,
            )
            continue
        saved_tracking = item.get("trackingId", "")
        live_tracking = meta.get("annotations", {}).get(TRACKING_ANNOTATION, "")
        if saved_tracking and live_tracking and live_tracking != saved_tracking:
            print(
                f"Leaving protected {item['kind']} {item['namespace']}/{item['name']} "
                "with changed Argo ownership untouched.",
                flush=True,
            )
            continue
        options = [
            x.strip()
            for x in meta.get("annotations", {})
            .get(SYNC_OPTIONS_ANNOTATION, "")
            .split(",")
            if x.strip()
        ]
        if "Delete=false" not in options:
            options.append("Delete=false")
            run(
                [
                    "oc",
                    "annotate",
                    *object_ref(item),
                    f"{SYNC_OPTIONS_ANNOTATION}={','.join(options)}",
                    "--overwrite",
                ]
            )
            changed.append(
                {
                    "group": item["group"],
                    "kind": item["kind"],
                    "namespace": item["namespace"],
                    "name": item["name"],
                    "uid": item["uid"],
                }
            )
    return changed


def freeze_automatic_sync(plan: dict[str, Any]) -> list[str]:
    disabled = []
    for app in plan["applications"]:
        if not app.get("autoSync"):
            continue
        run(
            [
                "oc",
                "patch",
                "application.argoproj.io",
                app["name"],
                "-n",
                app["namespace"],
                "--type=merge",
                "-p",
                '{"spec":{"syncPolicy":{"automated":null}}}',
            ]
        )
        disabled.append(f"{app['namespace']}/{app['name']}")
    return disabled


def patch_noobaa(plan: dict[str, Any]) -> list[dict[str, str]]:
    patched = []
    for item in plan.get("noobaa", []):
        ref = next(
            (
                r
                for r in plan["resources"]
                if r["kind"] == "NooBaa"
                and r["name"] == item["name"]
                and r["namespace"] == item["namespace"]
            ),
            None,
        )
        if not ref or not ref.get("present") or ref["uid"] != item["uid"]:
            raise UninstallError(
                "NooBaa identity is not in the current Pattern inventory"
            )
        if item["allowNoobaaDeletion"] != "true":
            run(
                [
                    "oc",
                    "patch",
                    "NooBaa.noobaa.io",
                    item["name"],
                    "-n",
                    item["namespace"],
                    "--type=merge",
                    "-p",
                    '{"spec":{"cleanupPolicy":{"allowNoobaaDeletion":true}}}',
                ]
            )
            patched.append(
                {
                    "namespace": item["namespace"],
                    "name": item["name"],
                    "uid": item["uid"],
                }
            )
    return patched


def delete_completed_tekton_pods(plan: dict[str, Any], enabled: bool) -> list[str]:
    blockers = [
        x for x in plan["blockers"] if x["code"] == "completed_tekton_pod_pvc_blocker"
    ]
    pods = [pod for blocker in blockers for pod in blocker.get("pods", [])]
    if pods and not enabled:
        raise UninstallError(
            "Completed Tekton pods block a Pattern PVC; review the plan and use --delete-completed-tekton-pods"
        )
    deleted = []
    for pod in pods:
        state = run(
            [
                "oc",
                "get",
                "pod",
                pod["pod"],
                "-n",
                pod["namespace"],
                "-o",
                'jsonpath={.metadata.uid}{"|"}{.status.phase}',
            ],
            check=False,
        ).strip()
        if state != f"{pod['uid']}|{pod['phase']}" or pod["phase"] not in (
            "Succeeded",
            "Failed",
        ):
            raise UninstallError(
                f"Tekton pod changed or is not complete; leaving {pod['namespace']}/{pod['pod']}"
            )
        run(
            [
                "oc",
                "delete",
                "pod",
                pod["pod"],
                "-n",
                pod["namespace"],
                "--wait=true",
                "--timeout=120s",
            ]
        )
        deleted.append(f"{pod['namespace']}/{pod['pod']}[{pod['uid']}]")
    return deleted


def ensure_deletion_safe(
    plan: dict[str, Any],
    clear_trust: bool,
    allow_older_tracked: bool,
    delete_completed_pods: bool,
) -> None:
    blockers = [
        x
        for x in plan["blockers"]
        if not (
            delete_completed_pods and x["code"] == "completed_tekton_pod_pvc_blocker"
        )
    ]
    if blockers:
        codes = ", ".join(x["code"] for x in blockers)
        raise UninstallError(
            f"Plan contains blockers ({codes}); resolve them and rerun plan"
        )
    if plan["otherApplications"]:
        raise UninstallError(
            "Unrelated Argo Applications exist; review shared ownership before deleting this Pattern"
        )
    if plan["otherPatterns"]:
        raise UninstallError(
            "Other Pattern objects exist; review shared operators and GitOps consumers"
        )
    older_tracked = [
        r
        for r in plan["resources"]
        if r.get("preexistingCandidate") and not is_protected_resource(r)
    ]
    if older_tracked and not allow_older_tracked:
        sample = ", ".join(
            f"{r['kind']} {r['namespace']}/{r['name']}" for r in older_tracked[:5]
        )
        raise UninstallError(
            "Some Git-tracked resources predate the Pattern CR. Review them, then rerun with "
            f"--allow-older-tracked-resources if they belong to this installation: {sample}"
        )
    if clear_trust:
        for key, source_key in (("proxy", "proxy"), ("image", "image")):
            actual = plan["trust"][key]["currentName"]
            expected = plan["source"]["trustNames"].get(source_key)
            # An unset field has nothing to clear. Allow it while retaining the
            # ownership check for every populated field; clear_trust_and_owned_maps
            # already treats an unset live reference as a no-op.
            if actual and (not expected or actual != expected):
                raise UninstallError(
                    f"Cannot clear {key} trust: live name does not match the deployed source"
                )
        cms = {
            (x["namespace"], x["name"]): x for x in plan["trust"].get("configMaps", [])
        }
        populated_trust_names = [
            plan["source"]["trustNames"].get(source_key)
            for key, source_key in (("proxy", "proxy"), ("image", "image"))
            if plan["trust"][key]["currentName"]
        ]
        for name in populated_trust_names:
            matches = [
                x
                for x in cms.values()
                if x["name"] == name and x["namespace"] == "openshift-config"
            ]
            if len(matches) != 1 or not matches[0].get("uid"):
                raise UninstallError(
                    f"Expected exactly one recorded openshift-config/{name} ConfigMap"
                )
            created, pattern_created = iso_time(matches[0].get("created")), iso_time(
                plan["pattern"]["created"]
            )
            if not created or not pattern_created or created <= pattern_created:
                raise UninstallError(
                    f"Cannot prove openshift-config/{name} was created by this Pattern install"
                )


def acs_policy_delete_blocker(plan: dict[str, Any]) -> str | None:
    """Stop the cascade when an Argo-tracked ACS policy cannot finalize."""
    expected = {
        (item.get("namespace", ""), item.get("name", "")): item
        for item in plan.get("resources", [])
        if item.get("group") == "config.stackrox.io"
        and item.get("kind") == "SecurityPolicy"
    }
    if not expected:
        return None

    result = oc_run(
        ["oc", "get", "securitypolicies.config.stackrox.io", "-A", "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        return None
    try:
        policies = json.loads(result.stdout).get("items", [])
    except json.JSONDecodeError:
        return None

    now = dt.datetime.now(dt.timezone.utc)
    for policy in policies:
        meta = policy.get("metadata", {})
        key = (meta.get("namespace", ""), meta.get("name", ""))
        recorded = expected.get(key)
        deleted = iso_time(meta.get("deletionTimestamp"))
        finalizers = meta.get("finalizers", [])
        if (
            not recorded
            or not deleted
            or not finalizers
            or meta.get("uid") != recorded.get("uid")
        ):
            continue
        if (now - deleted).total_seconds() < ACS_POLICY_STUCK_SECONDS:
            continue

        log_result = oc_run(
            [
                "oc",
                "-n",
                "stackrox",
                "logs",
                "deploy/config-controller",
                "--since=15m",
                "--tail=500",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        known_error = "not externally managed and can be deleted only from central"
        diagnosis = "the ACS controller has not completed deletion"
        for line in reversed((log_result.stdout or "").splitlines()):
            if key[1] in line and known_error in line:
                diagnosis = (
                    "ACS config-controller says the policy is not externally managed "
                    "and can be deleted only from Central"
                )
                break
        age_seconds = int((now - deleted).total_seconds())
        return (
            f"ACS SecurityPolicy {key[0]}/{key[1]} (UID {meta['uid']}) has been deleting for "
            f"{age_seconds}s with finalizer(s) {', '.join(finalizers)}; {diagnosis}. "
            "Pattern deletion is already pending. Do not restart uninstall or make a new plan. "
            "Check the ACS Central instance connected to this cluster for this exact policy. "
            "If it is present and confirmed ZTVP-owned, delete it in Central and wait for "
            "this Kubernetes CR to disappear. "
            "If a similar entry is a system policy or ownership is unclear, leave it "
            "untouched and ask an ACS administrator to reconcile it. "
            "If it is absent, do not delete a system policy or strip the finalizer yet: "
            "confirm the Central endpoint, cluster selection, filters, and account "
            "permissions with an ACS administrator. "
            "If that administrator confirms no matching Central policy exists, follow "
            "the guarded ACS finalizer recovery in docs/uninstall.md. "
            "Once this CR is gone, continue with resume using the same plan and digest."
        )
    return None


def cleanup_deleting_acm_addon_work(
    plan: dict[str, Any], plan_path: pathlib.Path
) -> list[str]:
    """Delete only the ManifestWork owned by ACM's deleting local-cluster add-on."""
    expected_apps = {x["name"] for x in plan.get("source", {}).get("expectedApps", [])}
    if not {"acm", "acm-managed-clusters"}.issubset(expected_apps):
        return []
    mch = next(
        (
            r
            for r in plan.get("resources", [])
            if r["kind"] == "MultiClusterHub"
            and r["name"] == "multiclusterhub"
            and r["namespace"] == "open-cluster-management"
        ),
        None,
    )
    if not mch:
        return []
    mch_result = oc_run(
        [
            "oc",
            "get",
            "multiclusterhub.operator.open-cluster-management.io",
            mch["name"],
            "-n",
            mch["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if mch_result.returncode:
        return []
    live_mch = json.loads(mch_result.stdout)
    if live_mch.get("metadata", {}).get("uid") != mch["uid"] or not live_mch.get(
        "metadata", {}
    ).get("deletionTimestamp"):
        return []

    cluster_result = oc_run(
        [
            "oc",
            "get",
            "managedcluster.cluster.open-cluster-management.io",
            "local-cluster",
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if cluster_result.returncode:
        return []
    cluster = json.loads(cluster_result.stdout)
    cluster_meta = cluster.get("metadata", {})
    pattern_created = iso_time(plan["pattern"].get("created"))
    cluster_created = iso_time(cluster_meta.get("creationTimestamp"))
    if (
        not cluster_meta.get("deletionTimestamp")
        or not pattern_created
        or not cluster_created
        or cluster_created <= pattern_created
    ):
        return []
    cluster_list = run(
        [
            "oc",
            "get",
            "managedclusters.cluster.open-cluster-management.io",
            "-o",
            "custom-columns=NAME:.metadata.name",
            "--no-headers",
        ],
        check=False,
    )
    if {line.strip() for line in cluster_list.splitlines() if line.strip()} != {
        "local-cluster"
    }:
        return []

    addon_result = oc_run(
        [
            "oc",
            "get",
            "managedclusteraddon.addon.open-cluster-management.io",
            "config-policy-controller",
            "-n",
            "local-cluster",
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if addon_result.returncode:
        return []
    addon = json.loads(addon_result.stdout)
    addon_meta = addon.get("metadata", {})
    if not addon_meta.get("deletionTimestamp") or not any(
        o.get("kind") == "ClusterManagementAddOn"
        and o.get("name") == "config-policy-controller"
        for o in addon_meta.get("ownerReferences", [])
    ):
        return []
    addon_uid = addon_meta.get("uid", "")
    works = run(
        [
            "oc",
            "get",
            "manifestworks.work.open-cluster-management.io",
            "-n",
            "local-cluster",
            "-o",
            'jsonpath={range .items[*]}{.metadata.name}{"\\t"}{.metadata.uid}{"\\t"'
            '{range .metadata.ownerReferences[*]}{.uid}{","}{end}{"\\n"}{end}',
        ],
        check=False,
    )
    removed = []
    for line in works.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or addon_uid not in fields[2].split(","):
            continue
        # This is a normal delete of a dependent ManifestWork. Its own cleanup
        # finalizer remains in place to remove the addon payload from the hub.
        run(
            [
                "oc",
                "delete",
                "manifestwork.work.open-cluster-management.io",
                fields[0],
                "-n",
                "local-cluster",
                "--wait=false",
            ]
        )
        entry = {
            "namespace": "local-cluster",
            "name": fields[0],
            "uid": fields[1],
            "ownerUID": addon_uid,
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        plan.setdefault("execution", {}).setdefault(
            "cleanedACMManifestWorks", []
        ).append(entry)
        write_private(plan_path, plan)
        print(
            f"Requested normal cleanup of ACM add-on ManifestWork local-cluster/{fields[0]} (UID {fields[1]}).",
            flush=True,
        )
        removed.append(fields[0])
    return removed


def force_known_controller_finalizer(
    plan: dict[str, Any],
    plan_path: pathlib.Path,
    item: dict[str, Any],
    live: dict[str, Any],
) -> bool:
    """Release only known finalizers whose owning operator is already absent."""
    meta = live.get("metadata", {})
    finalizers = meta.get("finalizers", [])
    deleted = iso_time(meta.get("deletionTimestamp"))
    if (
        not deleted
        or (dt.datetime.now(dt.timezone.utc) - deleted).total_seconds()
        < FORCE_MIN_DELETE_AGE_SECONDS
    ):
        return False

    package = item.get("operatorPackage", "")
    expected_finalizers: set[str] = set()
    operator_namespaces: set[str] = set()
    if (
        item.get("kind") == "ProfileBundle"
        and item.get("group") == "compliance.openshift.io"
    ):
        package = package or "compliance-operator"
        expected_finalizers = {"profilebundle.finalizers.compliance.openshift.io"}
        operator_namespaces = {"openshift-compliance", "openshift-operators"}
        expected_apps = {
            x["name"] for x in plan.get("source", {}).get("expectedApps", [])
        }
        if "compliance-scanning" not in expected_apps:
            return False
    elif (
        item.get("kind") == "CertManager"
        and item.get("group") == "operator.openshift.io"
    ):
        package = package or "openshift-cert-manager-operator"
        expected_finalizers = {
            "cert-manager-operator.operator.openshift.io/cert-manager-controller-deployment",
            "cert-manager-operator.operator.openshift.io/cert-manager-cainjector-deployment",
            "cert-manager-operator.operator.openshift.io/cert-manager-webhook-deployment",
        }
        operator_namespaces = {
            "cert-manager",
            "cert-manager-operator",
            "openshift-operators",
        }
        expected_apps = {
            x["name"] for x in plan.get("source", {}).get("expectedApps", [])
        }
        if "rh-cert-manager" not in expected_apps:
            return False
    else:
        return False

    removable = [x for x in finalizers if x in expected_finalizers]
    if not removable:
        return False
    subscriptions = oc_json("get", "subscriptions.operators.coreos.com", "-A").get(
        "items", []
    )
    if any(x.get("spec", {}).get("name") == package for x in subscriptions):
        return False
    recorded_sub = next(
        (x for x in plan.get("olmSubscriptions", []) if x.get("package") == package),
        None,
    )
    if recorded_sub and recorded_sub.get("installedCSV") and recorded_sub.get("csvUID"):
        csv_result = oc_run(
            [
                "oc",
                "get",
                "clusterserviceversion.operators.coreos.com",
                recorded_sub["installedCSV"],
                "-n",
                recorded_sub["namespace"],
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if (
            csv_result.returncode == 0
            and csv_result.stdout.strip() == recorded_sub["csvUID"]
        ):
            return False
        if csv_result.returncode and "not found" not in csv_result.stderr.lower():
            return False
    deployment_terms = {
        "compliance-operator": ("compliance",),
        "openshift-cert-manager-operator": ("cert-manager",),
    }.get(package, ())
    deployments = oc_json("get", "deployments.apps", "-A").get("items", [])
    if any(
        x.get("metadata", {}).get("namespace") in operator_namespaces
        and any(
            term in x.get("metadata", {}).get("name", "").lower()
            for term in deployment_terms
        )
        for x in deployments
    ):
        return False

    validate_inventory_object(plan, item, meta)
    current = list(finalizers)
    removed = []
    for finalizer in removable:
        index = current.index(finalizer)
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": item["uid"]},
            {
                "op": "test",
                "path": "/metadata/deletionTimestamp",
                "value": meta["deletionTimestamp"],
            },
            {"op": "test", "path": "/metadata/finalizers", "value": current},
            {"op": "remove", "path": f"/metadata/finalizers/{index}"},
        ]
        run(["oc", "patch", *object_ref(item), "--type=json", "-p", json.dumps(patch)])
        current.pop(index)
        removed.append(finalizer)
    record = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "kind": item["kind"],
        "namespace": item["namespace"],
        "name": item["name"],
        "uid": item["uid"],
        "finalizers": removed,
        "operatorPackage": package,
        "controllerFinalizerRemoval": True,
        "note": (
            "Removed after confirming the source-managed operator Subscription, recorded "
            "CSV, and operator deployments were absent."
        ),
    }
    plan.setdefault("execution", {}).setdefault("forceFinalizerRemovals", []).append(
        record
    )
    write_private(plan_path, plan)
    print(
        f"Force recovery removed orphaned {item['kind']} finalizer(s): {', '.join(removed)}.",
        flush=True,
    )
    return True


def adopt_recreated_known_controller_resource(
    plan: dict[str, Any],
    plan_path: pathlib.Path,
    saved: dict[str, Any],
    live: dict[str, Any],
) -> dict[str, Any] | None:
    """Record a source-owned replacement CR only when its operator is conclusively gone."""
    if (
        saved.get("kind") == "CertManager"
        and saved.get("group") == "operator.openshift.io"
    ):
        package = "openshift-cert-manager-operator"
        expected_app = "rh-cert-manager"
        allowed_finalizers = {
            "cert-manager-operator.operator.openshift.io/cert-manager-controller-deployment",
            "cert-manager-operator.operator.openshift.io/cert-manager-cainjector-deployment",
            "cert-manager-operator.operator.openshift.io/cert-manager-webhook-deployment",
        }
        operator_namespaces = {
            "cert-manager",
            "cert-manager-operator",
            "openshift-operators",
        }
        deployment_terms = ("cert-manager",)
    elif (
        saved.get("kind") == "ProfileBundle"
        and saved.get("group") == "compliance.openshift.io"
    ):
        package = "compliance-operator"
        expected_app = "compliance-scanning"
        allowed_finalizers = {"profilebundle.finalizers.compliance.openshift.io"}
        operator_namespaces = {"openshift-compliance", "openshift-operators"}
        deployment_terms = ("compliance",)
    else:
        return None

    meta = live.get("metadata", {})
    uid = meta.get("uid", "")
    annotations = meta.get("annotations", {})
    live_tracking = annotations.get(TRACKING_ANNOTATION, "")
    finalizers = meta.get("finalizers", [])
    created = iso_time(meta.get("creationTimestamp"))
    pattern_created = iso_time(plan.get("pattern", {}).get("created"))
    if (
        not uid
        or uid == saved.get("uid")
        or not created
        or not pattern_created
        or created <= pattern_created
        or meta.get("ownerReferences")
        or live_tracking not in ("", saved.get("trackingId", ""))
        or not finalizers
        or not set(finalizers).issubset(allowed_finalizers)
    ):
        return None
    if expected_app not in {
        x.get("name") for x in plan.get("source", {}).get("expectedApps", [])
    }:
        return None
    if not any(x.get("package") == package for x in plan.get("olmSubscriptions", [])):
        return None

    pattern = plan["pattern"]
    pattern_result = oc_run(
        [
            "oc",
            "get",
            "pattern.gitops.hybrid-cloud-patterns.io",
            pattern["name"],
            "-n",
            pattern["namespace"],
            "-o",
            "name",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if (
        pattern_result.returncode == 0
        or "not found" not in pattern_result.stderr.lower()
    ):
        return None

    owner_refs = set(saved.get("owners", []))
    if not any(x.rsplit("/", 1)[-1] == expected_app for x in owner_refs):
        return None
    apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    key = resource_ref(saved)
    if any(
        resource_ref(resource) == key
        for app in apps
        for resource in app.get("status", {}).get("resources", [])
    ):
        return None

    subscriptions = oc_json("get", "subscriptions.operators.coreos.com", "-A").get(
        "items", []
    )
    if any(x.get("spec", {}).get("name") == package for x in subscriptions):
        return None
    recorded_sub = next(
        (x for x in plan.get("olmSubscriptions", []) if x.get("package") == package),
        None,
    )
    if recorded_sub and recorded_sub.get("installedCSV") and recorded_sub.get("csvUID"):
        csv_result = oc_run(
            [
                "oc",
                "get",
                "clusterserviceversion.operators.coreos.com",
                recorded_sub["installedCSV"],
                "-n",
                recorded_sub["namespace"],
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if csv_result.returncode == 0 or "not found" not in csv_result.stderr.lower():
            return None
    deployments = oc_json("get", "deployments.apps", "-A").get("items", [])
    if any(
        x.get("metadata", {}).get("namespace") in operator_namespaces
        and any(
            term in x.get("metadata", {}).get("name", "").lower()
            for term in deployment_terms
        )
        for x in deployments
    ):
        return None

    recovered = dict(saved)
    recovered.update(
        {
            "uid": uid,
            "created": meta.get("creationTimestamp", ""),
            "trackingId": live_tracking,
            "syncOptions": annotations.get(SYNC_OPTIONS_ANNOTATION, ""),
            "finalizers": finalizers,
            "present": True,
            "preexistingCandidate": False,
            "ownershipEvidence": (
                f"Recreated {expected_app} resource after Pattern deletion; exact source operator {package}, "
                "its Subscription/CSV/deployments, and all live Argo ownership are absent"
            ),
            "recreatedAfterInstall": True,
        }
    )
    recovery = plan.setdefault("execution", {}).setdefault("recoveryResources", [])
    for index, item in enumerate(recovery):
        if resource_ref(item) == key:
            recovery[index] = recovered
            break
    else:
        recovery.append(recovered)
    plan.setdefault("execution", {}).setdefault("adoptedRecreatedResources", []).append(
        {
            "kind": saved["kind"],
            "namespace": saved.get("namespace", ""),
            "name": saved["name"],
            "oldUID": saved.get("uid", ""),
            "newUID": uid,
            "created": meta.get("creationTimestamp", ""),
            "evidence": recovered["ownershipEvidence"],
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    )
    write_private(plan_path, plan)
    print(
        f"Recorded source-owned recreated {saved['kind']} {saved.get('namespace') or 'cluster'}/{saved['name']} "
        f"with new UID {uid}; later deletion remains guarded by that UID.",
        flush=True,
    )
    return recovered


def force_delete_terminal_pattern_pods(
    plan: dict[str, Any], plan_path: pathlib.Path
) -> list[str]:
    """Force-delete old terminal pods proven by saved object or namespace ownership."""
    namespaces = {
        r["name"]: r
        for r in plan.get("resources", [])
        if r.get("kind") == "Namespace"
        and r.get("present")
        and not is_protected_resource(r)
    }
    inventory_uids = {
        r.get("uid"): r for r in all_inventory_resources(plan) if r.get("uid")
    }
    root: dict[str, Any] = next(
        (x for x in plan.get("applications", []) if x.get("root")), {}
    )
    root_ref = f"{root.get('namespace', '')}/{root.get('name', '')}"
    target_app_refs = {
        f"{x['namespace']}/{x['name']}" for x in plan.get("applications", [])
    }
    live_apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    external_namespaces = {
        a.get("spec", {}).get("destination", {}).get("namespace", "")
        for a in live_apps
        if f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
        not in target_app_refs
    }
    pattern_time = iso_time(plan.get("pattern", {}).get("created"))
    deleted = []

    def owned_by_pattern(pod: dict[str, Any], namespace: str) -> bool:
        refs = pod.get("metadata", {}).get("ownerReferences", [])
        seen = set()
        for _ in range(4):
            next_refs = []
            for owner in refs:
                uid = owner.get("uid", "")
                if uid in inventory_uids:
                    return True
                key = (owner.get("kind", ""), owner.get("name", ""), namespace, uid)
                if key in seen:
                    continue
                seen.add(key)
                kind, name = key[0], key[1]
                if kind not in {"ReplicaSet", "Deployment", "StatefulSet", "DaemonSet"}:
                    continue
                api_group = owner.get("apiVersion", "").split("/", 1)[0]
                resource_type = kind + ("." + api_group if api_group else "")
                argv = ["oc", "get", resource_type, name, "-n", namespace, "-o", "json"]
                result = oc_run(
                    argv, check=False, capture_output=True, text=True, timeout=45
                )
                if result.returncode == 0:
                    next_refs.extend(
                        json.loads(result.stdout)
                        .get("metadata", {})
                        .get("ownerReferences", [])
                    )
            refs = next_refs
        return False

    node_ready: dict[str, bool] = {}
    for namespace, ns_item in namespaces.items():
        if is_protected_resource({"kind": "Namespace", "name": namespace}):
            continue
        ns_result = oc_run(
            ["oc", "get", "namespace", namespace, "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if ns_result.returncode:
            continue
        ns_meta = json.loads(ns_result.stdout).get("metadata", {})
        if ns_meta.get("uid") != ns_item["uid"]:
            continue
        pods = oc_json("get", "pods", "-n", namespace).get("items", [])
        for pod in pods:
            meta, status, spec = (
                pod.get("metadata", {}),
                pod.get("status", {}),
                pod.get("spec", {}),
            )
            deletion = iso_time(meta.get("deletionTimestamp"))
            node = spec.get("nodeName", "")
            if (
                not deletion
                or (dt.datetime.now(dt.timezone.utc) - deletion).total_seconds()
                < FORCE_MIN_DELETE_AGE_SECONDS
                or status.get("phase") not in {"Succeeded", "Failed"}
                or meta.get("finalizers")
                or not node
            ):
                continue
            ownership_evidence = "owner chain reaches a saved Pattern resource"
            if not owned_by_pattern(pod, namespace):
                namespace_tracking = ns_item.get("trackingId", "")
                namespace_owner = any(x == root_ref for x in ns_item.get("owners", []))
                pod_created = iso_time(meta.get("creationTimestamp"))
                controller_owned = any(
                    x.get("controller")
                    and x.get("kind")
                    in {"ReplicaSet", "Job", "StatefulSet", "DaemonSet"}
                    for x in meta.get("ownerReferences", [])
                )
                live_namespace_tracking = ns_meta.get("annotations", {}).get(
                    TRACKING_ANNOTATION, ""
                )
                if (
                    not namespace_owner
                    or not namespace_tracking
                    or namespace_tracking.split(":", 1)[0] != root.get("name")
                    or live_namespace_tracking != namespace_tracking
                    or namespace in external_namespaces
                    or not pod_created
                    or not pattern_time
                    or pod_created <= pattern_time
                    or not controller_owned
                ):
                    continue
                ownership_evidence = "exact saved root-tracked namespace UID and post-Pattern controller-owned pod"
            if node not in node_ready:
                node_result = oc_run(
                    ["oc", "get", "node", node, "-o", "json"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if node_result.returncode:
                    node_ready[node] = False
                else:
                    conditions = (
                        json.loads(node_result.stdout)
                        .get("status", {})
                        .get("conditions", [])
                    )
                    node_ready[node] = any(
                        x.get("type") == "Ready" and x.get("status") == "True"
                        for x in conditions
                    )
            if not node_ready[node]:
                continue
            latest = oc_run(
                ["oc", "get", "pod", meta["name"], "-n", namespace, "-o", "json"],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if latest.returncode:
                continue
            latest_meta = json.loads(latest.stdout).get("metadata", {})
            if latest_meta.get("uid") != meta.get("uid") or not latest_meta.get(
                "deletionTimestamp"
            ):
                continue
            run(
                [
                    "oc",
                    "delete",
                    "pod",
                    meta["name"],
                    "-n",
                    namespace,
                    "--force",
                    "--grace-period=0",
                    "--wait=false",
                    "--ignore-not-found=true",
                ]
            )
            entry = {
                "namespace": namespace,
                "name": meta["name"],
                "uid": meta["uid"],
                "node": node,
                "phase": status.get("phase"),
                "ownershipEvidence": ownership_evidence,
                "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            plan.setdefault("execution", {}).setdefault(
                "forceDeletedTerminalPods", []
            ).append(entry)
            write_private(plan_path, plan)
            print(
                f"Force-deleted terminal Pattern pod {namespace}/{meta['name']} on Ready node {node}.",
                flush=True,
            )
            deleted.append(f"{namespace}/{meta['name']}")
    return deleted


def force_cleanup_known_blockers(plan: dict[str, Any], plan_path: pathlib.Path) -> None:
    if not plan.get("execution", {}).get("forceMode"):
        return
    force_delete_terminal_pattern_pods(plan, plan_path)
    for item in all_inventory_resources(plan):
        if item.get("kind") not in {"ProfileBundle", "CertManager"}:
            continue
        result = oc_run(
            ["oc", "get", *object_ref(item), "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            if "not found" in (result.stderr or "").lower():
                continue
            raise UninstallError(
                f"Could not inspect force-recovery candidate {item['kind']} {item['name']}"
            )
        live = json.loads(result.stdout)
        if live.get("metadata", {}).get("uid") != item.get("uid"):
            recovered = adopt_recreated_known_controller_resource(
                plan, plan_path, item, live
            )
            if recovered is None:
                plan.setdefault("execution", {}).setdefault(
                    "unresolvedIdentityChanges", []
                ).append(
                    {
                        "kind": item["kind"],
                        "namespace": item.get("namespace", ""),
                        "name": item["name"],
                        "savedUID": item.get("uid", ""),
                        "liveUID": live.get("metadata", {}).get("uid", ""),
                        "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    }
                )
                write_private(plan_path, plan)
                print(
                    f"Leaving recreated {item['kind']} {item.get('namespace') or 'cluster'}/{item['name']} "
                    "untouched: ownership evidence is insufficient for force recovery.",
                    flush=True,
                )
                continue
            item = recovered
        if live.get("metadata", {}).get("deletionTimestamp") and live.get(
            "metadata", {}
        ).get("finalizers"):
            force_known_controller_finalizer(plan, plan_path, item, live)


def cleanup_retained_pattern_resources(
    plan: dict[str, Any], plan_path: pathlib.Path
) -> list[str]:
    """Delete exact child-App resources Argo retained after their owner disappeared."""
    live_apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    live_app_states = {
        f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}": a.get(
            "metadata", {}
        ).get(
            "deletionTimestamp"
        )
        for a in live_apps
    }
    plan_app_refs = {f"{a['namespace']}/{a['name']}" for a in plan["applications"]}
    root_refs = {
        f"{a['namespace']}/{a['name']}" for a in plan["applications"] if a["root"]
    }
    removed = []

    candidates = sorted(
        all_inventory_resources(plan),
        key=lambda r: (
            int(r.get("syncWave") or 0),
            r.get("kind", ""),
            r.get("name", ""),
        ),
        reverse=True,
    )
    # Many saved resources are already gone by the time resume runs. Batch
    # metadata reads by GVK/namespace so those objects do not each incur a
    # separate API request.
    live_snapshot = query_tracked_refs(candidates, allow_missing=True)
    for item in candidates:
        if is_protected_resource(item) or not item.get("present"):
            continue
        owners = set(item.get("owners", []))
        if (
            not owners
            or not owners.issubset(plan_app_refs)
            or owners & root_refs
            or any(
                owner in live_app_states and not live_app_states[owner]
                for owner in owners
            )
        ):
            continue
        if item.get("preexistingCandidate") and not plan.get("execution", {}).get(
            "allowOlderTrackedResources", False
        ):
            raise UninstallError(
                f"Older tracked resource needs explicit acknowledgement before cleanup: {item['kind']} {item['name']}"
            )
        tracking_id = item.get("trackingId", "")
        tracking_app = tracking_id.split(":", 1)[0]
        if tracking_id and not any(
            owner.endswith("/" + tracking_app) for owner in owners
        ):
            continue
        if not tracking_id and not item.get("ownershipEvidence"):
            continue

        key = resource_ref(item)
        row = live_snapshot.get(key)
        if not row:
            continue
        if row.get("uid") != item.get("uid"):
            if is_protected_resource(item):
                continue
            if plan.get("execution", {}).get("forceMode") and item.get("kind") in {
                "ProfileBundle",
                "CertManager",
            }:
                # These two controller resources can be recreated without an
                # Argo annotation; fetch their full metadata for the strict
                # source/operator exclusivity checks below.
                pass
            elif row.get("trackingId", "") != tracking_id:
                print(
                    f"Leaving replaced {item['kind']} {item['namespace']}/{item['name']} untouched; "
                    "its Argo tracking identity changed.",
                    flush=True,
                )
                continue
            else:
                raise UninstallError(
                    f"Tracked resource UID changed while deleting {item['kind']} {item['name']}"
                )

        argv = ["oc", "get", *object_ref(item), "-o", "json"]
        current = oc_run(argv, check=False, capture_output=True, text=True, timeout=60)
        if current.returncode:
            message = (current.stderr or current.stdout).lower()
            if "not found" in message or "doesn't have a resource type" in message:
                continue
            raise UninstallError(
                f"Could not check retained {item['kind']} {item['namespace']}/{item['name']}"
            )
        live = json.loads(current.stdout)
        meta = live.get("metadata", {})
        if meta.get("uid") != item.get("uid"):
            if plan.get("execution", {}).get("forceMode"):
                recovered = adopt_recreated_known_controller_resource(
                    plan, plan_path, item, live
                )
                if recovered is not None:
                    item = recovered
                else:
                    print(
                        f"Leaving replaced {item['kind']} {item['namespace']}/{item['name']} untouched; "
                        "the current object is not proven to be owned by the saved Pattern source.",
                        flush=True,
                    )
                    continue
            else:
                live_tracking = meta.get("annotations", {}).get(TRACKING_ANNOTATION, "")
                if live_tracking != item.get("trackingId", ""):
                    print(
                        f"Leaving replaced {item['kind']} {item['namespace']}/{item['name']} untouched; "
                        "its Argo tracking identity changed.",
                        flush=True,
                    )
                    continue
                raise UninstallError(
                    f"Tracked resource UID changed while deleting {item['kind']} {item['name']}"
                )
        validate_inventory_object(plan, item, meta, live_apps)

        if not meta.get("deletionTimestamp"):
            latest = oc_run(
                argv, check=False, capture_output=True, text=True, timeout=60
            )
            if latest.returncode:
                message = (latest.stderr or latest.stdout).lower()
                if "not found" in message or "doesn't have a resource type" in message:
                    removed.append(f"{item['kind']} {item['namespace']}/{item['name']}")
                    continue
                raise UninstallError(
                    f"Could not refresh retained {item['kind']} {item['namespace']}/{item['name']}"
                )
            latest_meta = json.loads(latest.stdout).get("metadata", {})
            validate_inventory_object(plan, item, latest_meta, live_apps)
            deletion = oc_run(
                [
                    "oc",
                    "delete",
                    *object_ref(item),
                    "--ignore-not-found=true",
                    "--wait=false",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
            )
            if (
                deletion.returncode
                and "not found" not in (deletion.stderr or deletion.stdout).lower()
            ):
                detail = (deletion.stderr or deletion.stdout).strip().splitlines()
                message = detail[-1][:300] if detail else "delete request failed"
                raise UninstallError(
                    f"Could not delete retained {item['kind']} {item['namespace']}/{item['name']}: {message}"
                )
            record = {
                "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "group": item["group"],
                "kind": item["kind"],
                "namespace": item["namespace"],
                "name": item["name"],
                "uid": item["uid"],
                "trackingId": tracking_id,
                "owners": sorted(owners),
            }
            plan.setdefault("execution", {}).setdefault(
                "deletedTrackedOrphans", []
            ).append(record)
            write_private(plan_path, plan)
            print(
                f"Requested normal deletion of Argo-retained {item['kind']} "
                f"{item['namespace']}/{item['name']} (UID {item['uid']}).",
                flush=True,
            )

        pause_at_start = access_pause_total()
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline + access_pause_total() - pause_at_start:
            current = oc_run(
                argv, check=False, capture_output=True, text=True, timeout=60
            )
            if current.returncode:
                message = (current.stderr or current.stdout).lower()
                if "not found" in message or "doesn't have a resource type" in message:
                    removed.append(f"{item['kind']} {item['namespace']}/{item['name']}")
                    break
                raise UninstallError(
                    f"Could not wait for {item['kind']} {item['namespace']}/{item['name']}"
                )
            live = json.loads(current.stdout)
            meta = live.get("metadata", {})
            if meta.get("uid") != item["uid"]:
                raise UninstallError(
                    f"Resource identity changed while deleting {item['kind']} {item['name']}"
                )
            deleted = iso_time(meta.get("deletionTimestamp"))
            if (
                deleted
                and (dt.datetime.now(dt.timezone.utc) - deleted).total_seconds()
                >= FORCE_MIN_DELETE_AGE_SECONDS
            ):
                if meta.get("finalizers"):
                    if plan.get("execution", {}).get(
                        "forceMode"
                    ) and force_known_controller_finalizer(plan, plan_path, item, live):
                        time.sleep(2)
                        continue
                    raise UninstallError(
                        f"{item['kind']} {item['namespace']}/{item['name']} is waiting on finalizer(s) "
                        f"{', '.join(meta['finalizers'])}; inspect the controller, then use force-finalizer "
                        "only if its cleanup is confirmed complete"
                    )
            time.sleep(5)
        else:
            raise UninstallError(
                f"Timed out waiting for retained {item['kind']} {item['namespace']}/{item['name']}"
            )

    return removed


def child_apps_reverse_wave(plan: dict[str, Any]) -> list[dict[str, Any]]:
    children = [a for a in plan["applications"] if not a["root"]]

    def order(app: dict[str, Any]) -> tuple[int, str]:
        try:
            wave = int(app.get("wave") or 0)
        except (TypeError, ValueError):
            wave = 0
        return wave, app["name"]

    return sorted(children, key=order, reverse=True)


def delete_child_applications_reverse_wave(
    plan: dict[str, Any], timeout: int, plan_path: pathlib.Path
) -> None:
    """Delete installed component Applications one at a time in reverse Git wave order."""
    pause_at_start = access_pause_total()
    deadline = time.monotonic() + timeout
    execution = plan.setdefault("execution", {})
    execution["stage"] = "child-applications"
    completed = {
        x.get("namespace") + "/" + x.get("name")
        for x in execution.get("deletedApplications", [])
    }
    for app in child_apps_reverse_wave(plan):
        ref = f"{app['namespace']}/{app['name']}"
        if ref in completed:
            continue
        argv = [
            "oc",
            "get",
            "application.argoproj.io",
            app["name"],
            "-n",
            app["namespace"],
            "-o",
            "json",
        ]
        current = oc_run(argv, check=False, capture_output=True, text=True, timeout=60)
        if current.returncode:
            message = (current.stderr or current.stdout).lower()
            if "not found" not in message:
                raise UninstallError(f"Could not inspect child Application {ref}")
            live = None
        else:
            live = json.loads(current.stdout)
            meta = live.get("metadata", {})
            if meta.get("uid") != app["uid"]:
                raise UninstallError(f"Child Application UID changed since plan: {ref}")
            if not meta.get("deletionTimestamp"):
                print(
                    f"Deleting child Application {ref} at sync wave {app['wave']}…",
                    flush=True,
                )
                run(
                    [
                        "oc",
                        "delete",
                        "application.argoproj.io",
                        app["name"],
                        "-n",
                        app["namespace"],
                        "--cascade=foreground",
                        "--wait=false",
                    ]
                )

        while live is not None:
            if time.monotonic() >= deadline + access_pause_total() - pause_at_start:
                raise UninstallError(
                    f"Timed out deleting child Application {ref}; Pattern and root Application remain available"
                )
            force_cleanup_known_blockers(plan, plan_path)
            blocker = acs_policy_delete_blocker(plan)
            if blocker:
                raise UninstallError(blocker)
            cleanup_deleting_acm_addon_work(plan, plan_path)
            current = oc_run(
                argv, check=False, capture_output=True, text=True, timeout=60
            )
            if current.returncode:
                message = (current.stderr or current.stdout).lower()
                if "not found" in message:
                    live = None
                    break
                raise UninstallError(f"Could not wait for child Application {ref}")
            live = json.loads(current.stdout)
            meta = live.get("metadata", {})
            if meta.get("uid") != app["uid"]:
                raise UninstallError(
                    f"Child Application was replaced during deletion: {ref}"
                )
            time.sleep(5)

        entry = {
            "namespace": app["namespace"],
            "name": app["name"],
            "uid": app["uid"],
            "wave": app.get("wave"),
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        execution.setdefault("deletedApplications", []).append(entry)
        write_private(plan_path, plan)
        print(
            f"Child Application {ref} is gone; cleaning its exact retained resources before the next component.",
            flush=True,
        )
        cleanup_retained_pattern_resources(plan, plan_path)


def start_pattern_deletion(plan: dict[str, Any], plan_path: pathlib.Path) -> None:
    """Delete the Pattern only after all component Applications were removed."""
    pattern = plan["pattern"]
    result = oc_run(
        [
            "oc",
            "get",
            "pattern.gitops.hybrid-cloud-patterns.io",
            pattern["name"],
            "-n",
            pattern["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        if "not found" not in result.stderr.lower():
            raise UninstallError(
                "Could not inspect the Pattern before starting its final deletion"
            )
        plan.setdefault("execution", {})["stage"] = "pattern-deleting"
        write_private(plan_path, plan)
        return
    live = json.loads(result.stdout)
    meta = live.get("metadata", {})
    if meta.get("uid") != pattern["uid"]:
        raise UninstallError("Pattern UID changed since plan; refusing to delete it")
    if not meta.get("deletionTimestamp"):
        apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
        current_refs = {
            f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
            for a in apps
        }
        remaining = [
            f"{a['namespace']}/{a['name']}"
            for a in child_apps_reverse_wave(plan)
            if f"{a['namespace']}/{a['name']}" in current_refs
        ]
        if remaining:
            raise UninstallError(
                "Refusing to delete the Pattern before child Applications are gone: "
                + ", ".join(remaining[:8])
            )
        run(
            [
                "oc",
                "annotate",
                "pattern.gitops.hybrid-cloud-patterns.io",
                pattern["name"],
                "-n",
                pattern["namespace"],
                f"{PRUNE_ANNOTATION}=true",
                "--overwrite",
            ]
        )
        run(
            [
                "oc",
                "delete",
                "pattern.gitops.hybrid-cloud-patterns.io",
                pattern["name"],
                "-n",
                pattern["namespace"],
                "--wait=false",
            ]
        )
        print(
            "All child Applications are gone; Pattern deletion is now removing the root "
            "app and its bootstrap resources.",
            flush=True,
        )
    plan.setdefault("execution", {})["stage"] = "pattern-deleting"
    write_private(plan_path, plan)


def force_release_empty_root_application(
    plan: dict[str, Any], plan_path: pathlib.Path
) -> None:
    if not plan.get("execution", {}).get("forceMode"):
        return
    root = plan["rootApplication"]
    result = oc_run(
        [
            "oc",
            "get",
            "application.argoproj.io",
            root["name"],
            "-n",
            root["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        if "not found" in result.stderr.lower():
            return
        raise UninstallError(
            "Could not inspect the root Application during force recovery"
        )
    live = json.loads(result.stdout)
    meta = live.get("metadata", {})
    deleted = iso_time(meta.get("deletionTimestamp"))
    finalizer = next(
        (
            x
            for x in meta.get("finalizers", [])
            if x
            in {
                "resources-finalizer.argocd.argoproj.io",
                "resources-finalizer.argocd.argoproj.io/foreground",
            }
        ),
        None,
    )
    if (
        not deleted
        or not finalizer
        or (dt.datetime.now(dt.timezone.utc) - deleted).total_seconds()
        < FORCE_MIN_DELETE_AGE_SECONDS
    ):
        return
    try:
        force_remove_application_finalizer(
            plan, plan_path, root["namespace"], root["name"], finalizer
        )
    except UninstallError as exc:
        if "Cannot release" in str(exc):
            return
        raise


def cleanup_recreated_source_csv(
    plan: dict[str, Any], plan_path: pathlib.Path, saved: dict[str, Any], timeout: int
) -> None:
    """Remove one post-Pattern replacement CSV only when its source ownership is proven."""
    if not plan.get("execution", {}).get("forceMode"):
        return
    package = saved.get("package", "")
    namespace = saved.get("namespace", "")
    saved_name = saved.get("installedCSV", "")
    saved_uid = saved.get("csvUID", "")
    if not package or not namespace or not saved_name or not saved_uid:
        return

    rows = oc_json(
        "get", "clusterserviceversions.operators.coreos.com", "-n", namespace
    ).get("items", [])
    candidates = [
        x
        for x in rows
        if x.get("metadata", {}).get("name", "").startswith(package + ".")
        and (
            x.get("metadata", {}).get("name") != saved_name
            or x.get("metadata", {}).get("uid") != saved_uid
        )
    ]
    if not candidates:
        return
    if len(candidates) != 1:
        print(
            f"Leaving replacement CSVs for {package} in {namespace}; the source identity is ambiguous.",
            flush=True,
        )
        return

    csv = candidates[0]
    meta = csv.get("metadata", {})
    name, uid = meta.get("name", ""), meta.get("uid", "")
    pattern_created = iso_time(plan.get("pattern", {}).get("created"))
    csv_created = iso_time(meta.get("creationTimestamp"))
    if (
        not uid
        or meta.get("deletionTimestamp")
        or csv.get("status", {}).get("phase") != "Succeeded"
        or not csv_created
        or not pattern_created
        or csv_created <= pattern_created
        or meta.get("labels", {}).get("olm.copiedFrom")
    ):
        print(
            f"Leaving replacement CSV {namespace}/{name}; post-Pattern source ownership is not proven.",
            flush=True,
        )
        return

    subscriptions = oc_json("get", "subscriptions.operators.coreos.com", "-A").get(
        "items", []
    )
    if any(
        x.get("spec", {}).get("name") == package
        or x.get("status", {}).get("installedCSV") == name
        for x in subscriptions
    ):
        print(
            f"Leaving replacement CSV {namespace}/{name}; a live Subscription still references it.",
            flush=True,
        )
        return
    target_refs = {
        f"{x['namespace']}/{x['name']}" for x in plan.get("applications", [])
    }
    live_apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    if any(
        f"{x.get('metadata', {}).get('namespace')}/{x.get('metadata', {}).get('name')}"
        in target_refs
        for x in live_apps
    ):
        print(
            f"Leaving replacement CSV {namespace}/{name}; a target Argo Application remains.",
            flush=True,
        )
        return

    deployments = [
        x.get("name", "")
        for x in csv.get("spec", {})
        .get("install", {})
        .get("spec", {})
        .get("deployments", [])
        if x.get("name")
    ]
    owned_deployments = 0
    for deployment in deployments:
        current = oc_run(
            ["oc", "get", "deployment.apps", deployment, "-n", namespace, "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if current.returncode:
            if "not found" in current.stderr.lower():
                continue
            raise UninstallError(
                f"Could not inspect replacement CSV Deployment {namespace}/{deployment}"
            )
        live_deployment = json.loads(current.stdout)
        owner_uids = {
            x.get("uid")
            for x in live_deployment.get("metadata", {}).get("ownerReferences", [])
        }
        if uid not in owner_uids:
            print(
                f"Leaving replacement CSV {namespace}/{name}; Deployment {deployment} has a different owner.",
                flush=True,
            )
            return
        owned_deployments += 1
    if deployments and not owned_deployments:
        print(
            f"Leaving replacement CSV {namespace}/{name}; none of its recorded Deployments proves ownership.",
            flush=True,
        )
        return

    remaining_crs = []
    for crd_item in (
        csv.get("spec", {}).get("customresourcedefinitions", {}).get("owned", [])
    ):
        crd_name = crd_item.get("name", "")
        if not crd_name:
            continue
        crd_result = oc_run(
            [
                "oc",
                "get",
                "customresourcedefinition.apiextensions.k8s.io",
                crd_name,
                "-o",
                "json",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if crd_result.returncode:
            if "not found" in crd_result.stderr.lower():
                continue
            raise UninstallError(
                f"Could not inspect replacement CSV-owned CRD {crd_name}"
            )
        crd = json.loads(crd_result.stdout)
        spec = crd.get("spec", {})
        plural, group = spec.get("names", {}).get("plural", ""), spec.get("group", "")
        if not plural or not group:
            continue
        argv = ["oc", "get", f"{plural}.{group}"]
        if spec.get("scope") == "Namespaced":
            argv.append("-A")
        instances = oc_run(
            [*argv, "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if instances.returncode:
            message = instances.stderr.lower()
            if "not found" in message or "doesn't have a resource type" in message:
                continue
            raise UninstallError(
                f"Could not check CRs owned by replacement CSV {namespace}/{name}"
            )
        for obj in json.loads(instances.stdout).get("items", []):
            obj_meta = obj.get("metadata", {})
            remaining_crs.append(
                f"{spec.get('names', {}).get('kind', plural)} "
                f"{obj_meta.get('namespace', 'cluster')}/{obj_meta.get('name', '?')}"
            )
    if remaining_crs:
        print(
            f"Leaving replacement CSV {namespace}/{name}; its CRDs still contain custom resources: "
            f"{', '.join(remaining_crs[:5])}.",
            flush=True,
        )
        return

    # Recheck package ownership and the exact current UID immediately before
    # asking OLM to remove this replacement CSV.
    subscriptions = oc_json("get", "subscriptions.operators.coreos.com", "-A").get(
        "items", []
    )
    if any(
        x.get("spec", {}).get("name") == package
        or x.get("status", {}).get("installedCSV") == name
        for x in subscriptions
    ):
        return
    latest = oc_run(
        [
            "oc",
            "get",
            "clusterserviceversion.operators.coreos.com",
            name,
            "-n",
            namespace,
            "-o",
            "jsonpath={.metadata.uid}",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if latest.returncode or latest.stdout.strip() != uid:
        raise UninstallError(
            f"Replacement CSV identity changed before cleanup: {namespace}/{name}"
        )

    recovery = {
        "group": "operators.coreos.com",
        "kind": "ClusterServiceVersion",
        "namespace": namespace,
        "name": name,
        "uid": uid,
        "trackingId": "",
        "owners": [],
        "present": True,
        "operatorPackage": package,
        "preexistingCandidate": False,
        "ownershipEvidence": (
            "unique post-Pattern CSV for a saved package; no Subscription or owned CRs; "
            "current Deployment owner UID matches"
        ),
        "recreatedAfterInstall": True,
    }
    plan.setdefault("execution", {}).setdefault("recoveryResources", []).append(
        recovery
    )
    plan.setdefault("execution", {}).setdefault("adoptedReplacementCSVs", []).append(
        {
            "package": package,
            "savedCSV": saved_name,
            "savedUID": saved_uid,
            "name": name,
            "uid": uid,
            "namespace": namespace,
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    )
    write_private(plan_path, plan)
    run(
        [
            "oc",
            "delete",
            "clusterserviceversion.operators.coreos.com",
            name,
            "-n",
            namespace,
            "--wait=false",
        ]
    )

    pause_at_start = access_pause_total()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline + access_pause_total() - pause_at_start:
        state = oc_run(
            [
                "oc",
                "get",
                "clusterserviceversion.operators.coreos.com",
                name,
                "-n",
                namespace,
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if state.returncode and "not found" in state.stderr.lower():
            remaining_deployments = []
            for deployment in deployments:
                deployment_state = oc_run(
                    [
                        "oc",
                        "get",
                        "deployment.apps",
                        deployment,
                        "-n",
                        namespace,
                        "-o",
                        "name",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                if deployment_state.returncode == 0:
                    remaining_deployments.append(deployment)
            if remaining_deployments:
                time.sleep(5)
                continue
            plan.setdefault("execution", {}).setdefault("removedSourceCSVs", []).append(
                {
                    "namespace": namespace,
                    "name": name,
                    "uid": uid,
                    "package": package,
                    "replacementFor": saved_name,
                    "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
            )
            write_private(plan_path, plan)
            print(
                f"Removed source-owned replacement CSV {namespace}/{name} after its Subscription and CRs were absent.",
                flush=True,
            )
            return
        if state.returncode == 0 and state.stdout.strip() != uid:
            raise UninstallError(
                f"Replacement CSV identity changed during cleanup: {namespace}/{name}"
            )
        time.sleep(5)
    raise UninstallError(
        f"Timed out removing replacement source CSV {namespace}/{name}"
    )


def cleanup_orphaned_source_csvs(
    plan: dict[str, Any], plan_path: pathlib.Path, timeout: int = 300
) -> None:
    """Remove only exact source-installed CSVs with no Subscription or owned CRs."""
    subscriptions = oc_json("get", "subscriptions.operators.coreos.com", "-A").get(
        "items", []
    )
    for saved in plan.get("olmSubscriptions", []):
        package = saved.get("package", "")
        csv_name, namespace, csv_uid = (
            saved.get("installedCSV", ""),
            saved.get("namespace", ""),
            saved.get("csvUID", ""),
        )
        if not package or not csv_name or not csv_uid or package == "odf-operator":
            continue
        if any(x.get("spec", {}).get("name") == package for x in subscriptions):
            continue
        current = oc_run(
            [
                "oc",
                "get",
                "clusterserviceversion.operators.coreos.com",
                csv_name,
                "-n",
                namespace,
                "-o",
                "json",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if current.returncode:
            if "not found" in current.stderr.lower():
                cleanup_recreated_source_csv(plan, plan_path, saved, timeout)
                continue
            raise UninstallError(f"Could not inspect saved CSV {namespace}/{csv_name}")
        csv = json.loads(current.stdout)
        meta = csv.get("metadata", {})
        if meta.get("uid") != csv_uid:
            cleanup_recreated_source_csv(plan, plan_path, saved, timeout)
            continue
        operator_deployments = [
            x.get("name", "")
            for x in csv.get("spec", {})
            .get("install", {})
            .get("spec", {})
            .get("deployments", [])
            if x.get("name")
        ]

        remaining_crs = []
        crd_names = [
            x.get("name", "")
            for x in csv.get("spec", {})
            .get("customresourcedefinitions", {})
            .get("owned", [])
        ]
        for crd_name in crd_names:
            if not crd_name:
                continue
            crd_result = oc_run(
                [
                    "oc",
                    "get",
                    "customresourcedefinition.apiextensions.k8s.io",
                    crd_name,
                    "-o",
                    "json",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if crd_result.returncode:
                if "not found" in crd_result.stderr.lower():
                    continue
                raise UninstallError(f"Could not inspect CSV-owned CRD {crd_name}")
            crd = json.loads(crd_result.stdout)
            spec = crd.get("spec", {})
            plural = spec.get("names", {}).get("plural", "")
            group = spec.get("group", "")
            if not plural or not group:
                continue
            argv = ["oc", "get", f"{plural}.{group}"]
            if spec.get("scope") == "Namespaced":
                argv.append("-A")
            argv += ["-o", "json"]
            instances = oc_run(
                argv, check=False, capture_output=True, text=True, timeout=90
            )
            if instances.returncode:
                if (
                    "not found" in instances.stderr.lower()
                    or "doesn't have a resource type" in instances.stderr.lower()
                ):
                    continue
                raise UninstallError(
                    f"Could not check for custom resources owned by {namespace}/{csv_name}"
                )
            for obj in json.loads(instances.stdout).get("items", []):
                obj_meta = obj.get("metadata", {})
                remaining_crs.append(
                    f"{spec.get('names', {}).get('kind', plural)} "
                    f"{obj_meta.get('namespace', 'cluster')}/{obj_meta.get('name', '?')}"
                )
        if remaining_crs:
            sample = ", ".join(remaining_crs[:5])
            print(
                f"Keeping {namespace}/{csv_name}; its CRDs still contain custom resources: {sample}.",
                flush=True,
            )
            continue

        # Confirm exact identity and all operator consumers immediately before
        # asking OLM to remove the target CSV.
        latest_subscriptions = oc_json(
            "get", "subscriptions.operators.coreos.com", "-A"
        ).get("items", [])
        if any(x.get("spec", {}).get("name") == package for x in latest_subscriptions):
            continue
        latest = oc_run(
            [
                "oc",
                "get",
                "clusterserviceversion.operators.coreos.com",
                csv_name,
                "-n",
                namespace,
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if latest.returncode or latest.stdout.strip() != csv_uid:
            continue
        run(
            [
                "oc",
                "delete",
                "clusterserviceversion.operators.coreos.com",
                csv_name,
                "-n",
                namespace,
                "--wait=false",
            ]
        )
        pause_at_start = access_pause_total()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline + access_pause_total() - pause_at_start:
            state = oc_run(
                [
                    "oc",
                    "get",
                    "clusterserviceversion.operators.coreos.com",
                    csv_name,
                    "-n",
                    namespace,
                    "-o",
                    "jsonpath={.metadata.uid}",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if state.returncode and "not found" in state.stderr.lower():
                remaining_deployments = []
                for deployment in operator_deployments:
                    deployment_state = oc_run(
                        [
                            "oc",
                            "get",
                            "deployment.apps",
                            deployment,
                            "-n",
                            namespace,
                            "-o",
                            "name",
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=45,
                    )
                    if deployment_state.returncode == 0:
                        remaining_deployments.append(deployment)
                if remaining_deployments:
                    time.sleep(5)
                    continue
                plan.setdefault("execution", {}).setdefault(
                    "removedSourceCSVs", []
                ).append(
                    {
                        "namespace": namespace,
                        "name": csv_name,
                        "uid": csv_uid,
                        "package": package,
                        "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    }
                )
                write_private(plan_path, plan)
                print(
                    f"Removed orphaned source CSV {namespace}/{csv_name} after its Subscription and CRs were absent.",
                    flush=True,
                )
                break
            if state.returncode == 0 and state.stdout.strip() != csv_uid:
                raise UninstallError(
                    f"CSV identity changed while removing {namespace}/{csv_name}"
                )
            time.sleep(5)
        else:
            raise UninstallError(
                f"Timed out removing source CSV {namespace}/{csv_name}"
            )


def cleanup_root_tracked_resources(
    plan: dict[str, Any], plan_path: pathlib.Path
) -> None:
    """Finish exact root-App resources after Pattern deletion, preserving shared objects."""
    root = next((x for x in plan.get("applications", []) if x.get("root")), None)
    if not root:
        raise UninstallError("The saved plan has no root Application identity")
    root_ref = f"{root['namespace']}/{root['name']}"
    live_apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    live_children = [
        f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
        for a in live_apps
        if f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
        != root_ref
        and f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}"
        in {f"{x['namespace']}/{x['name']}" for x in plan.get("applications", [])}
    ]
    if live_children:
        raise UninstallError(
            "Root cleanup waits until child Applications are gone: "
            + ", ".join(live_children)
        )
    root_live = oc_run(
        [
            "oc",
            "get",
            "application.argoproj.io",
            root["name"],
            "-n",
            root["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if root_live.returncode == 0 and not json.loads(root_live.stdout).get(
        "metadata", {}
    ).get("deletionTimestamp"):
        return

    items = [
        x
        for x in all_inventory_resources(plan)
        if set(x.get("owners", [])) == {root_ref}
        and x.get("present")
        and x.get("kind") != "Application"
        and not is_protected_resource(x)
    ]
    items.sort(
        key=lambda x: (
            x.get("kind") == "Namespace",
            x.get("kind", ""),
            x.get("name", ""),
        )
    )
    live_snapshot = query_tracked_refs(items, allow_missing=True)
    for item in items:
        tracking = item.get("trackingId", "")
        if tracking and tracking.split(":", 1)[0] != root["name"]:
            continue
        row = live_snapshot.get(resource_ref(item))
        if not row:
            continue
        if row.get("uid") != item.get("uid"):
            print(
                f"Leaving replaced root resource {item['kind']} {item['namespace']}/{item['name']} untouched.",
                flush=True,
            )
            continue
        result = oc_run(
            ["oc", "get", *object_ref(item), "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            if (
                "not found" in result.stderr.lower()
                or "doesn't have a resource type" in result.stderr.lower()
            ):
                continue
            raise UninstallError(
                f"Could not inspect root resource {item['kind']} {item['name']}"
            )
        current = json.loads(result.stdout).get("metadata", {})
        if current.get("uid") != item.get("uid"):
            print(
                f"Leaving replaced root resource {item['kind']} {item['namespace']}/{item['name']} untouched.",
                flush=True,
            )
            continue
        live_tracking = current.get("annotations", {}).get(TRACKING_ANNOTATION, "")
        if tracking and live_tracking != tracking:
            print(
                f"Leaving root resource {item['kind']} {item['namespace']}/{item['name']} "
                "with changed Argo tracking untouched.",
                flush=True,
            )
            continue
        validate_inventory_object(plan, item, current, live_apps)
        if not current.get("deletionTimestamp"):
            run(
                [
                    "oc",
                    "delete",
                    *object_ref(item),
                    "--wait=false",
                    "--ignore-not-found=true",
                ]
            )
            print(
                f"Requested normal deletion of root-tracked {item['kind']} {item['namespace']}/{item['name']}.",
                flush=True,
            )
        pause_at_start = access_pause_total()
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline + access_pause_total() - pause_at_start:
            check = oc_run(
                ["oc", "get", *object_ref(item), "-o", "json"],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if check.returncode and "not found" in check.stderr.lower():
                break
            if check.returncode:
                raise UninstallError(
                    f"Could not wait for root resource {item['kind']} {item['namespace']}/{item['name']}"
                )
            live_meta = json.loads(check.stdout).get("metadata", {})
            if live_meta.get("uid") != item.get("uid"):
                raise UninstallError(
                    f"Root resource identity changed while deleting {item['kind']} {item['name']}"
                )
            time.sleep(5)
        else:
            raise UninstallError(
                f"Timed out deleting root resource {item['kind']} {item['namespace']}/{item['name']}"
            )
        plan.setdefault("execution", {}).setdefault("deletedRootResources", []).append(
            {
                "kind": item["kind"],
                "namespace": item.get("namespace", ""),
                "name": item["name"],
                "uid": item["uid"],
                "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
        )
        write_private(plan_path, plan)


def wait_for_pattern_cleanup(
    plan: dict[str, Any], timeout: int, plan_path: pathlib.Path
) -> None:
    start = time.monotonic()
    pause_at_start = access_pause_total()
    last = None
    while time.monotonic() - start < timeout + access_pause_total() - pause_at_start:
        result = oc_run(
            [
                "oc",
                "get",
                "pattern.gitops.hybrid-cloud-patterns.io",
                plan["pattern"]["name"],
                "-n",
                plan["pattern"]["namespace"],
                "-o",
                "json",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode and "not found" in result.stderr.lower():
            pattern_present = False
            phase = "Pattern removed"
        elif result.returncode:
            raise UninstallError(
                result.stderr.strip().splitlines()[-1][:300]
                if result.stderr
                else "Pattern status query failed"
            )
        else:
            pattern_present = True
            body = json.loads(result.stdout)
            phase = (
                body.get("status", {}).get("deletionPhase", "initializing")
                or "initializing"
            )
        listed = run(
            [
                "oc",
                "get",
                "applications.argoproj.io",
                "-A",
                "-o",
                "custom-columns=NS:.metadata.namespace,NAME:.metadata.name",
                "--no-headers",
            ],
            check=False,
        )
        live_apps = {
            "/".join(line.split())
            for line in listed.splitlines()
            if len(line.split()) == 2
        }
        app_rows = [
            f"{app['namespace']}/{app['name']}"
            for app in plan["applications"]
            if f"{app['namespace']}/{app['name']}" in live_apps
        ]
        child_rows = [
            f"{app['namespace']}/{app['name']}"
            for app in plan["applications"]
            if not app["root"] and f"{app['namespace']}/{app['name']}" in live_apps
        ]
        state = (phase, len(app_rows))
        if state != last:
            print(
                f"Pattern deletion phase: {phase}; target Applications remaining: {len(app_rows)}",
                flush=True,
            )
            last = state
        acs_blocker = acs_policy_delete_blocker(plan)
        if acs_blocker:
            raise UninstallError(acs_blocker)
        force_cleanup_known_blockers(plan, plan_path)
        cleanup_deleting_acm_addon_work(plan, plan_path)
        if not pattern_present and not child_rows:
            cleanup_retained_pattern_resources(plan, plan_path)
            cleanup_orphaned_source_csvs(plan, plan_path)
            cleanup_root_tracked_resources(plan, plan_path)
            force_release_empty_root_application(plan, plan_path)
        if not pattern_present and not app_rows:
            return
        time.sleep(10)
    raise UninstallError(
        "Timed out waiting for Pattern and target Applications; collect "
        "finalizer/controller diagnostics and do not clear finalizers"
    )


def restore_protected_metadata(plan: dict[str, Any]) -> None:
    changed = {
        (x["group"], x["kind"], x["namespace"], x["name"])
        for x in plan.get("execution", {}).get("protectedResources", [])
    }
    for item in plan["resources"]:
        if not item.get("present") or not is_protected_resource(item):
            continue
        # The retained object is expected to have the same UID. Restore the
        # original sync-options and remove only the tracking annotation whose
        # value identified one of this Pattern's Applications.
        try:
            current = current_metadata(item)
        except UninstallError:
            continue
        if current["uid"] != item["uid"]:
            raise UninstallError(
                f"Retained object changed during deletion: {item['kind']} {item['name']}"
            )
        original = item.get("syncOptions", "")
        if (
            item["group"],
            item["kind"],
            item["namespace"],
            item["name"],
        ) in changed and current["syncOptions"] != original:
            if original:
                run(
                    [
                        "oc",
                        "annotate",
                        *object_ref(item),
                        f"{SYNC_OPTIONS_ANNOTATION}={original}",
                        "--overwrite",
                    ]
                )
            elif current["syncOptions"]:
                run(
                    ["oc", "annotate", *object_ref(item), f"{SYNC_OPTIONS_ANNOTATION}-"]
                )
        tracking = item.get("trackingId", "")
        owners = {x.rsplit("/", 1)[-1] for x in item.get("owners", [])}
        if (
            tracking
            and tracking.split(":", 1)[0] in owners
            and current["trackingId"] == tracking
        ):
            run(["oc", "annotate", *object_ref(item), f"{TRACKING_ANNOTATION}-"])


def clear_trust_and_owned_maps(plan: dict[str, Any]) -> None:
    for key, resource_type, json_path, name_jsonpath in (
        (
            "proxy",
            "proxy.config.openshift.io",
            "/spec/trustedCA",
            ".spec.trustedCA.name",
        ),
        (
            "image",
            "image.config.openshift.io",
            "/spec/additionalTrustedCA",
            ".spec.additionalTrustedCA.name",
        ),
    ):
        current_uid = run(
            ["oc", "get", resource_type, "cluster", "-o", "jsonpath={.metadata.uid}"]
        ).strip()
        current_name = run(
            [
                "oc",
                "get",
                resource_type,
                "cluster",
                "-o",
                "jsonpath={" + name_jsonpath + "}",
            ],
            check=False,
        ).strip()
        expected = plan["trust"][key]["currentName"]
        if current_uid != plan["trust"][key]["uid"]:
            raise UninstallError(
                f"{resource_type}/cluster UID changed after plan; trust field was not cleared"
            )
        # An empty saved value means the field was already unset at discovery
        # time. Do not issue a JSON Patch remove for a path that does not exist.
        if expected and current_name == expected:
            patch = [
                {"op": "test", "path": f"{json_path}/name", "value": expected},
                {"op": "remove", "path": json_path},
            ]
            run(
                [
                    "oc",
                    "patch",
                    resource_type,
                    "cluster",
                    "--type=json",
                    "-p",
                    json.dumps(patch),
                ]
            )
        elif current_name:
            raise UninstallError(
                f"{resource_type}/cluster trust ref changed after plan; leaving {current_name}"
            )

    source_names = plan["source"]["trustNames"]
    owned = [
        x
        for x in plan["trust"].get("configMaps", [])
        if x["name"]
        in {
            source_names.get("trustedBundle"),
            source_names.get("proxy"),
            source_names.get("image"),
        }
        and (
            x.get("managedBy") in {"ztvp-certificate-manager", "ztvp-certificates"}
            or x.get("certificateBundle") == "true"
            or x.get("sourceAnnotation")
        )
    ]
    # The image registry map in the deployed chart has no identifying label;
    # source name + install-time UID are the evidence for that exact map.
    image_name = source_names.get("image")
    pattern_created = iso_time(plan["pattern"].get("created"))
    for config_map in plan["trust"].get("configMaps", []):
        if (
            config_map["name"] != image_name
            or config_map["namespace"] != "openshift-config"
        ):
            continue
        created = iso_time(config_map.get("created"))
        if (
            pattern_created is not None
            and created is not None
            and created > pattern_created
        ):
            owned.append(config_map)
    active_argocd_namespaces = {
        a.get("metadata", {}).get("namespace", "")
        for a in oc_json("get", "argocd.argoproj.io", "-A").get("items", [])
    }
    seen = set()
    for item in owned:
        configmap_key = item["namespace"], item["name"]
        if configmap_key in seen:
            continue
        seen.add(configmap_key)
        if item["namespace"] in active_argocd_namespaces:
            continue
        current_uid = run(
            [
                "oc",
                "get",
                "configmap",
                item["name"],
                "-n",
                item["namespace"],
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
        ).strip()
        if not current_uid:
            continue
        if current_uid != item["uid"]:
            raise UninstallError(
                f"ConfigMap UID changed; leaving {item['namespace']}/{item['name']}"
            )
        run(
            [
                "oc",
                "delete",
                "configmap",
                item["name"],
                "-n",
                item["namespace"],
                "--wait=true",
                "--timeout=120s",
            ]
        )


def remove_dedicated_argocd(
    plan: dict[str, Any], enabled: bool, plan_path: pathlib.Path
) -> None:
    if not enabled:
        return
    apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    if apps:
        raise UninstallError(
            "Applications remain; the dedicated ArgoCD instance was kept"
        )
    if len(plan["argocdInstances"]) != 1:
        raise UninstallError(
            "The cluster did not have exactly one ArgoCD instance; no ArgoCD was removed"
        )
    item = plan["argocdInstances"][0]
    current_argocds = oc_json("get", "argocd.argoproj.io", "-A").get("items", [])
    unexpected = [
        x
        for x in current_argocds
        if (x.get("metadata", {}).get("namespace"), x.get("metadata", {}).get("name"))
        != (item["namespace"], item["name"])
    ]
    if unexpected:
        raise UninstallError(
            "Another ArgoCD instance exists; keeping the dedicated namespace"
        )
    result = oc_run(
        [
            "oc",
            "get",
            "argocd.argoproj.io",
            item["name"],
            "-n",
            item["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode and "not found" not in result.stderr.lower():
        raise UninstallError(
            "Could not check the dedicated ArgoCD instance; check cluster API access"
        )
    if result.returncode == 0:
        current = json.loads(result.stdout)
        if current.get("metadata", {}).get("uid") != item["uid"]:
            raise UninstallError("ArgoCD instance UID changed; it was kept")
        run(
            [
                "oc",
                "delete",
                "argocd.argoproj.io",
                item["name"],
                "-n",
                item["namespace"],
                "--wait=true",
                "--timeout=300s",
            ]
        )

    # The dedicated ArgoCD namespace is part of the Pattern installation only
    # when it was created after the Pattern and before its sole ArgoCD object.
    # Remove it only after checking that no workloads, custom Pattern resources,
    # or non-system namespace objects remain.
    if item["namespace"] != item["name"]:
        return
    ns_result = oc_run(
        ["oc", "get", "namespace", item["namespace"], "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if ns_result.returncode and "not found" in ns_result.stderr.lower():
        return
    if ns_result.returncode:
        raise UninstallError("Could not inspect the dedicated ArgoCD namespace")
    namespace = json.loads(ns_result.stdout)
    ns_meta = namespace.get("metadata", {})
    ns_created = iso_time(ns_meta.get("creationTimestamp"))
    pattern_created = iso_time(plan.get("pattern", {}).get("created"))
    argocd_created = iso_time(item.get("created"))
    ownership_confirmation = plan.get("execution", {}).get(
        "dedicatedArgocdNamespaceOwnershipAcknowledged", {}
    )
    confirmed_pre_pattern_namespace = bool(
        ownership_confirmation.get("at")
        and ownership_confirmation.get("basis")
        and ns_created
        and argocd_created
        and ns_created <= argocd_created
    )
    time_proves_ownership = bool(
        ns_created
        and pattern_created
        and argocd_created
        and ns_created > pattern_created
        and ns_created <= argocd_created
    )
    if (
        not ns_meta.get("uid")
        or not ns_created
        or not pattern_created
        or not argocd_created
        or (not time_proves_ownership and not confirmed_pre_pattern_namespace)
    ):
        print(
            f"Keeping namespace {item['namespace']}; its creation time does not prove it belongs to this Pattern.",
            flush=True,
        )
        return

    if any(
        x.get("metadata", {}).get("namespace") == item["namespace"]
        for x in current_argocds
    ):
        raise UninstallError("An ArgoCD resource remains in its dedicated namespace")
    tracked = [
        x
        for x in all_inventory_resources(plan)
        if x.get("namespace") == item["namespace"]
    ]
    tracked_live = query_tracked_refs(tracked, allow_missing=True)
    target_residue = [x for x in tracked if resource_ref(x) in tracked_live]
    if target_residue:
        raise UninstallError(
            "Pattern-tracked resources remain in the ArgoCD namespace; refusing namespace deletion"
        )

    def list_names(resource_type: str) -> set[str]:
        query = oc_run(
            [
                "oc",
                "get",
                resource_type,
                "-n",
                item["namespace"],
                "-o",
                "custom-columns=NAME:.metadata.name",
                "--no-headers",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if query.returncode:
            message = (query.stderr or query.stdout).lower()
            if any(
                x in message
                for x in (
                    "not found",
                    "doesn't have a resource type",
                    "could not find the requested resource",
                )
            ):
                return set()
            raise UninstallError(
                f"Could not inspect {resource_type} in namespace {item['namespace']}"
            )
        return {
            line.strip()
            for line in query.stdout.splitlines()
            if line.strip() and not line.startswith("<")
        }

    workload_types = (
        "pods",
        "deployments.apps",
        "statefulsets.apps",
        "daemonsets.apps",
        "jobs.batch",
        "cronjobs.batch",
        "services",
        "routes.route.openshift.io",
        "persistentvolumeclaims",
        "resourcequotas",
        "limitranges",
        "networkpolicies.networking.k8s.io",
        "subscriptions.operators.coreos.com",
    )
    workloads = {
        kind: sorted(names) for kind in workload_types if (names := list_names(kind))
    }
    if workloads:
        raise UninstallError(
            f"Keeping namespace {item['namespace']}; namespaced workloads or consumers remain: {workloads}"
        )

    operator_groups = oc_json("get", "operatorgroups.operators.coreos.com", "-A").get(
        "items", []
    )
    targeting_operator_groups = [
        group
        for group in operator_groups
        if group.get("metadata", {}).get("namespace") == item["namespace"]
        or item["namespace"] in group.get("spec", {}).get("targetNamespaces", [])
    ]
    if targeting_operator_groups:
        raise UninstallError(
            f"Keeping namespace {item['namespace']}; an OperatorGroup still targets it"
        )

    # OLM copies cluster-wide CSVs into namespaces for discovery. Validate
    # each copy against its source namespace and CSV. An orphaned copy can be
    # removed only with explicit namespace ownership confirmation, a live
    # source CSV, and no OperatorGroup targeting this namespace.
    copied_csvs = oc_json(
        "get", "clusterserviceversions.operators.coreos.com", "-n", item["namespace"]
    ).get("items", [])
    subscriptions = oc_json("get", "subscriptions.operators.coreos.com", "-A").get(
        "items", []
    )
    verified_csv_copies = []
    for csv in copied_csvs:
        metadata = csv.get("metadata", {})
        csv_name = metadata.get("name", "")
        copied_from = metadata.get("labels", {}).get("olm.copiedFrom", "")
        if not csv_name or not copied_from:
            raise UninstallError(
                f"Keeping namespace {item['namespace']}; CSV {csv_name or '<unnamed>'} is not identified as an OLM copy"
            )
        source_namespace = copied_from
        source = oc_run(
            [
                "oc",
                "get",
                "clusterserviceversion",
                csv_name,
                "-n",
                source_namespace,
                "-o",
                "json",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if source.returncode:
            raise UninstallError(
                f"Keeping namespace {item['namespace']}; source CSV {source_namespace}/{csv_name} is missing"
            )
        source_csv = json.loads(source.stdout)
        if source_csv.get("status", {}).get("phase") != "Succeeded":
            raise UninstallError(
                f"Keeping namespace {item['namespace']}; source CSV {source_namespace}/{csv_name} is not Succeeded"
            )
        source_sub = next(
            (
                sub
                for sub in subscriptions
                if sub.get("metadata", {}).get("namespace") == source_namespace
                and sub.get("status", {}).get("installedCSV") == csv_name
            ),
            None,
        )
        if not source_sub and not confirmed_pre_pattern_namespace:
            raise UninstallError(
                f"Keeping namespace {item['namespace']}; no active Subscription verifies OLM copy {csv_name}"
            )
        verified_csv_copies.append(
            {
                "name": csv_name,
                "uid": metadata.get("uid", ""),
                "copiedFrom": copied_from,
                "sourceNamespace": source_namespace,
                "sourceUID": source_csv.get("metadata", {}).get("uid", ""),
                "subscription": (
                    source_sub.get("metadata", {}).get("name", "") if source_sub else ""
                ),
                "subscriptionUID": (
                    source_sub.get("metadata", {}).get("uid", "") if source_sub else ""
                ),
                "sourceSubscriptionActive": bool(source_sub),
            }
        )
    allowed_metadata = {
        "configmaps": {
            "config-service-cabundle",
            "config-trusted-cabundle",
            "kube-root-ca.crt",
            "openshift-service-ca.crt",
        },
        "serviceaccounts": {"builder", "default", "deployer"},
        "roles.rbac.authorization.k8s.io": set(),
        "rolebindings.rbac.authorization.k8s.io": {
            "system:deployers",
            "system:image-builders",
            "system:image-pullers",
        },
    }
    for resource_type, allowed in allowed_metadata.items():
        names = list_names(resource_type)
        extra = names - allowed
        if extra:
            raise UninstallError(
                f"Keeping namespace {item['namespace']}; review {resource_type}: {sorted(extra)}"
            )
    secret_names = list_names("secrets")
    extra_secrets = {
        x
        for x in secret_names
        if not any(
            x.startswith(f"{account}-dockercfg-")
            for account in ("builder", "default", "deployer")
        )
    }
    if extra_secrets:
        raise UninstallError(
            f"Keeping namespace {item['namespace']}; review Secret names: {sorted(extra_secrets)}"
        )

    recovery = plan.setdefault("execution", {}).get("dedicatedArgocdNamespace", {})
    if recovery and recovery.get("uid") != ns_meta["uid"]:
        raise UninstallError(
            "Dedicated ArgoCD namespace UID changed; refusing deletion"
        )
    plan.setdefault("execution", {})["dedicatedArgocdNamespace"] = {
        "name": item["namespace"],
        "uid": ns_meta["uid"],
        "created": ns_meta.get("creationTimestamp", ""),
        "evidence": (
            "administrator-confirmed fresh ZTVP namespace; no target resources, workloads, "
            "or OperatorGroup targets remain"
            if confirmed_pre_pattern_namespace
            else "created after the Pattern and no later than its sole ArgoCD; "
            "no target resources or workloads remain"
        ),
        "olmCopiedCSVs": verified_csv_copies,
    }
    write_private(plan_path, plan)
    delete = oc_run(
        ["oc", "delete", "namespace", item["namespace"], "--wait=false"],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if delete.returncode and "not found" not in delete.stderr.lower():
        raise UninstallError(
            f"Could not request deletion of dedicated namespace {item['namespace']}"
        )
    pause_at_start = access_pause_total()
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline + access_pause_total() - pause_at_start:
        current = oc_run(
            [
                "oc",
                "get",
                "namespace",
                item["namespace"],
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if current.returncode and "not found" in current.stderr.lower():
            plan["execution"]["dedicatedArgocdNamespace"]["removedAt"] = (
                dt.datetime.now(dt.timezone.utc).isoformat()
            )
            write_private(plan_path, plan)
            print(
                f"Removed empty dedicated ArgoCD namespace {item['namespace']} (UID {ns_meta['uid']}).",
                flush=True,
            )
            return
        if current.returncode == 0 and current.stdout.strip() != ns_meta["uid"]:
            raise UninstallError(
                "Dedicated ArgoCD namespace was replaced during deletion"
            )
        time.sleep(5)
    raise UninstallError(
        f"Timed out deleting dedicated ArgoCD namespace {item['namespace']}"
    )


def uninstall(
    plan_path: pathlib.Path,
    confirm: str,
    timeout: int,
    clear_trust: bool,
    remove_argocd: bool,
    allow_older_tracked: bool,
    delete_completed_pods: bool,
    force: bool,
    confirm_dedicated_argocd_namespace: bool = False,
) -> None:
    plan = read_plan(plan_path)
    digest = plan["digest"]
    if len(confirm) < 12 or not digest.startswith(confirm.lower()):
        raise UninstallError(f"Confirmation must be a prefix of plan digest {digest}")
    set_expected_cluster_context(plan.get("cluster", {}))
    ensure_cluster_access()
    if confirm_dedicated_argocd_namespace and not remove_argocd:
        raise UninstallError(
            "Namespace ownership confirmation requires --remove-dedicated-argocd"
        )
    ensure_deletion_safe(plan, clear_trust, allow_older_tracked, delete_completed_pods)
    current_app_identity(plan)

    # Refresh all resource UIDs in grouped, metadata-only API reads.
    live = query_tracked_refs(plan["resources"])
    old_uids = {
        (r["group"], r["kind"], r["namespace"], r["name"]): r.get("uid")
        for r in plan["resources"]
    }
    new_uids = {key: live.get(key, {}).get("uid", "") for key in old_uids}
    if old_uids != new_uids:
        raise UninstallError(
            "Tracked resource inventory changed since plan; rerun plan"
        )

    print(
        "Freezing Argo automatic sync and protecting pre-existing/shared resources…",
        flush=True,
    )
    deleted_pods = delete_completed_tekton_pods(plan, delete_completed_pods)
    frozen_apps = freeze_automatic_sync(plan)
    protected = protect_resources(plan)
    patched_noobaa = patch_noobaa(plan)
    plan["execution"] = {
        "startedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "clearZtvpTrust": clear_trust,
        "removeDedicatedArgoCD": remove_argocd,
        "allowOlderTrackedResources": allow_older_tracked,
        "planDigest": digest,
        "automaticSyncDisabled": frozen_apps,
        "protectedResources": protected,
        "noobaaCleanupOptIn": patched_noobaa,
        "deletedCompletedTektonPods": deleted_pods,
        "stage": "child-applications",
        "deletedApplications": [],
        "forceMode": force,
    }
    if confirm_dedicated_argocd_namespace:
        plan["execution"]["dedicatedArgocdNamespaceOwnershipAcknowledged"] = {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "basis": (
                "administrator confirmed the namespace belongs to the dedicated ZTVP "
                "installation on a fresh cluster"
            ),
        }
    write_private(plan_path, plan)

    delete_child_applications_reverse_wave(plan, timeout, plan_path)
    cleanup_retained_pattern_resources(plan, plan_path)
    start_pattern_deletion(plan, plan_path)
    wait_for_pattern_cleanup(plan, timeout, plan_path)
    restore_protected_metadata(plan)
    remove_dedicated_argocd(plan, remove_argocd, plan_path)
    if clear_trust:
        clear_trust_and_owned_maps(plan)
    plan["execution"]["stage"] = "complete"
    plan["execution"]["completedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    write_private(plan_path, plan)
    print(
        "Pattern and target Applications are gone. Run verify to inventory retained OLM/shared resources.",
        flush=True,
    )


def validate_resume_state(plan: dict[str, Any]) -> None:
    context = get_cluster_context()
    if context != {k: plan["cluster"][k] for k in ("user", "server")}:
        raise UninstallError(
            "Cluster user or API server changed since the uninstall started"
        )

    pattern = plan["pattern"]
    result = oc_run(
        [
            "oc",
            "get",
            "pattern.gitops.hybrid-cloud-patterns.io",
            pattern["name"],
            "-n",
            pattern["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode and "not found" not in result.stderr.lower():
        raise UninstallError(
            "Could not verify the Pattern before resuming; check cluster API access"
        )
    if result.returncode == 0:
        live_pattern = json.loads(result.stdout)
        meta = live_pattern.get("metadata", {})
        if meta.get("uid") != pattern["uid"]:
            raise UninstallError(
                "A different Pattern now has the recorded name; refusing to resume"
            )

    live_apps = oc_json("get", "applications.argoproj.io", "-A").get("items", [])
    by_ref = {
        f"{a.get('metadata', {}).get('namespace')}/{a.get('metadata', {}).get('name')}": a
        for a in live_apps
    }
    for recorded in plan["applications"]:
        ref = f"{recorded['namespace']}/{recorded['name']}"
        current = by_ref.get(ref)
        if current and current.get("metadata", {}).get("uid") != recorded["uid"]:
            raise UninstallError(
                f"A different Application now has the recorded name; refusing to resume: {ref}"
            )


def resume_uninstall(
    plan_path: pathlib.Path,
    confirm: str,
    timeout: int,
    force: bool,
    confirm_dedicated_argocd_namespace: bool = False,
) -> None:
    plan = read_plan(plan_path)
    digest = plan["digest"]
    if len(confirm) < 12 or not digest.startswith(confirm.lower()):
        raise UninstallError(f"Confirmation must be a prefix of plan digest {digest}")
    set_expected_cluster_context(plan.get("cluster", {}))
    ensure_cluster_access()
    execution = plan.get("execution", {})
    if not execution.get("startedAt"):
        raise UninstallError(
            "No uninstall execution is recorded in this plan; use uninstall to start one"
        )
    if force:
        execution["forceMode"] = True
        write_private(plan_path, plan)
    if confirm_dedicated_argocd_namespace:
        if not execution.get("removeDedicatedArgoCD", False):
            raise UninstallError(
                "Namespace ownership confirmation requires a plan with dedicated ArgoCD cleanup enabled"
            )
        execution["dedicatedArgocdNamespaceOwnershipAcknowledged"] = {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "basis": (
                "administrator confirmed the namespace belongs to the dedicated ZTVP "
                "installation on a fresh cluster"
            ),
        }
        write_private(plan_path, plan)
    if execution.get("completedAt"):
        if execution.get("removeDedicatedArgoCD", False):
            remove_dedicated_argocd(plan, True, plan_path)
        if execution.get("clearZtvpTrust", False):
            clear_trust_and_owned_maps(plan)
        if force:
            cleanup_orphaned_source_csvs(plan, plan_path)
        print(
            "The recorded uninstall cleanup is complete; run verify for the current cluster state.",
            flush=True,
        )
        return
    ensure_recovery_inventory(plan, plan_path)
    validate_resume_state(plan)
    newly_protected = protect_resources(plan)
    known_protected = {
        (x.get("group"), x.get("kind"), x.get("namespace"), x.get("name"), x.get("uid"))
        for x in plan.get("execution", {}).get("protectedResources", [])
    }
    for item in newly_protected:
        key = (
            item.get("group"),
            item.get("kind"),
            item.get("namespace"),
            item.get("name"),
            item.get("uid"),
        )
        if key not in known_protected:
            plan.setdefault("execution", {}).setdefault(
                "protectedResources", []
            ).append(item)
            known_protected.add(key)
    write_private(plan_path, plan)
    pattern = plan["pattern"]
    pattern_result = oc_run(
        [
            "oc",
            "get",
            "pattern.gitops.hybrid-cloud-patterns.io",
            pattern["name"],
            "-n",
            pattern["namespace"],
            "-o",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    pattern_deleting = pattern_result.returncode != 0
    if pattern_result.returncode == 0:
        live_pattern = json.loads(pattern_result.stdout)
        pattern_deleting = bool(
            live_pattern.get("metadata", {}).get("deletionTimestamp")
        )
    if not pattern_deleting:
        print(
            "Resuming reverse-wave child Application removal; the Pattern and root Application remain available.",
            flush=True,
        )
        delete_child_applications_reverse_wave(plan, timeout, plan_path)
        cleanup_retained_pattern_resources(plan, plan_path)
        start_pattern_deletion(plan, plan_path)
    else:
        print(
            "Resuming the existing Pattern deletion; no new Pattern delete will be issued.",
            flush=True,
        )
    wait_for_pattern_cleanup(plan, timeout, plan_path)
    restore_protected_metadata(plan)
    remove_dedicated_argocd(
        plan, execution.get("removeDedicatedArgoCD", False), plan_path
    )
    if execution.get("clearZtvpTrust", False):
        clear_trust_and_owned_maps(plan)
    execution["stage"] = "complete"
    execution["completedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
    write_private(plan_path, plan)
    print(
        "Pattern and target Applications are gone. Run verify to inventory retained OLM/shared resources.",
        flush=True,
    )


def acm_addon_finalizer_resource(
    plan: dict[str, Any], namespace: str, name: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the one ACM-generated add-on object allowed by force recovery.

    ACM creates local-cluster add-ons outside the Argo resource tree. This
    exception is tied to the plan's Argo-tracked MultiClusterHub and Git
    configuration, and is allowed only after its owned ManifestWork and agent
    Deployment have already disappeared.
    """
    expected_apps = {x["name"] for x in plan.get("source", {}).get("expectedApps", [])}
    if not {"acm", "acm-managed-clusters"}.issubset(expected_apps):
        raise UninstallError(
            "ACM add-on recovery is not enabled by the deployed Pattern source"
        )
    if (namespace, name) != ("local-cluster", "config-policy-controller"):
        raise UninstallError(
            "Only the source-owned local-cluster config-policy-controller add-on is eligible"
        )

    mch = next(
        (
            r
            for r in plan.get("resources", [])
            if r["kind"] == "MultiClusterHub"
            and r["name"] == "multiclusterhub"
            and r["namespace"] == "open-cluster-management"
            and any(x.endswith("/acm") for x in r.get("owners", []))
        ),
        None,
    )
    if not mch:
        raise UninstallError(
            "The plan does not contain the Argo-tracked ACM MultiClusterHub"
        )
    live_mch = oc_json(
        "get",
        "multiclusterhub.operator.open-cluster-management.io",
        mch["name"],
        "-n",
        mch["namespace"],
    )
    mch_meta = live_mch.get("metadata", {})
    if mch_meta.get("uid") != mch["uid"] or not mch_meta.get("deletionTimestamp"):
        raise UninstallError(
            "The recorded MultiClusterHub is not the same deleting object"
        )

    clusters = run(
        [
            "oc",
            "get",
            "managedclusters.cluster.open-cluster-management.io",
            "-o",
            "custom-columns=NAME:.metadata.name",
            "--no-headers",
        ],
        check=False,
    )
    if {line.strip() for line in clusters.splitlines() if line.strip()} != {
        "local-cluster"
    }:
        raise UninstallError(
            "ACM add-on force recovery requires local-cluster to be the only ManagedCluster"
        )
    cluster = oc_json(
        "get", "managedcluster.cluster.open-cluster-management.io", "local-cluster"
    )
    cluster_meta = cluster.get("metadata", {})
    pattern_created = iso_time(plan["pattern"].get("created"))
    cluster_created = iso_time(cluster_meta.get("creationTimestamp"))
    if (
        not cluster_meta.get("deletionTimestamp")
        or not cluster_created
        or not pattern_created
        or cluster_created <= pattern_created
    ):
        raise UninstallError(
            "local-cluster is not a Pattern-era ManagedCluster already being deleted"
        )

    item: dict[str, Any] = {
        "group": "addon.open-cluster-management.io",
        "kind": "ManagedClusterAddOn",
        "namespace": namespace,
        "name": name,
        "trackingId": "",
        "uid": "",
        "owners": [],
        "derivedFrom": f"{mch['kind']}/{mch['namespace']}/{mch['name']}",
    }
    live = oc_json(
        "get",
        "managedclusteraddon.addon.open-cluster-management.io",
        name,
        "-n",
        namespace,
    )
    meta = live.get("metadata", {})
    addon_created = iso_time(meta.get("creationTimestamp"))
    deletion = iso_time(meta.get("deletionTimestamp"))
    if not addon_created or addon_created <= pattern_created or not deletion:
        raise UninstallError(
            "The add-on is not a Pattern-era object already in deletion"
        )
    item["uid"] = meta.get("uid", "")
    owners = meta.get("ownerReferences", [])
    if not any(
        x.get("kind") == "ClusterManagementAddOn" and x.get("name") == name
        for x in owners
    ):
        raise UninstallError(
            "The add-on owner reference does not match the expected ACM controller"
        )
    expected_finalizer = "addon.open-cluster-management.io/addon-pre-delete"
    if meta.get("finalizers", []) != [expected_finalizer]:
        raise UninstallError(
            "The add-on finalizer list differs from the known pre-delete blocker"
        )
    if (
        dt.datetime.now(dt.timezone.utc) - deletion
    ).total_seconds() < FORCE_MIN_DELETE_AGE_SECONDS:
        raise UninstallError(
            "The ACM add-on has not been deleting for at least three minutes"
        )

    works = run(
        [
            "oc",
            "get",
            "manifestworks.work.open-cluster-management.io",
            "-n",
            namespace,
            "-o",
            'jsonpath={range .items[*]}{.metadata.name}{"\\t"}'
            '{range .metadata.ownerReferences[*]}{.uid}{","}{end}{"\\n"}{end}',
        ],
        check=False,
    )
    addon_uid = str(item["uid"])
    if any(
        addon_uid in line.split("\t", 1)[1]
        for line in works.splitlines()
        if "\t" in line
    ):
        raise UninstallError(
            "An owner-referenced ManifestWork still exists; delete it and allow its cleanup first"
        )
    deployment = oc_run(
        [
            "oc",
            "get",
            "deployment",
            "config-policy-controller",
            "-n",
            "open-cluster-management-agent-addon",
            "-o",
            "name",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if deployment.returncode == 0:
        raise UninstallError(
            "The config-policy-controller agent Deployment still exists; allow addon cleanup to remove it first"
        )
    if "not found" not in deployment.stderr.lower():
        raise UninstallError(
            "Could not confirm removal of the config-policy-controller agent Deployment"
        )
    return item, live


def validate_acm_mch_force_context(plan: dict[str, Any], item: dict[str, Any]) -> None:
    """Allow MCH finalizer release only after its known ACM teardown is gone."""
    expected_apps = {x["name"] for x in plan.get("source", {}).get("expectedApps", [])}
    if not {"acm", "acm-managed-clusters"}.issubset(expected_apps):
        raise UninstallError(
            "ACM MCH finalizer recovery is not enabled by the deployed Pattern source"
        )
    if item.get("kind") != "MultiClusterHub" or item.get("name") != "multiclusterhub":
        raise UninstallError(
            "The ACM finalizer guard applies only to the inventoried MultiClusterHub"
        )

    absent_namespaces = (
        "local-cluster",
        "open-cluster-management-hub",
        "open-cluster-management-agent-addon",
    )
    for namespace in absent_namespaces:
        result = oc_run(
            ["oc", "get", "namespace", namespace, "-o", "name"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode == 0:
            raise UninstallError(
                f"ACM dependent namespace {namespace} still exists; retain the MCH finalizer"
            )
        if "not found" not in result.stderr.lower():
            raise UninstallError(
                f"Could not verify ACM dependent namespace {namespace}"
            )

    related_apis = (
        "managedclusters.cluster.open-cluster-management.io",
        "managedclusteraddons.addon.open-cluster-management.io",
        "manifestworks.work.open-cluster-management.io",
        "multiclusterengines.multicluster.openshift.io",
    )
    for resource in related_apis:
        result = oc_run(
            ["oc", "get", resource, "-A", "-o", "name"],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if result.returncode == 0 and result.stdout.strip():
            raise UninstallError(
                f"ACM dependent resource remains ({resource}); retain the MCH finalizer"
            )
        if result.returncode and not any(
            message in result.stderr.lower()
            for message in (
                "not found",
                "doesn't have a resource type",
                "doesn't have resource type",
                "could not find the requested resource",
            )
        ):
            raise UninstallError(
                f"Could not verify ACM dependent resources ({resource})"
            )

    app = oc_run(
        [
            "oc",
            "get",
            "application.argoproj.io",
            "acm-managed-clusters",
            "-n",
            "vp-gitops",
            "-o",
            "name",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if app.returncode == 0:
        raise UninstallError(
            "ACM managed-clusters Application still exists; retain the MCH finalizer"
        )
    if "not found" not in app.stderr.lower():
        raise UninstallError(
            "Could not verify removal of the ACM managed-clusters Application"
        )


def force_remove_application_finalizer(
    plan: dict[str, Any],
    plan_path: pathlib.Path,
    namespace: str,
    name: str,
    finalizer: str,
) -> None:
    """Release a stuck Argo cascade only after its inventoried resources are gone."""
    item = next(
        (
            a
            for a in plan["applications"]
            if a["namespace"] == namespace and a["name"] == name
        ),
        None,
    )
    if not item:
        raise UninstallError(
            "Application is not part of the saved Pattern/Git inventory"
        )
    allowed = {
        "resources-finalizer.argocd.argoproj.io",
        "resources-finalizer.argocd.argoproj.io/foreground",
    }
    if finalizer not in allowed:
        raise UninstallError(
            "Only an Argo resource cascade finalizer can be released on an inventoried Application"
        )

    result = oc_run(
        ["oc", "get", "application.argoproj.io", name, "-n", namespace, "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        if "not found" in result.stderr.lower():
            print(f"Application {namespace}/{name} is already gone.", flush=True)
            return
        raise UninstallError(
            "Could not inspect the Application; check cluster API access"
        )
    live = json.loads(result.stdout)
    if live is None:
        raise UninstallError(
            "Could not load the resource selected for finalizer recovery"
        )
    meta = live.get("metadata", {})
    if meta.get("uid") != item["uid"]:
        raise UninstallError(
            "Application UID differs from the saved plan; refusing force recovery"
        )
    if (
        meta.get("labels", {}).get("validatedpatterns.io/pattern")
        != plan["pattern"]["name"]
    ):
        raise UninstallError("Application no longer carries the recorded Pattern label")
    deleted = iso_time(meta.get("deletionTimestamp"))
    if not deleted:
        raise UninstallError(
            "Application is not already deleting; force recovery will not initiate deletion"
        )
    age = (dt.datetime.now(dt.timezone.utc) - deleted).total_seconds()
    if age < FORCE_MIN_DELETE_AGE_SECONDS:
        raise UninstallError(
            f"Application has been deleting for {int(age)}s; wait at least {FORCE_MIN_DELETE_AGE_SECONDS}s"
        )
    finalizers = meta.get("finalizers", [])
    if finalizer not in finalizers:
        raise UninstallError(
            "The requested Argo finalizer is not present on the live Application"
        )

    app_ref = f"{namespace}/{name}"
    residual = []
    for resource in all_inventory_resources(plan):
        if app_ref not in resource.get("owners", []):
            continue
        check = oc_run(
            ["oc", "get", *object_ref(resource), "-o", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if check.returncode:
            message = (check.stderr or check.stdout).lower()
            if "not found" in message or "doesn't have a resource type" in message:
                continue
            raise UninstallError(
                f"Could not verify {resource['kind']} {resource['namespace']}/{resource['name']}"
            )
        current = json.loads(check.stdout).get("metadata", {})
        if is_protected_resource(resource):
            if current.get("uid") == resource.get("uid") and current.get(
                "deletionTimestamp"
            ):
                raise UninstallError(
                    f"Protected resource {resource['kind']} {resource['namespace']}/{resource['name']} "
                    "is already deleting; refusing to release the root Application finalizer"
                )
            continue
        if current.get("uid") != resource.get("uid"):
            raise UninstallError(
                f"A tracked resource was replaced while checking {app_ref}: {resource['kind']} {resource['name']}"
            )
        residual.append(
            f"{resource['kind']} {resource['namespace']}/{resource['name']}"
        )
    if residual:
        sample = ", ".join(residual[:8])
        more = f" and {len(residual) - 8} more" if len(residual) > 8 else ""
        raise UninstallError(
            f"Cannot release {app_ref} finalizer while {len(residual)} inventoried resources remain: {sample}{more}. "
            "Delete or resolve those resources first."
        )

    index = finalizers.index(finalizer)
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": item["uid"]},
        {
            "op": "test",
            "path": "/metadata/deletionTimestamp",
            "value": meta["deletionTimestamp"],
        },
        {
            "op": "test",
            "path": "/metadata/labels/validatedpatterns.io~1pattern",
            "value": plan["pattern"]["name"],
        },
        {"op": "test", "path": "/metadata/finalizers", "value": finalizers},
        {"op": "remove", "path": f"/metadata/finalizers/{index}"},
    ]
    run(
        [
            "oc",
            "patch",
            "application.argoproj.io",
            name,
            "-n",
            namespace,
            "--type=json",
            "-p",
            json.dumps(patch),
        ]
    )
    record = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "resource": f"Application/{namespace}/{name}",
        "uid": item["uid"],
        "finalizer": finalizer,
        "controllerFinalizerRemoval": False,
        "note": "Argo cascade released after all non-protected resources owned by this Application were absent.",
    }
    plan.setdefault("execution", {}).setdefault("forceFinalizerRemovals", []).append(
        record
    )
    write_private(plan_path, plan)
    print(
        f"Released Argo cascade finalizer on Application/{namespace}/{name} (UID {item['uid']}).",
        flush=True,
    )


def force_remove_finalizer(
    plan_path: pathlib.Path,
    confirm: str,
    resource_id: str,
    finalizer: str,
    allow_controller_finalizer: bool,
    confirm_acs_policy_absent: bool = False,
) -> None:
    """Remove one finalizer from one already-deleting, inventoried Argo resource.

    This is a deliberately narrow recovery path. It never starts deletion, and
    it never selects resources by label or name alone: the saved plan UID,
    Argo tracking ID, current cluster, deletion timestamp, and finalizer list
    must all match at the instant of the JSON Patch.
    """
    plan = read_plan(plan_path)
    digest = plan["digest"]
    if len(confirm) < 12 or not digest.startswith(confirm.lower()):
        raise UninstallError(f"Confirmation must be a prefix of plan digest {digest}")
    set_expected_cluster_context(plan.get("cluster", {}))
    ensure_cluster_access()
    execution = plan.get("execution", {})
    if not execution.get("startedAt") or execution.get("completedAt"):
        raise UninstallError("Force recovery requires a started, incomplete uninstall")
    ensure_recovery_inventory(plan, plan_path)
    context = get_cluster_context()
    if context != {k: plan["cluster"][k] for k in ("user", "server")}:
        raise UninstallError(
            "Cluster user or API server changed since the uninstall started"
        )
    validate_resume_state(plan)
    if not finalizer:
        raise UninstallError("Specify the exact finalizer to remove")
    argo_application_finalizer = resource_id.lower().startswith(
        "application/"
    ) and finalizer in {
        "resources-finalizer.argocd.argoproj.io",
        "resources-finalizer.argocd.argoproj.io/foreground",
    }
    if (
        finalizer != "foregroundDeletion"
        and not allow_controller_finalizer
        and not argo_application_finalizer
    ):
        raise UninstallError(
            "Removing a controller finalizer requires "
            "--allow-controller-finalizer-removal after its cleanup impact is reviewed"
        )

    parts = resource_id.split("/", 2)
    if len(parts) != 3 or not parts[0] or not parts[2]:
        raise UninstallError(
            "Resource must be KIND/NAMESPACE/NAME from the saved plan; use "
            "KIND/cluster/NAME for cluster-scoped resources"
        )
    kind, namespace, name = parts
    if namespace == "cluster":
        namespace = ""
    if confirm_acs_policy_absent and kind.lower() != "securitypolicy":
        raise UninstallError(
            "--confirm-acs-policy-absent-from-central applies only to an inventoried ACS SecurityPolicy"
        )
    if kind.lower() == "application":
        if namespace == "":
            raise UninstallError(
                "An Argo Application is namespaced; use Application/NAMESPACE/NAME"
            )
        if finalizer not in {
            "resources-finalizer.argocd.argoproj.io",
            "resources-finalizer.argocd.argoproj.io/foreground",
        }:
            raise UninstallError(
                "For an Application, specify its Argo resource cascade finalizer"
            )
        force_remove_application_finalizer(plan, plan_path, namespace, name, finalizer)
        return
    matches = [
        r
        for r in all_inventory_resources(plan)
        if r["kind"].lower() == kind.lower()
        and r["namespace"] == namespace
        and r["name"] == name
    ]
    derived_acm_addon = False
    if len(matches) == 1:
        item = matches[0]
        live = None
    elif not matches and kind.lower() == "managedclusteraddon":
        item, live = acm_addon_finalizer_resource(plan, namespace, name)
        derived_acm_addon = True
    else:
        raise UninstallError(
            "Resource is not a unique entry in the saved Argo/Git inventory or supported ACM add-on recovery"
        )
    is_acs_policy = (
        item["kind"] == "SecurityPolicy" and item.get("group") == "config.stackrox.io"
    )
    if confirm_acs_policy_absent and not is_acs_policy:
        raise UninstallError(
            "--confirm-acs-policy-absent-from-central applies only to an inventoried ACS SecurityPolicy"
        )
    if is_acs_policy:
        if not confirm_acs_policy_absent:
            raise UninstallError(
                "ACS policy finalizers are protected by default. First verify the connected Central. "
                "Only if an ACS administrator confirms no matching policy exists there, use "
                "--allow-controller-finalizer-removal --confirm-acs-policy-absent-from-central; "
                "then verify Central again after deletion."
            )
        if finalizer != "securitypolicies.config.stackrox.io/finalizer":
            raise UninstallError(
                "Only the exact ACS SecurityPolicy finalizer can use this recovery path"
            )
    if (
        item["kind"] == "MultiClusterHub"
        and finalizer == "finalizer.operator.open-cluster-management.io"
    ):
        validate_acm_mch_force_context(plan, item)
    if not derived_acm_addon and (
        is_protected_resource(item)
        or not item.get("present")
        or not item.get("uid")
        or (not item.get("trackingId") and not item.get("ownershipEvidence"))
    ):
        raise UninstallError(
            "Resource is protected or lacks a recorded UID/ownership record; refusing force recovery"
        )
    if not derived_acm_addon:
        owners = set(item.get("owners", []))
        tracked_app = item["trackingId"].split(":", 1)[0]
        if item.get("trackingId"):
            if not any(owner.endswith("/" + tracked_app) for owner in owners):
                raise UninstallError(
                    "Resource tracking owner does not match an inventoried Pattern Application"
                )
        elif not owners or not item.get("ownershipEvidence"):
            raise UninstallError("Operator resource owner evidence is incomplete")
        live = oc_json("get", *object_ref(item))
    if live is None:
        raise UninstallError(
            "Could not load the resource selected for finalizer recovery"
        )
    meta = live.get("metadata", {})
    if not derived_acm_addon:
        validate_inventory_object(plan, item, meta)
    elif meta.get("uid") != item["uid"]:
        raise UninstallError(
            "Live resource UID differs from the saved plan; refusing force recovery"
        )
    deleting = iso_time(meta.get("deletionTimestamp"))
    if not deleting:
        raise UninstallError(
            "Resource is not already deleting; force recovery will not initiate deletion"
        )
    age = (dt.datetime.now(dt.timezone.utc) - deleting).total_seconds()
    if age < FORCE_MIN_DELETE_AGE_SECONDS:
        raise UninstallError(
            f"Resource has been deleting for {int(age)}s; wait at least "
            f"{FORCE_MIN_DELETE_AGE_SECONDS}s before force recovery"
        )
    finalizers = meta.get("finalizers", [])
    if finalizer not in finalizers:
        raise UninstallError("The requested finalizer is not on the live resource")

    index = finalizers.index(finalizer)
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": item["uid"]},
        {
            "op": "test",
            "path": "/metadata/deletionTimestamp",
            "value": meta["deletionTimestamp"],
        },
        {"op": "test", "path": "/metadata/finalizers", "value": finalizers},
        {"op": "remove", "path": f"/metadata/finalizers/{index}"},
    ]
    if not derived_acm_addon:
        patch.insert(
            2,
            {
                "op": "test",
                "path": "/metadata/annotations/"
                + TRACKING_ANNOTATION.replace("/", "~1"),
                "value": item["trackingId"],
            },
        )
    run(["oc", "patch", *object_ref(item), "--type=json", "-p", json.dumps(patch)])

    record = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "resource": resource_id,
        "uid": item["uid"],
        "trackingId": item["trackingId"],
        "finalizer": finalizer,
        "derivedFrom": item.get("derivedFrom", ""),
        "controllerFinalizerRemoval": finalizer != "foregroundDeletion",
        "note": (
            "ACS administrator confirmed no matching Central policy; exact Kubernetes "
            "finalizer removed after UID/tracking/deletion-state checks. "
            "Verify Central inventory and dependent cleanup separately."
            if is_acs_policy
            else "Finalizer removed after exact UID/tracking/deletion-state checks; "
            "dependent cleanup may need separate verification."
        ),
    }
    execution.setdefault("forceFinalizerRemovals", []).append(record)
    write_private(plan_path, plan)
    print(
        f"Removed {finalizer} from inventoried {resource_id} (UID {item['uid']}).",
        flush=True,
    )
    print(
        "This only releases the already-running delete; resume Pattern/Argo cleanup "
        "and verify dependent resources afterward.",
        flush=True,
    )
    if is_acs_policy:
        print(
            "Verify that no matching policy remains in the connected ACS Central, then "
            "run resume with the same plan and digest.",
            flush=True,
        )
