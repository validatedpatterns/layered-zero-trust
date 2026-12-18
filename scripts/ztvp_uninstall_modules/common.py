"""Shared inventory, API, and saved-plan helpers."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

SCHEMA = 1
ACS_POLICY_STUCK_SECONDS = 180
FORCE_MIN_DELETE_AGE_SECONDS = 180
PRUNE_ANNOTATION = "patterns.gitops.hybrid-cloud-patterns.io/prune"
TRACKING_ANNOTATION = "argocd.argoproj.io/tracking-id"
SYNC_OPTIONS_ANNOTATION = "argocd.argoproj.io/sync-options"
PROTECTED_SINGLETONS = {("Proxy", "cluster"), ("Image", "cluster")}
PROTECTED_NAMESPACES = {"openshift-storage"}
PROTECTED_RESOURCES = {
    ("Subscription", "openshift-storage", "odf-operator"),
    ("OperatorGroup", "openshift-storage", "openshift-storage-operator-group"),
}
METADATA_TEMPLATE = (
    '{{range .items}}{{.metadata.name}}{{"\\t"}}{{.metadata.uid}}'
    '{{"\\t"}}{{.metadata.creationTimestamp}}'
    '{{"\\t"}}{{with .metadata.labels}}{{index . "argocd.argoproj.io/instance"}}{{end}}'
    '{{"\\t"}}{{with .metadata.annotations}}{{index . "argocd.argoproj.io/tracking-id"}}{{end}}'
    '{{"\\t"}}{{with .metadata.annotations}}{{index . "argocd.argoproj.io/sync-options"}}{{end}}'
    '{{"\\t"}}{{range $i,$f := .metadata.finalizers}}{{if $i}},{{end}}{{$f}}{{end}}'
    '{{"\\t"}}{{with .metadata.labels}}{{index . "app.kubernetes.io/managed-by"}}{{end}}'
    '{{"\\t"}}{{with .metadata.labels}}{{index . "ztvp.io/certificate-bundle"}}{{end}}'
    '{{"\\t"}}{{with .metadata.annotations}}{{index . "ztvp.io/source"}}{{end}}{{"\\n"}}{{end}}'
)


class UninstallError(RuntimeError):
    pass


_EXPECTED_CLUSTER_CONTEXT: dict[str, str] | None = None
_ACCESS_PROMPT_LOCK = threading.Lock()
_ACCESS_PAUSED_SECONDS = 0.0
_ACCESS_FAILURE_MARKERS = (
    "unauthorized",
    "authentication required",
    "you must be logged in",
    "server has asked for the client to provide credentials",
    "access token is invalid",
    "access token has expired",
    "invalid bearer token",
    "unable to connect to the server",
    "connection refused",
    "connection reset",
    "no such host",
    "dial tcp",
    "i/o timeout",
    "tls handshake timeout",
    "context deadline exceeded",
    "client.timeout exceeded",
    "request canceled",
    "server misbehaving",
    "unexpected eof",
)
_AUTH_FAILURE_MARKERS = (
    "unauthorized",
    "authentication required",
    "you must be logged in",
    "server has asked for the client to provide credentials",
    "access token is invalid",
    "access token has expired",
    "invalid bearer token",
)
_READ_ONLY_OC_VERBS = {
    "get",
    "logs",
    "describe",
    "explain",
    "wait",
    "whoami",
    "version",
    "api-resources",
}


def set_expected_cluster_context(context: dict[str, str] | None) -> None:
    """Keep automatic reconnects bound to the cluster and user in the saved plan."""
    global _EXPECTED_CLUSTER_CONTEXT
    _EXPECTED_CLUSTER_CONTEXT = context


def access_pause_total() -> float:
    """Total time spent waiting for an administrator to restore cluster access."""
    return _ACCESS_PAUSED_SECONDS


def _cluster_access_probe() -> tuple[bool, str]:
    """Check both the active identity and a small authenticated API read."""
    api = subprocess.run(
        ["oc", "get", "namespace", "default", "-o", "name"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if api.returncode:
        detail = (api.stderr or api.stdout or "API probe failed").strip()
        return False, detail.splitlines()[-1][:300]
    identity = subprocess.run(
        ["oc", "whoami"], check=False, capture_output=True, text=True, timeout=10
    )
    server = subprocess.run(
        ["oc", "whoami", "--show-server"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if identity.returncode or server.returncode:
        detail = (
            identity.stderr
            or server.stderr
            or identity.stdout
            or server.stdout
            or "identity probe failed"
        ).strip()
        return False, detail.splitlines()[-1][:300]

    actual = {"user": identity.stdout.strip(), "server": server.stdout.strip()}
    expected = _EXPECTED_CLUSTER_CONTEXT or {}
    mismatches = [
        key
        for key in ("user", "server")
        if expected.get(key) and actual[key] != expected[key]
    ]
    if mismatches:
        expected_text = ", ".join(f"{key}={expected[key]}" for key in mismatches)
        actual_text = ", ".join(f"{key}={actual[key]}" for key in mismatches)
        return (
            False,
            f"active oc context differs from the saved plan ({actual_text}; expected {expected_text})",
        )
    return True, ""


def ensure_cluster_access(*, failure: str = "") -> None:
    """Pause interactively on lost access, then continue after the same login is restored."""
    global _ACCESS_PAUSED_SECONDS
    with _ACCESS_PROMPT_LOCK:
        first_probe = True
        pause_started = time.monotonic()
        while True:
            try:
                available, detail = _cluster_access_probe()
            except (OSError, subprocess.TimeoutExpired) as exc:
                available, detail = False, str(exc)
            if available:
                if not first_probe:
                    _ACCESS_PAUSED_SECONDS += time.monotonic() - pause_started
                    print(
                        "Cluster access restored; continuing the current operation.",
                        flush=True,
                    )
                return

            if first_probe:
                task = f" while {failure}" if failure else ""
                print(
                    f"\nCluster API access was lost{task}: {detail}\n"
                    "The current operation is paused. In another terminal, run `oc login` against the same API server "
                    "with the same cluster-admin identity, then press Enter here. Safe reads are retried; an uncertain "
                    "write is not replayed.\n"
                    "Press Ctrl+C to stop this invocation. After restoring access, rerun the same "
                    "command; if uninstall "
                    "has started, continue with `resume` and the same saved plan.",
                    file=sys.stderr,
                    flush=True,
                )
                first_probe = False
            else:
                print(
                    f"Cluster access is still unavailable: {detail}",
                    file=sys.stderr,
                    flush=True,
                )
            if not sys.stdin.isatty():
                raise UninstallError(
                    "Cluster API access is unavailable in non-interactive mode. Log in with `oc login` and rerun "
                    "the same command (for an uninstall already started, use `resume` with the saved plan)."
                )
            try:
                input("Press Enter after restoring cluster access… ")
            except EOFError as exc:
                raise UninstallError(
                    "Cluster API access is unavailable and no interactive terminal is attached. "
                    "Log in again and rerun `resume` with the saved plan."
                ) from exc


def _oc_verb(command: list[str]) -> str:
    args = command[1:]
    skip_value = False
    for token in args:
        if skip_value:
            skip_value = False
            continue
        if token in {"-n", "--namespace", "-c", "--context", "--request-timeout"}:
            skip_value = True
        elif not token.startswith("-"):
            return token
    return ""


def _is_access_failure(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _ACCESS_FAILURE_MARKERS)


def _is_auth_failure(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _AUTH_FAILURE_MARKERS)


def oc_run(
    command: list[str],
    *,
    check: bool = False,
    capture_output: bool = True,
    text: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    """Run an oc command and recover safely from expired credentials or lost API access."""
    if not command or command[0] != "oc":
        raise UninstallError("oc_run accepts only oc commands")
    verb = _oc_verb(command)
    read_only = verb in _READ_ONLY_OC_VERBS
    attempts = 0
    while attempts < 3:
        attempts += 1
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=capture_output,
                text=text,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            ensure_cluster_access(failure=f"checking `{shlex.join(command[:3])}`")
            if not read_only:
                raise UninstallError(
                    f"The cluster request `{shlex.join(command[:3])}` timed out; its result may be uncertain. "
                    "Check the live state and continue with `resume` using the saved plan."
                ) from exc
            continue
        except OSError as exc:
            raise UninstallError(
                f"Could not run {shlex.join(command[:2])}: {exc}"
            ) from exc

        if not result.returncode:
            return result
        detail = (result.stderr or result.stdout).strip()
        if not _is_access_failure(detail):
            if check:
                summary = (
                    detail.splitlines()[-1][:300]
                    if detail
                    else f"exit {result.returncode}"
                )
                raise UninstallError(
                    f"Command failed ({shlex.join(command[:3])}): {summary}"
                )
            return result

        ensure_cluster_access(failure=f"running `{shlex.join(command[:3])}`")
        if not read_only and not _is_auth_failure(detail):
            raise UninstallError(
                f"The connection dropped during `{shlex.join(command[:3])}`; the operation may have completed. "
                "Check the live state and continue with `resume` using the saved plan."
            )

    raise UninstallError(
        f"Cluster access returned but `{shlex.join(command[:3])}` still failed. "
        "Check the current oc login and continue with `resume` using the saved plan."
    )


def run(command: list[str], *, check: bool = True, timeout: int = 60) -> str:
    try:
        if command and command[0] == "oc":
            return oc_run(command, check=check, timeout=timeout).stdout
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UninstallError(f"Could not run {shlex.join(command[:2])}: {exc}") from exc
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        summary = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise UninstallError(f"Command failed ({shlex.join(command[:3])}): {summary}")
    return result.stdout


def oc_json(*args: str, timeout: int = 90) -> dict[str, Any]:
    output = run(["oc", *args, "-o", "json"], timeout=timeout)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise UninstallError(f"oc returned invalid JSON for {args[0]}") from exc


def oc_template(args: list[str], *, allow_missing: bool = False) -> str:
    result = oc_run(
        ["oc", *args, "-o", "go-template=" + METADATA_TEMPLATE],
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if result.returncode:
        message = result.stderr.strip()
        lower = message.lower()
        if allow_missing and any(
            x in lower
            for x in (
                "not found",
                "doesn't have a resource type",
                "could not find the requested resource",
            )
        ):
            return ""
        raise UninstallError(
            "oc metadata query failed; check API access and resource kind"
        )
    return result.stdout


def metadata_rows(output: str) -> list[dict[str, str]]:
    rows = []
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 10 or fields[0].startswith("<"):
            continue
        keys = (
            "name",
            "uid",
            "created",
            "instance",
            "trackingId",
            "syncOptions",
            "finalizers",
            "managedBy",
            "certificateBundle",
            "sourceAnnotation",
        )
        rows.append({k: "" if v == "<no value>" else v for k, v in zip(keys, fields)})
    return rows


def iso_time(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def deep_merge(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    result = dict(left)
    for key, value in right.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def set_dotted(mapping: dict[str, Any], dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    current = mapping
    for key in keys[:-1]:
        child = current.setdefault(key, {})
        if not isinstance(child, dict):
            return
        current = child
    current[keys[-1]] = value


def load_yaml(text: str, source_file: str) -> dict[str, Any]:
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError as exc:
        raise UninstallError("PyYAML is required: install python3-pyyaml") from exc
    try:
        value = yaml.safe_load(text) or {}
    except Exception as exc:  # YAML parser errors vary by PyYAML version.
        raise UninstallError(
            f"Could not parse source YAML {source_file}: {exc}"
        ) from exc
    if not isinstance(value, dict):
        raise UninstallError(f"Expected a YAML mapping in {source_file}")
    return value


def source_yaml(
    repo: str, revision: str, files: list[str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Fetch only the deployed commit; return merged values and file hashes."""
    with tempfile.TemporaryDirectory(prefix="ztvp-uninstall-") as temp:
        run(["git", "init", "--quiet", temp])
        run(["git", "-C", temp, "remote", "add", "origin", repo])
        try:
            run(
                [
                    "git",
                    "-C",
                    temp,
                    "fetch",
                    "--quiet",
                    "--depth=1",
                    "origin",
                    revision,
                ],
                timeout=120,
            )
            run(["git", "-C", temp, "checkout", "--quiet", "--detach", "FETCH_HEAD"])
        except UninstallError as exc:
            raise UninstallError(
                "Could not fetch the deployed Pattern Git revision; check repository access"
            ) from exc
        fetched = run(["git", "-C", temp, "rev-parse", "HEAD"]).strip()
        if fetched != revision:
            raise UninstallError(
                f"Fetched Git revision {fetched} differs from deployed revision {revision}"
            )

        merged: dict[str, Any] = {}
        hashes: dict[str, str] = {}
        for item in files:
            path = item.removeprefix("$patternref/").lstrip("/")
            output = subprocess.run(
                ["git", "-C", temp, "show", f"{revision}:{path}"],
                check=False,
                capture_output=True,
                text=True,
            )
            if output.returncode:
                continue  # Argo CD's ignoreMissingValueFiles is true in this Pattern.
            hashes[path] = hashlib.sha256(output.stdout.encode()).hexdigest()
            merged = deep_merge(merged, load_yaml(output.stdout, path))
        return merged, hashes


def parse_source_configuration(
    root: dict[str, Any], repo: str, revision: str
) -> dict[str, Any]:
    sources = root.get("spec", {}).get("sources") or []
    pattern_source = next((s for s in sources if s.get("repoURL") == repo), None)
    chart_source = next((s for s in sources if s.get("chart") == "clustergroup"), None)
    if not pattern_source or not chart_source:
        raise UninstallError(
            "Root Application does not expose the expected Pattern and clustergroup sources"
        )
    helm = chart_source.get("helm", {})
    files = helm.get("valueFiles", [])
    merged, hashes = source_yaml(repo, revision, files)
    cluster_group = merged.get("clusterGroup", {})
    app_configs = cluster_group.get("applications", {})
    expected_apps = []
    for key, config in app_configs.items():
        config = config if isinstance(config, dict) else {}
        if config.get("enabled") is False or config.get("disabled") is True:
            continue
        name = config.get("name", key)
        expected_apps.append(
            {
                "name": str(name),
                "wave": config.get("annotations", {}).get(
                    "argocd.argoproj.io/sync-wave"
                ),
                "path": config.get("path", ""),
            }
        )

    source_subscriptions = []
    for item in cluster_group.get("subscriptions", {}).values():
        if isinstance(item, dict) and item.get("name") and item.get("namespace"):
            source_subscriptions.append(
                {"name": str(item["name"]), "namespace": str(item["namespace"])}
            )

    chart_values, chart_hashes = source_yaml(
        repo, revision, ["charts/ztvp-certificates/values.yaml"]
    )
    certificate_values = chart_values
    cert_app = app_configs.get("ztvp-certificates", {})
    overrides = cert_app.get("overrides", []) if isinstance(cert_app, dict) else []
    for override in overrides:
        if isinstance(override, dict) and override.get("name"):
            set_dotted(certificate_values, str(override["name"]), override.get("value"))

    return {
        "expectedApps": sorted(expected_apps, key=lambda x: x["name"]),
        "subscriptions": sorted(
            source_subscriptions, key=lambda x: (x["namespace"], x["name"])
        ),
        "sourceFiles": hashes | chart_hashes,
        "trustNames": {
            "trustedBundle": certificate_values.get("configMapName", "ztvp-trusted-ca"),
            "proxy": certificate_values.get("proxyCA", {}).get(
                "configMapName", "ztvp-proxy-ca"
            ),
            "image": certificate_values.get("imagePullTrust", {}).get(
                "configMapName", "ztvp-registry-cas"
            ),
        },
        "distributionNamespaces": certificate_values.get("distribution", {}).get(
            "targetNamespaces", []
        ),
    }


def get_app_sources(app: dict[str, Any]) -> list[dict[str, Any]]:
    spec = app.get("spec", {})
    return spec.get("sources") or ([spec["source"]] if spec.get("source") else [])


def app_revision(app: dict[str, Any], repo: str, is_root: bool = False) -> str:
    status = app.get("status", {})
    if is_root:
        history = status.get("history", [])
        if history:
            revisions = history[-1].get("revisions", [])
            sources = get_app_sources(app)
            for i, source in enumerate(sources):
                if source.get("repoURL") == repo and i < len(revisions):
                    return revisions[i]
    sync = status.get("sync", {})
    if sync.get("revision"):
        return sync["revision"]
    revisions = sync.get("revisions", [])
    sources = get_app_sources(app)
    for i, source in enumerate(sources):
        if source.get("repoURL") == repo and i < len(revisions):
            return revisions[i]
    return ""


def resource_ref(item: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        item.get("group", ""),
        item.get("kind", ""),
        item.get("namespace", ""),
        item.get("name", ""),
    )


def is_protected_resource(item: dict[str, Any]) -> bool:
    """Honor current hard-coded shared-resource rules even in older plans."""
    return bool(
        item.get("protect")
        or (item.get("kind"), item.get("name")) in PROTECTED_SINGLETONS
        or (
            item.get("kind") == "Namespace" and item.get("name") in PROTECTED_NAMESPACES
        )
        or (item.get("kind"), item.get("namespace", ""), item.get("name", ""))
        in PROTECTED_RESOURCES
    )


def query_tracked_refs(
    resources: list[dict[str, Any]], *, allow_missing: bool = False
) -> dict[tuple[str, str, str, str], dict[str, str]]:
    refs = {resource_ref(x) for x in resources if x.get("kind") and x.get("name")}
    groups: dict[tuple[str, str, str], list[tuple[str, str, str, str]]] = {}
    for key in refs:
        groups.setdefault((key[0], key[1], key[2]), []).append(key)
    live: dict[tuple[str, str, str, str], dict[str, str]] = {}

    def query_group(
        group: str, kind: str, namespace: str
    ) -> tuple[list[tuple[str, str, str, str]], list[dict[str, str]]]:
        resource_type = f"{kind}.{group}" if group else kind
        args = ["get", resource_type]
        if namespace:
            args += ["-n", namespace]
        return groups[(group, kind, namespace)], metadata_rows(
            oc_template(args, allow_missing=allow_missing)
        )

    # These reads are independent. A small worker pool keeps a large Pattern
    # inventory responsive without overwhelming the API server.
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(query_group, *key) for key in groups]
        for future in concurrent.futures.as_completed(futures):
            keys, rows = future.result()
            for row in rows:
                for key in keys:
                    if key[3] == row["name"]:
                        live[key] = row
    return live


def all_inventory_resources(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Merge Argo-tracked and operator-created resource identities."""
    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    collections = [
        plan.get("resources", []),
        plan.get("operatorResources", []),
        plan.get("execution", {}).get("recoveryResources", []),
    ]
    for collection in collections:
        for item in collection:
            key = resource_ref(item)
            if key in merged:
                merged[key] = merged[key] | item
            else:
                merged[key] = dict(item)
    return list(merged.values())


def query_named_configmaps(names: list[str]) -> list[dict[str, str]]:
    """Inventory only metadata for named ZTVP trust ConfigMaps."""
    template = (
        '{{range .items}}{{.metadata.namespace}}{{"\\t"}}{{.metadata.name}}'
        '{{"\\t"}}{{.metadata.uid}}{{"\\t"}}{{.metadata.creationTimestamp}}'
        '{{"\\t"}}{{with .metadata.labels}}{{index . "app.kubernetes.io/managed-by"}}{{end}}'
        '{{"\\t"}}{{with .metadata.labels}}{{index . "ztvp.io/certificate-bundle"}}{{end}}'
        '{{"\\t"}}{{with .metadata.annotations}}{{index . "ztvp.io/source"}}{{end}}{{"\\n"}}{{end}}'
    )
    wanted = set(n for n in names if n)
    if not wanted:
        return []
    proc = oc_run(
        ["oc", "get", "configmaps", "-A", "-o", "go-template=" + template],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode:
        raise UninstallError(
            "Could not query ConfigMap metadata; check cluster-admin API access"
        )
    result = []
    for line in proc.stdout.splitlines():
        f = line.split("\t")
        if len(f) == 7 and f[1] in wanted:
            result.append(
                dict(
                    zip(
                        (
                            "namespace",
                            "name",
                            "uid",
                            "created",
                            "managedBy",
                            "certificateBundle",
                            "sourceAnnotation",
                        ),
                        ["" if x == "<no value>" else x for x in f],
                    )
                )
            )
    return result


def get_cluster_context() -> dict[str, str]:
    return {
        "user": run(["oc", "whoami"]).strip(),
        "server": run(["oc", "whoami", "--show-server"]).strip(),
    }


def plan_digest(plan: dict[str, Any]) -> str:
    unsigned = {k: v for k, v in plan.items() if k not in ("digest", "execution")}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def write_private(path: pathlib.Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(document, indent=2, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(data)
    os.chmod(path, 0o600)


def read_plan(path: pathlib.Path) -> dict[str, Any]:
    try:
        plan = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise UninstallError(f"Cannot read plan file {path}: {exc}") from exc
    if plan.get("schemaVersion") != SCHEMA or plan.get("digest") != plan_digest(plan):
        raise UninstallError("Plan schema or digest is invalid; run plan again")
    return plan
