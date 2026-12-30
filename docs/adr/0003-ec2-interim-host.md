# ADR 0003 — One EC2 instance as the interim host

**Status:** accepted, 2026-12-30

## Context

v1.0 names EKS as the deployment target. The only deployable service today is
the prerendered web UI. An EKS control plane, two nodes and a NAT gateway cost
many times what that one container needs.

## Decision

Host the web app on a single EC2 instance (Docker + Nginx, Terraform in
`infra/terraform/environments/ec2`) until there is more than one service to
run. `deploy.yml` targets EC2. The EKS Terraform, Helm chart and kind check in
CI stay as they are.

## Consequences

- Success criterion 2 in SPEC_VERSION.md (Helm on a real EKS cluster) is
  deferred, not met.
- One instance is a single point of failure. Deploys don't cause downtime; an
  instance failure does.
- Returning to EKS means restoring the Helm step in `deploy.yml` (see git
  history). The two environments both create the `culprit-web` ECR repository
  and the GitHub OIDC provider, so they can't be applied to one account together.

## Alternatives considered

- **EKS now:** cost without a workload that needs it.
- **S3 + CloudFront:** cheapest for a static site, but the planned API needs a
  server, and it wouldn't exercise the container release path.
- **ECS Fargate:** a good fit, but needs a load balancer for HTTPS, which costs
  more than this instance.
