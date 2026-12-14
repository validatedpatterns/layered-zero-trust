"""Post-uninstall inventory and verification reporting."""

from __future__ import annotations

import json
import pathlib
from typing import Any

from .common import (
    UninstallError,
    all_inventory_resources,
    ensure_cluster_access,
    is_protected_resource,
    oc_run,
    query_named_configmaps,
    query_tracked_refs,
    read_plan,
    run,
    set_expected_cluster_context,
)


def dedicated_argocd_namespace_status(plan: dict[str, Any]) -> dict[str, Any]:
    instances = plan.get("argocdInstances", [])
    if len(instances) != 1 or instances[0].get("namespace") != instances[0].get("name"):
        return {
            "checked": False,
            "exists": None,
            "unresolved": False,
            "reason": "not a dedicated same-name namespace",
        }
    name = instances[0]["namespace"]
    result = oc_run(
        ["oc", "get", "namespace", name, "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        message = (result.stderr or result.stdout).lower()
        if "not found" in message:
            return {"checked": True, "name": name, "exists": False, "unresolved": False}
        raise UninstallError(f"Could not verify dedicated ArgoCD namespace {name}")
    namespace = json.loads(result.stdout)
    uid = namespace.get("metadata", {}).get("uid", "")
    recorded = plan.get("execution", {}).get("dedicatedArgocdNamespace", {})
    known_retained = bool(recorded.get("retainedReason") and recorded.get("uid") == uid)
    return {
        "checked": True,
        "name": name,
        "exists": True,
        "uid": uid,
        "unresolved": not known_retained,
        "reason": recorded.get(
            "retainedReason", "namespace remains without a verified retention reason"
        ),
    }


def verify(plan_path: pathlib.Path) -> dict[str, Any]:
    plan = read_plan(plan_path)
    set_expected_cluster_context(plan.get("cluster", {}))
    ensure_cluster_access()
    pattern = plan["pattern"]
    p = oc_run(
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
    )
    pattern_present = p.returncode == 0
    app_residue = []
    for app in plan["applications"]:
        result = oc_run(
            [
                "oc",
                "get",
                "application.argoproj.io",
                app["name"],
                "-n",
                app["namespace"],
                "-o",
                "name",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            app_residue.append(f"{app['namespace']}/{app['name']}")
    resource_residue = []
    retained_shared = []
    identity_changed = []
    missing_protected = []
    inventory = all_inventory_resources(plan)
    live = query_tracked_refs(inventory, allow_missing=True)
    for item in inventory:
        key = (item["group"], item["kind"], item["namespace"], item["name"])
        observed_uid = live.get(key, {}).get("uid", "")
        if observed_uid:
            entry = {
                "kind": item["kind"],
                "namespace": item["namespace"],
                "name": item["name"],
                "uid": observed_uid,
            }
            if is_protected_resource(item) and observed_uid == item.get("uid"):
                retained_shared.append(entry)
            elif observed_uid != item.get("uid"):
                observed_tracking = live.get(key, {}).get("trackingId", "")
                identity_changed.append(
                    entry
                    | {
                        "savedUID": item.get("uid", ""),
                        "trackingId": observed_tracking,
                        "classification": (
                            "recreated-under-pattern-tracking"
                            if observed_tracking
                            and observed_tracking == item.get("trackingId", "")
                            else "new-or-unowned-replacement"
                        ),
                    }
                )
            else:
                resource_residue.append(entry)
        elif is_protected_resource(item) and item.get("present") and item.get("uid"):
            missing_protected.append(
                {
                    "kind": item["kind"],
                    "namespace": item.get("namespace", ""),
                    "name": item["name"],
                    "savedUID": item["uid"],
                }
            )
    trust_now = {
        "proxy": run(
            [
                "oc",
                "get",
                "proxy.config.openshift.io",
                "cluster",
                "-o",
                "jsonpath={.spec.trustedCA.name}",
            ],
            check=False,
        ).strip(),
        "image": run(
            [
                "oc",
                "get",
                "image.config.openshift.io",
                "cluster",
                "-o",
                "jsonpath={.spec.additionalTrustedCA.name}",
            ],
            check=False,
        ).strip(),
    }
    remaining_cms = []
    names = [
        plan["source"]["trustNames"].get(k) for k in ("trustedBundle", "proxy", "image")
    ]
    current_cms = query_named_configmaps(names)
    old_cm_uids = {
        (x["namespace"], x["name"]): x["uid"]
        for x in plan["trust"].get("configMaps", [])
    }
    for cm in current_cms:
        if old_cm_uids.get((cm["namespace"], cm["name"])) == cm["uid"]:
            remaining_cms.append(
                {
                    k: cm[k]
                    for k in (
                        "namespace",
                        "name",
                        "uid",
                        "managedBy",
                        "certificateBundle",
                    )
                }
            )
    olm_left = []
    csv_left = []
    replacement_csv_left = []
    for sub in plan.get("olmSubscriptions", []):
        result = oc_run(
            [
                "oc",
                "get",
                "subscription.operators.coreos.com",
                sub["name"],
                "-n",
                sub["namespace"],
                "-o",
                "jsonpath={.metadata.uid}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip() == sub["uid"]:
            olm_left.append(
                {
                    "namespace": sub["namespace"],
                    "name": sub["name"],
                    "package": sub["package"],
                    "installedCSV": sub["installedCSV"],
                }
            )
        csv_name = sub.get("installedCSV")
        if csv_name:
            csv_result = oc_run(
                [
                    "oc",
                    "get",
                    "clusterserviceversion.operators.coreos.com",
                    csv_name,
                    "-n",
                    sub["namespace"],
                    "-o",
                    'jsonpath={.metadata.uid}{"|"}{.status.phase}',
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if csv_result.returncode == 0 and "|" in csv_result.stdout:
                uid, phase = csv_result.stdout.strip().split("|", 1)
                if uid == sub.get("csvUID"):
                    csv_left.append(
                        {
                            "namespace": sub["namespace"],
                            "name": csv_name,
                            "phase": phase,
                            "uid": uid,
                        }
                    )
        package = sub.get("package", "")
        if package:
            package_csvs = oc_run(
                [
                    "oc",
                    "get",
                    "clusterserviceversions.operators.coreos.com",
                    "-n",
                    sub["namespace"],
                    "-o",
                    "json",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if package_csvs.returncode != 0:
                raise UninstallError(
                    f"Could not verify remaining CSVs for package {package} in {sub['namespace']}"
                )
            for csv in json.loads(package_csvs.stdout).get("items", []):
                metadata = csv.get("metadata", {})
                name, uid = metadata.get("name", ""), metadata.get("uid", "")
                if name.startswith(package + ".") and not (
                    name == csv_name and uid == sub.get("csvUID")
                ):
                    replacement_csv_left.append(
                        {
                            "namespace": sub["namespace"],
                            "name": name,
                            "uid": uid,
                            "phase": csv.get("status", {}).get("phase", "unknown"),
                            "deleting": bool(metadata.get("deletionTimestamp")),
                        }
                    )
    report = {
        "patternPresent": pattern_present,
        "applicationsRemaining": app_residue,
        "trackedResourcesRemaining": resource_residue,
        "retainedPreexistingOrShared": retained_shared,
        "identityChangedResources": identity_changed,
        "missingProtectedResources": missing_protected,
        "ztvpTrustFields": trust_now,
        "sourceNamedConfigMapsRemaining": remaining_cms,
        "patternConfiguredSubscriptionsRemaining": olm_left,
        "patternInstalledCSVsRemaining": csv_left,
        "replacementSourceCSVsRemaining": replacement_csv_left,
        "dedicatedArgoCDRemoved": not any(
            oc_run(
                [
                    "oc",
                    "get",
                    "argocd.argoproj.io",
                    a["name"],
                    "-n",
                    a["namespace"],
                    "-o",
                    "name",
                ],
                check=False,
                capture_output=True,
                text=True,
            ).returncode
            == 0
            for a in plan.get("argocdInstances", [])
        ),
        "dedicatedArgoCDNamespace": dedicated_argocd_namespace_status(plan),
        "planDigest": plan["digest"],
    }
    return report


def print_verify_report(report: dict[str, Any]) -> None:
    def show_list(label: str, items: list[Any], render, limit: int = 8) -> None:
        print(f"{label}: {len(items)}")
        for item in items[:limit]:
            print(f"  {render(item)}")
        if len(items) > limit:
            print(
                f"  … and {len(items) - limit} more; use the saved plan for the full inventory"
            )

    print(f"Pattern CR: {'present' if report['patternPresent'] else 'removed'}")
    show_list("Applications remaining", report["applicationsRemaining"], str)
    show_list(
        "Tracked resources remaining",
        report["trackedResourcesRemaining"],
        lambda x: f"{x['kind']} {x['namespace'] + '/' if x['namespace'] else ''}{x['name']} (UID {x['uid']})",
    )
    show_list(
        "Retained protected/shared resources",
        report["retainedPreexistingOrShared"],
        lambda x: f"{x['kind']} {x['namespace'] + '/' if x['namespace'] else ''}{x['name']} (UID {x['uid']})",
    )
    show_list(
        "Resources with changed identity (review/force ownership check)",
        report["identityChangedResources"],
        lambda x: f"{x['kind']} {x['namespace'] + '/' if x['namespace'] else ''}{x['name']} "
        f"saved UID {x['savedUID']} → live UID {x['uid']} ({x['classification']})",
    )
    show_list(
        "Protected resources unexpectedly missing",
        report["missingProtectedResources"],
        lambda x: f"{x['kind']} {x['namespace'] + '/' if x['namespace'] else ''}{x['name']} "
        f"(saved UID {x['savedUID']})",
    )
    print(
        f"ZTVP trust refs: Proxy={report['ztvpTrustFields']['proxy'] or '<unset>'}; "
        f"Image={report['ztvpTrustFields']['image'] or '<unset>'}"
    )
    show_list(
        "Source-named ZTVP ConfigMaps remaining",
        report["sourceNamedConfigMapsRemaining"],
        lambda x: f"{x['namespace']}/{x['name']} (UID {x['uid']})",
    )
    print(
        "Pattern-configured OLM residue: "
        f"{len(report['patternConfiguredSubscriptionsRemaining'])} Subscriptions, "
        f"{len(report['patternInstalledCSVsRemaining'])} CSVs"
    )
    show_list(
        "Replacement source CSVs remaining",
        report["replacementSourceCSVsRemaining"],
        lambda x: f"{x['namespace']}/{x['name']} (phase {x['phase']}, deleting={x['deleting']}, UID {x['uid']})",
    )
    namespace = report["dedicatedArgoCDNamespace"]
    if namespace.get("checked"):
        if not namespace["exists"]:
            print(f"Dedicated ArgoCD namespace {namespace['name']}: removed")
        elif namespace.get("unresolved"):
            print(
                f"Dedicated ArgoCD namespace {namespace['name']}: remains; {namespace['reason']}"
            )
        else:
            print(
                f"Dedicated ArgoCD namespace {namespace['name']}: retained; {namespace['reason']}"
            )
