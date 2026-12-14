"""Live inventory and reverse-wave uninstall plan generation."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Any

from .common import (
    PROTECTED_NAMESPACES,
    PROTECTED_RESOURCES,
    PROTECTED_SINGLETONS,
    SCHEMA,
    TRACKING_ANNOTATION,
    UninstallError,
    app_revision,
    get_app_sources,
    get_cluster_context,
    is_protected_resource,
    iso_time,
    oc_json,
    oc_run,
    parse_source_configuration,
    plan_digest,
    query_named_configmaps,
    query_tracked_refs,
    resource_ref,
    run,
    set_expected_cluster_context,
)


def get_resource_sets(
    apps: list[dict[str, Any]], pattern_created: str
) -> list[dict[str, Any]]:
    refs: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for app in apps:
        meta = app.get("metadata", {})
        app_id = f"{meta.get('namespace')}/{meta.get('name')}"
        for item in app.get("status", {}).get("resources", []):
            key = resource_ref(item)
            if not all((key[1], key[3])):
                continue
            entry = refs.setdefault(
                key,
                {
                    "group": key[0],
                    "kind": key[1],
                    "namespace": key[2],
                    "name": key[3],
                    "owners": [],
                    "argoStatus": item.get("status", ""),
                    "syncWave": item.get("syncWave"),
                },
            )
            if app_id not in entry["owners"]:
                entry["owners"].append(app_id)

    # Metadata-only reads avoid Secret data, custom resource specs, and annotations with last-applied content.
    live = query_tracked_refs(list(refs.values()))

    ptime = iso_time(pattern_created)
    result = []
    for key, item in sorted(refs.items()):
        row = live.get(key)
        if row:
            item.update(
                {
                    "uid": row["uid"],
                    "created": row["created"],
                    "trackingId": row["trackingId"],
                    "syncOptions": row["syncOptions"],
                    "finalizers": [x for x in row["finalizers"].split(",") if x],
                    "managedBy": row["managedBy"],
                    "certificateBundle": row["certificateBundle"],
                    "sourceAnnotation": row["sourceAnnotation"],
                    "instanceLabel": row["instance"],
                    "present": True,
                }
            )
            created = iso_time(row["created"])
            owner = row["trackingId"].split(":", 1)[0] if row["trackingId"] else ""
            item["preexistingCandidate"] = bool(ptime and created and created <= ptime)
            item["foreignTrackingOwner"] = (
                owner
                if owner and owner not in {x.rsplit("/", 1)[-1] for x in item["owners"]}
                else ""
            )
            item["protect"] = (
                (item["kind"], item["name"]) in PROTECTED_SINGLETONS
                or (
                    item["kind"] == "Namespace" and item["name"] in PROTECTED_NAMESPACES
                )
                or (item["kind"], item["namespace"], item["name"])
                in PROTECTED_RESOURCES
                or bool(item["foreignTrackingOwner"])
            )
        else:
            item.update(
                {"uid": "", "present": False, "protect": False, "finalizers": []}
            )
        result.append(item)
    return result


def discover_operator_resources(
    olm: list[dict[str, Any]], resources: list[dict[str, Any]], pattern_created: str
) -> list[dict[str, Any]]:
    """Find operator-created CRs with exact OLM and Argo-parent evidence.

    Argo status does not list every CR that an operator creates from its own
    defaults. OLM labels each owned CRD with the owning package and
    Subscription namespace. Namespaced CRs must be in that namespace or have
    an explicit source-component mapping. Cluster-scoped CRs must be created
    after the Pattern and refer to a saved Argo resource by owner UID. Shared
    ODF resources and CRs already in the Argo inventory are excluded.
    """
    tracked_keys = {resource_ref(x) for x in resources}
    owners_by_namespace: dict[str, set[str]] = {}
    owners_by_app: dict[str, set[str]] = {}
    for resource in resources:
        for owner in resource.get("owners", []):
            owners_by_app.setdefault(owner.rsplit("/", 1)[-1], set()).add(owner)
        if resource.get("namespace"):
            owners_by_namespace.setdefault(resource["namespace"], set()).update(
                resource.get("owners", [])
            )
    parent_owners = {
        x.get("uid", ""): set(x.get("owners", [])) for x in resources if x.get("uid")
    }
    try:
        crds = oc_json("get", "customresourcedefinitions.apiextensions.k8s.io").get(
            "items", []
        )
    except UninstallError:
        return []

    results = []
    for subscription in olm:
        package = subscription.get("package", "")
        namespace = subscription.get("namespace", "")
        if not package or not namespace or package == "odf-operator":
            continue
        owner_label = f"operators.coreos.com/{package}.{namespace}"
        for crd in crds:
            crd_meta = crd.get("metadata", {})
            crd_spec = crd.get("spec", {})
            if owner_label not in crd_meta.get("labels", {}):
                continue
            scope = crd_spec.get("scope")
            if scope not in {"Namespaced", "Cluster"}:
                continue
            names = crd_spec.get("names", {})
            plural, group, kind = (
                names.get("plural"),
                crd_spec.get("group"),
                names.get("kind"),
            )
            if not plural or not group or not kind:
                continue
            query_args = ["oc", "get", f"{plural}.{group}"]
            if scope == "Namespaced":
                query_args += ["-n", namespace]
            query = oc_run(
                query_args + ["-o", "json"],
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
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
                    continue
                raise UninstallError(f"Could not inventory OLM-owned {kind} resources")
            instances = json.loads(query.stdout).get("items", [])
            subscription_time = iso_time(subscription.get("created"))
            pattern_time = iso_time(pattern_created)
            for obj in instances:
                meta = obj.get("metadata", {})
                obj_namespace = meta.get("namespace", "")
                created = iso_time(meta.get("creationTimestamp"))
                key = (group, kind, obj_namespace, meta.get("name", ""))
                if (
                    key in tracked_keys
                    or not created
                    or not subscription_time
                    or created < subscription_time
                    or (scope == "Namespaced" and obj_namespace != namespace)
                    or (
                        scope == "Cluster"
                        and (not pattern_time or created <= pattern_time)
                    )
                ):
                    continue
                tracking_id = meta.get("annotations", {}).get(TRACKING_ANNOTATION, "")
                tracked_app = tracking_id.split(":", 1)[0] if tracking_id else ""
                owners = (
                    owners_by_app.get(tracked_app, set()).copy()
                    if tracked_app
                    else set()
                )
                if not owners and scope == "Namespaced":
                    # Compliance creates ProfileBundles from the Pattern's
                    # Compliance component. The namespace also has root-owned
                    # OLM resources, so namespace-wide owner counting alone is
                    # ambiguous; use this exact package/kind mapping and the
                    # saved component owner present in the Argo inventory.
                    implicit_app = (
                        "compliance-scanning"
                        if package == "compliance-operator" and kind == "ProfileBundle"
                        else ""
                    )
                    inferred = {
                        x
                        for x in owners_by_namespace.get(obj_namespace, set())
                        if implicit_app and x.rsplit("/", 1)[-1] == implicit_app
                    }
                    owners = (
                        inferred or owners_by_namespace.get(obj_namespace, set()).copy()
                    )
                for owner_ref in meta.get("ownerReferences", []):
                    owners.update(parent_owners.get(owner_ref.get("uid", ""), set()))
                if (
                    not owners
                    and scope == "Cluster"
                    and package == "openshift-pipelines-operator-rh"
                    and group == "operator.tekton.dev"
                    and kind == "TektonInstallerSet"
                    and meta.get("labels", {}).get("operator.tekton.dev/created-by")
                    == "operator-webhook-init"
                ):
                    # Tekton's operator webhook creates this cluster-scoped
                    # bootstrap object without an ownerReference. Tie it to
                    # the saved tekton-chains component and exact OLM-owned
                    # CRD/package label.
                    owners = owners_by_app.get("tekton-chains", set()).copy()
                if len(owners) != 1:
                    continue
                results.append(
                    {
                        "group": group,
                        "kind": kind,
                        "namespace": obj_namespace,
                        "name": meta.get("name", ""),
                        "uid": meta.get("uid", ""),
                        "created": meta.get("creationTimestamp", ""),
                        "finalizers": meta.get("finalizers", []),
                        "trackingId": tracking_id,
                        "owners": sorted(owners),
                        "present": True,
                        "protect": False,
                        "preexistingCandidate": bool(
                            pattern_time and created <= pattern_time
                        ),
                        "operatorPackage": package,
                        "subscriptionNamespace": namespace,
                        "subscriptionName": subscription.get("name", ""),
                        "subscriptionUID": subscription.get("uid", ""),
                        "csvName": subscription.get("installedCSV", ""),
                        "csvUID": subscription.get("csvUID", ""),
                        "crd": crd_meta.get("name", ""),
                        "ownershipEvidence": (
                            "OLM-owned CRD label, post-Pattern creation time, and "
                            "exact saved Argo parent or component mapping"
                            if scope == "Cluster"
                            else "OLM-owned CRD label, post-Subscription creation time, and "
                            "unique Pattern app namespace"
                        ),
                    }
                )
    return results


def pattern_root(
    pattern: dict[str, Any], all_apps: list[dict[str, Any]], namespace: str, name: str
):
    pattern_apps = [
        a
        for a in all_apps
        if a.get("metadata", {}).get("labels", {}).get("validatedpatterns.io/pattern")
        == name
    ]
    status_apps = pattern.get("status", {}).get("applications", [])
    status_refs = {f"{x.get('namespace')}/{x.get('name')}" for x in status_apps}
    live_refs = {
        f"{a['metadata'].get('namespace')}/{a['metadata'].get('name')}"
        for a in pattern_apps
    }
    root_candidates = []
    for app in pattern_apps:
        sources = get_app_sources(app)
        if (
            any(s.get("chart") == "clustergroup" for s in sources)
            or app.get("spec", {}).get("destination", {}).get("namespace") == namespace
        ):
            root_candidates.append(app)
    if len(root_candidates) != 1:
        raise UninstallError(
            f"Expected one root Argo Application; found {len(root_candidates)}"
        )
    root = root_candidates[0]
    if status_refs != live_refs:
        raise UninstallError(
            "Pattern status and live Argo Application labels do not identify the same application set"
        )
    return pattern_apps, root


def app_summary(
    app: dict[str, Any], repo: str, revision: str, is_root: bool = False
) -> dict[str, Any]:
    meta, spec, status = (
        app.get("metadata", {}),
        app.get("spec", {}),
        app.get("status", {}),
    )
    sync = status.get("sync", {})
    return {
        "namespace": meta.get("namespace", ""),
        "name": meta.get("name", ""),
        "uid": meta.get("uid", ""),
        "created": meta.get("creationTimestamp", ""),
        "root": is_root,
        "wave": meta.get("annotations", {}).get("argocd.argoproj.io/sync-wave", "0"),
        "health": status.get("health", {}).get("status", "Unknown"),
        "syncStatus": sync.get("status", "Unknown"),
        "revision": app_revision(app, repo, is_root),
        "sourceRevision": [
            s.get("targetRevision", "")
            for s in get_app_sources(app)
            if s.get("repoURL") == repo
        ],
        "autoSync": bool(spec.get("syncPolicy", {}).get("automated")),
        "resourceCount": len(status.get("resources", [])),
    }


def discover(pattern_name: str, pattern_namespace: str) -> dict[str, Any]:
    context = get_cluster_context()
    set_expected_cluster_context(context)
    pattern = oc_json(
        "get",
        "pattern.gitops.hybrid-cloud-patterns.io",
        pattern_name,
        "-n",
        pattern_namespace,
    )
    pmeta = pattern.get("metadata", {})
    apps_doc = oc_json("get", "applications.argoproj.io", "-A")
    all_apps = apps_doc.get("items", [])
    apps, root = pattern_root(pattern, all_apps, pattern_namespace, pattern_name)
    repo = pattern.get("spec", {}).get("gitSpec", {}).get("targetRepo", "")
    branch = pattern.get("spec", {}).get("gitSpec", {}).get("targetRevision", "")
    revision = app_revision(root, repo, is_root=True)
    if not repo or not branch or not revision or len(revision) != 40:
        raise UninstallError(
            "Could not identify the Pattern Git repository, branch, and deployed 40-character commit"
        )

    source = parse_source_configuration(root, repo, revision)
    summaries = [
        app_summary(a, repo, revision, a["metadata"]["uid"] == root["metadata"]["uid"])
        for a in apps
    ]
    child_names = {x["name"] for x in summaries if not x["root"]}
    expected_names = {x["name"] for x in source["expectedApps"]}
    blockers: list[dict[str, Any]] = []
    if "foregroundDeletePattern" not in pmeta.get("finalizers", []):
        blockers.append(
            {
                "code": "pattern_finalizer_missing",
                "message": "Pattern lacks the phased-deletion finalizer",
            }
        )
    operator_csvs = run(
        [
            "oc",
            "get",
            "clusterserviceversion.operators.coreos.com",
            "-n",
            pattern_namespace,
            "-o",
            "custom-columns=NAME:.metadata.name,PHASE:.status.phase,VERSION:.spec.version",
            "--no-headers",
        ],
        check=False,
    )
    operator = next(
        (
            line.split()
            for line in operator_csvs.splitlines()
            if line.split() and line.split()[0].startswith("patterns-operator.")
        ),
        [],
    )
    operator_version = operator[2] if len(operator) > 2 else ""
    operator_phase = operator[1] if len(operator) > 1 else ""
    version_parts = []
    for part in operator_version.split(".")[:3]:
        try:
            version_parts.append(int(part))
        except ValueError:
            version_parts = []
            break
    if (
        operator_phase != "Succeeded"
        or len(version_parts) != 3
        or tuple(version_parts) < (0, 0, 84)
    ):
        blockers.append(
            {
                "code": "patterns_operator_version",
                "message": "Patterns Operator must be Succeeded at version 0.0.84 or newer",
            }
        )
    if child_names != expected_names:
        blockers.append(
            {
                "code": "git_application_mismatch",
                "message": "Live child Application names do not match enabled Git configuration",
                "liveOnly": sorted(child_names - expected_names),
                "sourceOnly": sorted(expected_names - child_names),
            }
        )
    bad_revisions = [
        x["name"] for x in summaries if x["revision"] and x["revision"] != revision
    ]
    if bad_revisions:
        blockers.append(
            {
                "code": "revision_mismatch",
                "message": "An Application is not at the root Pattern's deployed Git commit",
                "apps": sorted(bad_revisions),
            }
        )

    resources = get_resource_sets(apps, pmeta.get("creationTimestamp", ""))
    missing = [
        f"{x['kind']} {x['namespace']}/{x['name']}"
        for x in resources
        if not x.get("present")
    ]
    if missing:
        blockers.append(
            {
                "code": "missing_tracked_resource",
                "message": "Argo lists resources that the API server does not return",
                "resources": missing[:30],
            }
        )

    # Verify active certificate names against the deployed app's effective parameters.
    cert_app = next(
        (a for a in apps if a["metadata"]["name"] == "ztvp-certificates"), None
    )
    if cert_app:
        component_source = cert_app.get("spec", {}).get("source", {})
        values = source.get("trustNames", {})
        for parameter in component_source.get("helm", {}).get("parameters", []):
            if parameter.get("name") == "proxyCA.configMapName":
                values["proxy"] = parameter.get("value", values.get("proxy"))
            if parameter.get("name") == "imagePullTrust.configMapName":
                values["image"] = parameter.get("value", values.get("image"))
            if parameter.get("name") == "configMapName":
                values["trustedBundle"] = parameter.get(
                    "value", values.get("trustedBundle")
                )
        source["trustNames"] = values
    else:
        source["trustNames"] = {"trustedBundle": "", "proxy": "", "image": ""}

    trust: dict[str, Any] = {
        "proxy": {
            "uid": run(
                [
                    "oc",
                    "get",
                    "proxy.config.openshift.io",
                    "cluster",
                    "-o",
                    "jsonpath={.metadata.uid}",
                ]
            ).strip(),
            "currentName": run(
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
        },
        "image": {
            "uid": run(
                [
                    "oc",
                    "get",
                    "image.config.openshift.io",
                    "cluster",
                    "-o",
                    "jsonpath={.metadata.uid}",
                ]
            ).strip(),
            "currentName": run(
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
        },
    }
    names = [source["trustNames"].get(k) for k in ("trustedBundle", "proxy", "image")]
    trust["configMaps"] = query_named_configmaps(names)

    # Find PVC blockers only in namespaces holding Pattern-tracked PVCs. The
    # query emits pod metadata and claim names, never pod specs/env values.
    pvc_refs = [
        r
        for r in resources
        if r["kind"] == "PersistentVolumeClaim"
        and r.get("present")
        and r.get("namespace")
    ]
    pvc_pods = []
    pod_template = (
        '{{range .items}}{{.metadata.name}}{{"\\t"}}{{.metadata.uid}}{{"\\t"}}{{.status.phase}}'
        '{{"\\t"}}{{.metadata.deletionTimestamp}}{{"\\t"}}'
        "{{range .spec.volumes}}{{if .persistentVolumeClaim}}{{.persistentVolumeClaim.claimName}},{{end}}{{end}}"
        '{{"\\t"}}{{range .metadata.ownerReferences}}{{.kind}}/{{.name}},{{end}}{{"\\n"}}{{end}}'
    )
    for ns in sorted({r["namespace"] for r in pvc_refs}):
        proc = oc_run(
            ["oc", "get", "pods", "-n", ns, "-o", "go-template=" + pod_template],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode:
            continue
        for line in proc.stdout.splitlines():
            f = line.split("\t")
            if len(f) < 5:
                continue
            claims = [x for x in f[4].split(",") if x]
            matched = [
                r["name"]
                for r in pvc_refs
                if r["namespace"] == ns and r["name"] in claims
            ]
            if matched:
                pvc_pods.append(
                    {
                        "namespace": ns,
                        "pod": f[0],
                        "uid": f[1],
                        "phase": f[2],
                        "deleting": f[3],
                        "claims": matched,
                        "owners": f[5] if len(f) > 5 else "",
                    }
                )
    completed_tekton_pods = [
        p
        for p in pvc_pods
        if any(
            owner.startswith(("TaskRun/", "PipelineRun/"))
            for owner in p["owners"].split(",")
        )
        and p["phase"] in ("Succeeded", "Failed")
    ]
    if completed_tekton_pods:
        blockers.append(
            {
                "code": "completed_tekton_pod_pvc_blocker",
                "message": (
                    "Completed Tekton pods still reference tracked PVCs; review and remove "
                    "only these exact pods"
                ),
                "pods": completed_tekton_pods,
            }
        )

    # PipelineRun state is collected as metadata only; no task parameters or
    # Secret references are serialized in the plan.
    run_template = (
        '{{range .items}}{{.metadata.namespace}}{{"\\t"}}{{.metadata.name}}'
        '{{"\\t"}}{{.metadata.uid}}{{"\\t"}}{{.status.completionTime}}{{"\\t"}}'
        '{{range .status.conditions}}{{.type}}={{.status}}/{{.reason}};{{end}}{{"\\n"}}{{end}}'
    )
    pipeline_runs = []
    run_query = oc_run(
        [
            "oc",
            "get",
            "pipelineruns.tekton.dev",
            "-A",
            "-o",
            "go-template=" + run_template,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if run_query.returncode == 0:
        for line in run_query.stdout.splitlines():
            f = line.split("\t")
            if len(f) != 5:
                continue
            conditions = f[4]
            finished = bool(f[3]) or any(
                x in conditions
                for x in (
                    "Succeeded=True/",
                    "Succeeded=False/Failed",
                    "Succeeded=False/Cancelled",
                )
            )
            entry = {
                "namespace": f[0],
                "name": f[1],
                "uid": f[2],
                "completionTime": f[3],
                "conditions": conditions,
                "active": not finished,
            }
            pipeline_runs.append(entry)
    active_runs = [x for x in pipeline_runs if x["active"]]
    if active_runs:
        blockers.append(
            {
                "code": "active_pipeline_run",
                "message": "Wait for active PipelineRuns before deleting their workspaces",
                "runs": active_runs,
            }
        )

    # A target NooBaa may require its explicit cleanup opt-in. Only the exact
    # object recorded by noobaa-mcg is listed here; no CR is patched in plan.
    noobaa = [
        r
        for r in resources
        if r["kind"] == "NooBaa" and r["name"] == "noobaa" and r.get("present")
    ]
    noobaa_summary = []
    for r in noobaa:
        cleanup = run(
            [
                "oc",
                "get",
                "NooBaa.noobaa.io",
                r["name"],
                "-n",
                r["namespace"],
                "-o",
                "jsonpath={.spec.cleanupPolicy.allowNoobaaDeletion}",
            ],
            check=False,
        ).strip()
        noobaa_summary.append(
            {
                "namespace": r["namespace"],
                "name": r["name"],
                "uid": r["uid"],
                "allowNoobaaDeletion": cleanup or "false",
            }
        )

    # OLM records are only for subscriptions declared by the exact Git values.
    subs_doc = oc_json("get", "subscriptions.operators.coreos.com", "-A")
    wanted = {(s["namespace"], s["name"]) for s in source["subscriptions"]}
    olm = []
    for sub in subs_doc.get("items", []):
        m, spec, status = (
            sub.get("metadata", {}),
            sub.get("spec", {}),
            sub.get("status", {}),
        )
        if (m.get("namespace"), spec.get("name")) in wanted:
            csv_name = status.get("installedCSV", "")
            csv_uid = csv_phase = ""
            if csv_name:
                csv_result = run(
                    [
                        "oc",
                        "get",
                        "clusterserviceversion.operators.coreos.com",
                        csv_name,
                        "-n",
                        m.get("namespace", ""),
                        "-o",
                        'jsonpath={.metadata.uid}{"|"}{.status.phase}',
                    ],
                    check=False,
                ).strip()
                if "|" in csv_result:
                    csv_uid, csv_phase = csv_result.split("|", 1)
            olm.append(
                {
                    "namespace": m.get("namespace"),
                    "name": m.get("name"),
                    "uid": m.get("uid"),
                    "created": m.get("creationTimestamp"),
                    "package": spec.get("name"),
                    "installedCSV": csv_name,
                    "csvUID": csv_uid,
                    "csvPhase": csv_phase,
                }
            )

    operator_resources = discover_operator_resources(
        olm, resources, pmeta.get("creationTimestamp", "")
    )

    pattern_all = oc_json("get", "patterns.gitops.hybrid-cloud-patterns.io", "-A").get(
        "items", []
    )
    other_apps = [
        f"{a['metadata'].get('namespace')}/{a['metadata'].get('name')}"
        for a in all_apps
        if a not in apps
    ]
    argocd_items = oc_json("get", "argocd.argoproj.io", "-A").get("items", [])
    argocd = [
        {
            "namespace": a["metadata"].get("namespace"),
            "name": a["metadata"].get("name"),
            "uid": a["metadata"].get("uid"),
            "created": a["metadata"].get("creationTimestamp"),
        }
        for a in argocd_items
    ]

    plan: dict[str, Any] = {
        "schemaVersion": SCHEMA,
        "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "cluster": context
        | {
            "clusterID": pattern.get("status", {}).get("clusterID", ""),
            "clusterName": pattern.get("status", {}).get("clusterName", ""),
        },
        "pattern": {
            "namespace": pattern_namespace,
            "name": pattern_name,
            "uid": pmeta.get("uid", ""),
            "created": pmeta.get("creationTimestamp", ""),
            "repo": repo,
            "branch": branch,
            "clusterGroup": pattern.get("spec", {}).get("clusterGroupName", ""),
            "deletionPhase": pattern.get("status", {}).get("deletionPhase", ""),
        },
        "patternsOperator": {"version": operator_version, "phase": operator_phase},
        "rootApplication": next(x for x in summaries if x["root"]),
        "applications": sorted(
            summaries,
            key=lambda x: (
                int(x["wave"]) if str(x["wave"]).lstrip("-").isdigit() else 0,
                x["name"],
            ),
        ),
        "source": source,
        "resources": resources,
        "operatorResources": operator_resources,
        "noobaa": noobaa_summary,
        "pvcPods": pvc_pods,
        "pipelineRuns": pipeline_runs,
        "olmSubscriptions": sorted(olm, key=lambda x: (x["namespace"], x["name"])),
        "argocdInstances": argocd,
        "otherApplications": sorted(other_apps),
        "otherPatterns": [
            f"{p['metadata'].get('namespace')}/{p['metadata'].get('name')}"
            for p in pattern_all
            if p["metadata"].get("uid") != pmeta.get("uid")
        ],
        "blockers": blockers,
        "warnings": [],
        "execution": {},
    }
    if trust["proxy"]["currentName"] and trust["proxy"]["currentName"] != source[
        "trustNames"
    ].get("proxy"):
        plan["warnings"].append(
            "Proxy/cluster trustedCA differs from the deployed ZTVP certificate configuration"
        )
    if trust["image"]["currentName"] and trust["image"]["currentName"] != source[
        "trustNames"
    ].get("image"):
        plan["warnings"].append(
            "Image/cluster additionalTrustedCA differs from the deployed ZTVP certificate configuration"
        )
    plan["trust"] = trust
    if noobaa_summary and any(
        x["allowNoobaaDeletion"] != "true" for x in noobaa_summary
    ):
        plan["warnings"].append(
            "The tracked NooBaa requires cleanupPolicy.allowNoobaaDeletion=true before Argo prunes it"
        )
    older = [
        r
        for r in resources
        if r.get("preexistingCandidate") and not is_protected_resource(r)
    ]
    if older:
        plan["warnings"].append(
            f"{len(older)} source-tracked resources predate the Pattern CR; review and "
            "explicitly acknowledge them before execution"
        )
    if any(x["health"] != "Healthy" or x["syncStatus"] != "Synced" for x in summaries):
        plan["warnings"].append(
            "One or more Pattern Applications are currently degraded or out of sync"
        )
    plan["digest"] = plan_digest(plan)
    return plan


def print_plan(plan: dict[str, Any], path: pathlib.Path) -> None:
    print(
        f"Pattern: {plan['pattern']['namespace']}/{plan['pattern']['name']} (UID {plan['pattern']['uid']})"
    )
    print(
        f"Cluster: {plan['cluster']['server']} | Pattern revision: {plan['rootApplication']['revision']}"
    )
    print(
        f"Root Application: {plan['rootApplication']['namespace']}/{plan['rootApplication']['name']}"
    )
    print(
        f"Applications: {len(plan['applications']) - 1} children + root; tracked resources: {len(plan['resources'])}"
    )
    for app in sorted(
        (a for a in plan["applications"] if not a["root"]),
        key=lambda x: (
            int(x["wave"]) if str(x["wave"]).lstrip("-").isdigit() else 0,
            x["name"],
        ),
        reverse=True,
    ):
        print(
            f"  wave {app['wave']:>3}: {app['name']} ({app['health']}, {app['syncStatus']})"
        )
    protected = [r for r in plan["resources"] if is_protected_resource(r)]
    print(f"Protected pre-existing/shared resources: {len(protected)}")
    for r in protected:
        print(f"  {r['kind']} {r['namespace']}/{r['name']} UID={r.get('uid', '?')}")
    older = [
        r
        for r in plan["resources"]
        if r.get("preexistingCandidate") and not is_protected_resource(r)
    ]
    print(
        f"Git-tracked resources older than Pattern CR: {len(older)} "
        "(review before using --allow-older-tracked-resources)"
    )
    for r in older:
        print(
            f"  {r['kind']} {r['namespace']}/{r['name']} owner={','.join(r['owners'])}"
        )
    retained = [
        r
        for r in plan["resources"]
        if "Delete=false" in {x.strip() for x in r.get("syncOptions", "").split(",")}
        and not is_protected_resource(r)
    ]
    print(
        f"Argo Delete=false resources scheduled for guarded post-Application cleanup: {len(retained)}"
    )
    for r in retained:
        print(
            f"  {r['kind']} {r['namespace']}/{r['name']} owner={','.join(r['owners'])}"
        )
    print(
        f"Trust fields: Proxy={plan['trust']['proxy']['currentName'] or '<unset>'}, "
        f"Image={plan['trust']['image']['currentName'] or '<unset>'}"
    )
    print(
        f"Tracked NooBaa CRs: {len(plan['noobaa'])}; "
        f"source-configured OLM subscriptions: {len(plan['olmSubscriptions'])}"
    )
    print(
        f"Operator-created CRs in source Subscription namespaces: {len(plan.get('operatorResources', []))}"
    )
    for item in plan.get("operatorResources", []):
        print(
            f"  {item['kind']} {item['namespace']}/{item['name']} package={item['operatorPackage']} "
            f"owner={','.join(item['owners'])} finalizers={','.join(item.get('finalizers', [])) or '<none>'}"
        )
    for item in plan["blockers"]:
        print(f"BLOCKER [{item['code']}]: {item['message']}")
    for warning in plan["warnings"]:
        print(f"WARNING: {warning}")
    print(f"Plan file: {path} (mode 0600)")
    print(f"Plan digest: {plan['digest']}")
