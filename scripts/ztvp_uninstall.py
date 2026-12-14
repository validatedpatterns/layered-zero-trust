#!/usr/bin/env python3
"""Inventory, remove, and verify a Layered Zero Trust Pattern installation."""

from __future__ import annotations

import argparse
import pathlib
import sys

from ztvp_uninstall_modules.common import UninstallError, read_plan, write_private
from ztvp_uninstall_modules.plan import discover, print_plan
from ztvp_uninstall_modules.uninstall import (
    force_remove_finalizer,
    resume_uninstall,
    uninstall,
)
from ztvp_uninstall_modules.verify import print_verify_report, verify


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan", help="read-only inventory and reverse-wave plan")
    p_plan.add_argument("--pattern", required=True)
    p_plan.add_argument("--namespace", default="patterns-operator")
    p_plan.add_argument(
        "--output",
        required=True,
        type=pathlib.Path,
        help="private path for the live inventory plan; do not place it in source control",
    )
    p_uninstall = sub.add_parser(
        "uninstall", help="delete the Pattern after plan review"
    )
    p_uninstall.add_argument("--plan", required=True, type=pathlib.Path)
    p_uninstall.add_argument("--confirm-digest", required=True)
    p_uninstall.add_argument("--timeout", type=int, default=1800)
    p_uninstall.add_argument(
        "--clear-ztvp-trust",
        action="store_true",
        help="remove Proxy/Image refs only when they match Git and install-created ConfigMaps",
    )
    p_uninstall.add_argument(
        "--remove-dedicated-argocd",
        action="store_true",
        help="remove the sole ArgoCD instance after all target Applications are gone",
    )
    p_uninstall.add_argument(
        "--confirm-dedicated-argocd-namespace-ownership",
        action="store_true",
        help=(
            "confirm the otherwise-empty dedicated ArgoCD namespace belongs to this install "
            "even if created before the Pattern CR"
        ),
    )
    p_uninstall.add_argument(
        "--allow-older-tracked-resources",
        action="store_true",
        help="allow pruning Git-tracked resources created before the Pattern CR after review",
    )
    p_uninstall.add_argument(
        "--delete-completed-tekton-pods",
        action="store_true",
        help="delete only completed Tekton pods listed as blockers and using target PVCs",
    )
    p_uninstall.add_argument(
        "--force",
        action="store_true",
        help="enable guarded recovery for old terminal pods, recreated source CRs, and orphaned known finalizers",
    )
    p_resume = sub.add_parser(
        "resume", help="continue post-delete cleanup from a saved, started plan"
    )
    p_resume.add_argument("--plan", required=True, type=pathlib.Path)
    p_resume.add_argument("--confirm-digest", required=True)
    p_resume.add_argument("--timeout", type=int, default=1800)
    p_resume.add_argument(
        "--force",
        action="store_true",
        help="enable guarded recovery for old terminal pods, recreated source CRs, and orphaned known finalizers",
    )
    p_resume.add_argument(
        "--confirm-dedicated-argocd-namespace-ownership",
        action="store_true",
        help=(
            "confirm the otherwise-empty dedicated ArgoCD namespace belongs to this install "
            "even if created before the Pattern CR"
        ),
    )
    p_force = sub.add_parser(
        "force-finalizer",
        help=(
            "release one inventoried deleting resource finalizer; ACS policy cleanup "
            "requires separate Central-absence confirmation"
        ),
    )
    p_force.add_argument("--plan", required=True, type=pathlib.Path)
    p_force.add_argument("--confirm-digest", required=True)
    p_force.add_argument(
        "--resource",
        required=True,
        help="KIND/NAMESPACE/NAME exactly as listed in the saved plan",
    )
    p_force.add_argument(
        "--finalizer",
        required=True,
        help="exact finalizer string shown by plan/cluster inspection",
    )
    p_force.add_argument(
        "--allow-controller-finalizer-removal",
        action="store_true",
        help="explicitly acknowledge that a controller cleanup hook will be bypassed",
    )
    p_force.add_argument(
        "--confirm-acs-policy-absent-from-central",
        action="store_true",
        help="confirm an ACS administrator checked the connected Central and found no matching policy",
    )
    p_verify = sub.add_parser(
        "verify", help="verify Pattern removal and report retained resources"
    )
    p_verify.add_argument("--plan", required=True, type=pathlib.Path)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            plan = discover(args.pattern, args.namespace)
            write_private(args.output, plan)
            print_plan(plan, args.output)
            return 2 if plan["blockers"] else 0
        if args.command == "uninstall":
            uninstall(
                args.plan,
                args.confirm_digest,
                args.timeout,
                args.clear_ztvp_trust,
                args.remove_dedicated_argocd,
                args.allow_older_tracked_resources,
                args.delete_completed_tekton_pods,
                args.force,
                args.confirm_dedicated_argocd_namespace_ownership,
            )
            return 0
        if args.command == "resume":
            resume_uninstall(
                args.plan,
                args.confirm_digest,
                args.timeout,
                args.force,
                args.confirm_dedicated_argocd_namespace_ownership,
            )
            return 0
        if args.command == "force-finalizer":
            force_remove_finalizer(
                args.plan,
                args.confirm_digest,
                args.resource,
                args.finalizer,
                args.allow_controller_finalizer_removal,
                args.confirm_acs_policy_absent_from_central,
            )
            return 0
        report = verify(args.plan)
        print_verify_report(report)
        trust_unresolved = read_plan(args.plan).get("execution", {}).get(
            "clearZtvpTrust", False
        ) and any(report["ztvpTrustFields"].values())
        clean = not (
            report["patternPresent"]
            or report["applicationsRemaining"]
            or report["trackedResourcesRemaining"]
            or report["identityChangedResources"]
            or report["missingProtectedResources"]
            or report["sourceNamedConfigMapsRemaining"]
            or report["patternConfiguredSubscriptionsRemaining"]
            or report["patternInstalledCSVsRemaining"]
            or report["replacementSourceCSVsRemaining"]
            or trust_unresolved
            or report["dedicatedArgoCDNamespace"].get("unresolved", False)
        )
        return 0 if clean else 2
    except UninstallError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
