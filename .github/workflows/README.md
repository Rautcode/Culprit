# CI

`ci.yml` (build step 10, SPEC_VERSION.md):

- **pipeline-eval** — the regression suite doubles as the golden-set
  evaluation: every harness scenario is ground-truthed, and the suite gates
  precision@1 = 100% plus rule hits, confidence floors, evidence citations,
  decoy ordering, and the LLM guardrail contract. Also fails if
  `apps/web/lib/incidents.json` drifts from what the current pipeline
  actually produces.
- **web-build** — production build of the Next.js app (all incident pages
  prerendered).

- **deploy-verify** — build step 9's proof: container image build, kind
  cluster, `helm install --wait` of `infra/helm/culprit-platform`, then an
  HTTP check through the Service. EKS/ArgoCD use the same chart + the
  Application manifest in `infra/k8s/argocd/`, pending AWS access.

  The same job runs `infra/ec2/drills.sh`: the EC2 server's real deploy script
  and Nginx config through 502s, bad deploys and rollback.

`deploy.yml` releases the web app to EC2 after CI passes on `main`; inert until
`AWS_ROLE_ARN` is set (infra/terraform/environments/ec2/README.md).

Not here yet, deliberately: per-service path filtering (arrives with the
Phase 2 service split).
