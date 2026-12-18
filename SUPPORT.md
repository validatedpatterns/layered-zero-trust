# Layered Zero Trust support policy

The Layered Zero Trust Validated Pattern (ZTVP) provides a reference architecture,
deployment automation, integration configuration, and demonstrations of Zero Trust
capabilities. The ZTVP maintainers provide best-effort assistance with those
artifacts. Support for individual products follows the terms and lifecycle of
each product and your subscription or support agreement.

The current validation tier is recorded in [pattern metadata](pattern-metadata.yaml)
and on the [public pattern page](https://validatedpatterns.io/patterns/layered-zero-trust/).
A validation tier describes the maintenance and testing of the pattern. It does
not create a product subscription, a pattern-level service level agreement (SLA),
or a 24-hour incident response service.

## Getting help

Use the following channels to route your request:

| Request | Where to report it | Responsibility |
| --- | --- | --- |
| Pattern installation, GitOps reconciliation, integration, documented use cases, or documentation | [ZTVP GitHub issues](https://github.com/validatedpatterns/layered-zero-trust/issues) | ZTVP maintainers investigate the pattern configuration and coordinate with component maintainers. |
| A defect in a Red Hat product, including a production incident | [Red Hat Support](https://access.redhat.com/support/) | The product support organization handles the case under your subscription and the product support policy. |
| A defect in a third-party product or community project | The vendor support service or the upstream project's issue tracker | The vendor or upstream community handles the component defect. ZTVP maintainers can help isolate an integration problem. |
| A problem in the Validated Patterns Operator or a shared chart | The [Validated Patterns community](https://groups.google.com/g/validatedpatterns/about), or the component repository when known | The Validated Patterns team and component maintainers investigate framework problems on a best-effort basis. A ZTVP issue can track the impact on this pattern. |
| A suspected security vulnerability or exposed credential | The private channels in [Reporting security issues](#reporting-security-issues) | The security contact coordinates investigation and disclosure. |
| A feature request | [ZTVP GitHub issues](https://github.com/validatedpatterns/layered-zero-trust/issues) | ZTVP maintainers assess the use case, scope, and maintenance cost. |

If you cannot identify the responsible component, start with a ZTVP issue. For
general guidance, join the Validated Patterns group and contact
[validatedpatterns@googlegroups.com](mailto:validatedpatterns@googlegroups.com).
Use private security channels for confidential reports.

## Scope of pattern assistance

This policy covers the documented core and optional capabilities across all ZTVP
layers, for the configurations described in the repository and public
documentation. Optional components are within scope when you enable them through
the documented configuration and meet their prerequisites.

| Area | Included pattern artifacts and integrations |
| --- | --- |
| Framework and foundations | Pattern bootstrap, Helm values, Argo CD applications, certificate configuration, compliance scanning, cluster management, and runtime security policies. |
| Identity, secrets, and feature sets | Keycloak authentication, ZTWIM workload identities, Vault and External Secrets Operator integration, Quay and object storage integration, and Network Observability configuration. |
| Application and supply-chain use cases | The qtodo demonstrations, data protection, network segmentation, image and artifact signing, verification, provenance, and SBOM processing with OpenShift Pipelines, RHTAS, and RHTPA. |
| Documented deployment variants | Managed clusters, private repositories, disconnected environments, user-defined networks, and Confidential Containers, subject to each guide's platform requirements and known limitations. |

The [architecture and use-case documentation](docs/README.md),
[user journeys](docs/USER-JOURNEYS.md), and
[public guides](https://validatedpatterns.io/patterns/layered-zero-trust/)
describe the intended behavior. Report a mismatch between those guides and an
implemented workflow as a pattern issue.

Pattern assistance covers reproducing defects, correcting repository artifacts,
documenting workarounds, and coordinating dependencies. Operating a customer
environment, recovering customer data, implementing customer-specific
applications, and providing a managed security service require separate
operational or commercial arrangements. The sample applications demonstrate
integrations; they do not carry a separate application support subscription.

## Product and demonstration dependencies

Red Hat products retain their own subscription, platform, configuration, and
lifecycle requirements. Deploying a product through ZTVP does not extend those
requirements. The same applies to optional Red Hat products.

Third-party components, including HashiCorp Vault, require their own vendor
agreement when you need commercial support. Community editions receive the
assistance available from their communities. A supported substitute must meet
the documented integration requirements and undergo validation with the pattern.

Demonstration tooling has its own support boundary. In the optional secure
supply-chain demonstration, **Syft generates the software bill of materials
(SBOM) for the built qtodo image**. The pipeline signs the SBOM through RHTAS and
can upload it to RHTPA for analysis. Syft runs in a pipeline task; it is not a
core ZTVP service or a prerequisite for the default deployment.

The [supply-chain chart](charts/supply-chain/values.yaml) currently selects a Syft
image from the `rh-syft-tech-preview` namespace. Assistance with the demonstration
does not extend vendor support to that image. Its supportability must be assessed
separately from functional validation and from the RHTPA product subscription.
See the [SBOM workflow](docs/supply-chain.md#sbom-generation-and-demonstration-tooling)
for its role and configuration.

Technology Preview functionality and features behind feature gates retain their
vendor restrictions. For Maintained-tier qualification, the nominated scope must
meet the [Maintained requirements](https://validatedpatterns.io/contribute/maintained/),
including the prohibition on relying on those features. Describing a dependency
as optional or demonstration tooling does not establish an exception to that rule.

## Validated versions and test evidence

Use the [support matrix](docs/support-matrix.md) for the validated combinations of
OpenShift and component versions. Use [pattern metadata](pattern-metadata.yaml)
and the relevant deployment guide for infrastructure requirements and version
exclusions. Check the documentation at the Git revision that you deploy.

Validation applies to the versions, platforms, features, and configurations
exercised by a test. The matrix includes optional products; enabling an optional
component does not by itself make the deployment unvalidated. A result for one
configuration does not establish that every combination of optional features,
clouds, cluster topologies, or upgrade paths has passed.

The [public CI status](https://validatedpatterns.io/ci/?pattern=layeredzerotrust)
provides automated test evidence. Maintainers also use documented manual and
integration test results when assessing compatibility. Evidence must identify
the tested revision, date, component versions, environment, enabled features,
test scope, and outcome. Maintainers link relevant evidence from the matrix,
test documentation, or the issue that tracks validation.

An outdated badge or CI infrastructure failure does not invalidate a separately
recorded successful test. It also does not demonstrate a current passing CI run.
Report discrepancies between published results and the documented matrix so that
maintainers can correct the record.

Validation follows the requirements of the published tier:

* At the Tested tier, the test plan must pass at least quarterly on a nominated,
  currently supported OpenShift release.
* At the Maintained tier, test plan automation must run on every pattern change
  or at least weekly, and the pattern must undergo testing on all currently
  supported OpenShift Extended Update Support (EUS) releases required by that
  tier. Maintainers keep the applicable release set explicit in the matrix.

A change of tier requires the Validated Patterns promotion process and supporting
evidence. This policy does not claim that a proposed tier or test cadence is
already in effect.

## Reporting a pattern issue

Search existing issues, then provide the following information in a new report:

* The pattern repository, branch, and commit, including the last working revision
  if the problem is a regression.
* The OpenShift version, installed operator versions, Helm chart versions, and
  relevant container image tags or digests.
* The infrastructure provider, cluster topology, node resources, storage, and
  relevant network, proxy, certificate, or disconnected-environment settings.
* The enabled optional components, installation method, and sanitized differences
  from the documented values.
* The reproduction steps, expected behavior, observed behavior, and impact.
* The relevant Argo CD application status, failing job or pipeline task, error
  messages, and test results, with timestamps.
* Any recent cluster, operator, chart, application, or configuration changes.

Remove tokens, passwords, private keys, kubeconfig credentials, customer data,
and internal identifiers before sharing diagnostics. Do not attach complete
secret values files, Vault initialization data, or an unreviewed cluster
must-gather archive to a public issue. If deeper diagnostics are necessary,
coordinate an appropriate private channel with the responsible support team.

For an enhancement, describe the problem, intended users, affected components,
and expected behavior. For a documentation issue, include the page URL and the
instruction or statement that needs correction.

## Response expectations and escalation

The [Validated Patterns support policy](https://validatedpatterns.io/contribute/support-policies/)
defines the following expectations for requests to which it applies:

| Request | Expected initial handling |
| --- | --- |
| CI failure | Response within five business days; the VP team collectively triages applicable CI failures each Monday. |
| Pattern security report | Response within five business days through the private reporting channel. |
| Pull request | Initial feedback within ten business days, subject to maintainer availability. |
| Other pattern issues and enhancements | Best-effort triage by the responsible maintainers; no fixed response or resolution deadline. |
| Product support case | Response and escalation under the relevant product support agreement. |

These are response expectations, not contractual SLAs or guaranteed fix dates.
An initial response can identify the owner, request reproduction details, or
provide a workaround. The ZTVP project does not offer continuous on-call coverage.

For an unanswered non-security request, follow up on the existing issue. If an
applicable response expectation has elapsed, contact the Validated Patterns group
with the issue link and impact. For security reports, follow up privately with
the original security contact. For production product incidents, use your
vendor's support and escalation process without waiting for GitHub triage.

## Maintenance and regression handling

The owners listed in [pattern metadata](pattern-metadata.yaml) coordinate ZTVP
maintenance, with component contributors and Validated Patterns maintainers.
The issue or pull request records the person responsible for each investigation
or change. Maintainers update ownership information when responsibilities change.

Maintainers prioritize security exposure, data loss, broken validated deployment
paths, and regressions in documented security controls ahead of enhancements.
For a confirmed breakage, they:

1. Record the affected revisions, versions, configurations, and impact.
2. Identify an owner and link any product or shared-chart dependency.
3. Document a safe workaround or the affected configuration's limitations when
   an immediate fix is unavailable.
4. Review unresolved breakages at least weekly and record progress or blockers
   in the tracking issue, subject to security disclosure restrictions.
5. Validate the fix against the affected workflow, add or update regression
   coverage where appropriate, and publish the relevant fix and test evidence.

A public issue remains the reference for non-confidential status, including when
an internal tracker or product case carries additional details. If a regression
prevents successful validation, maintainers update the results and compatibility
guidance rather than representing the affected configuration as currently passing.

## Upgrades, customizations, and lifecycle

Use a recorded Git revision and retain your configuration changes so that you can
reproduce a deployment. A moving branch or operator channel can introduce changes
after the last validation. Test upgrades in a non-production environment and
follow each product's supported upgrade procedures. Successful fresh-install
testing does not establish upgrade or rollback support.

Maintainers accept reports from forks and customized deployments. They can request
a minimal reproduction using a documented configuration to isolate a defect.
Custom applications, substituted products, and configuration changes require
their own validation; they do not automatically inherit the pattern's results.
Cluster operation, backups, recovery, capacity, access control, and production
change approval remain the deployment owner's responsibilities.

The support matrix and upstream product lifecycles define the actively validated
version scope. Older tags and branches do not receive a separate long-term
maintenance or backport commitment unless maintainers explicitly document one.
Maintainers record additions, retirements, incompatible changes, and migration
guidance in the relevant matrix, documentation, and change history. Product
end-of-support dates apply independently of a past successful pattern test.

## Reporting security issues

Report suspected vulnerabilities in pattern code, configuration, demonstrations,
or shared framework components privately to
[validated-patterns-team@redhat.com](mailto:validated-patterns-team@redhat.com).
Include the affected revision, component, impact, and a minimal reproduction.
Do not publish exploit details or credentials in a public issue or mailing list.

For a vulnerability in a Red Hat product, follow the
[Red Hat vulnerability reporting process](https://access.redhat.com/security/team/contact/).
For a third-party product, use that vendor's security reporting process. If the
responsible component is unclear, start with the private pattern security contact.

The responsible maintainers and security teams coordinate fixes and disclosure.
If credentials have been exposed, revoke or rotate them through your incident
response process; deleting a public attachment does not revoke a credential.

## Policy ownership and changes

The ZTVP maintainers own this policy. They review it when the pattern's tier,
ownership, component scope, validation coverage, or upstream support policies
change. Policy changes follow the normal pull request review process in this
repository. This file is the canonical ZTVP support policy; the public
documentation links here to keep responsibilities and contact information
consistent.
