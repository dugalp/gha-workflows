# Terraform quota gate

Runs a speculative `terraform plan` on each pull request and fails if it would exceed an AWS quota.

## Setup
1. Copy these folders into your repo root.
2. In the workflow, set `AWS_REGION` and `TF_DIR`; add any backend config or var files.
3. Create an OIDC role for pull requests with read access for `plan` (and state), plus
   `iam/quota-check-policy.json`. Save its ARN as the repo variable `AWS_PLAN_ROLE_ARN`.
4. Make `speculative-plan` a required status check.

Tests: `python3 -m unittest discover tests`

`tests/test_offline_plan.py` runs a real `terraform plan` of `tests/fixtures/terraform`
(dummy keys, no AWS access) and checks it against a fake `aws` CLI in `tests/fake-bin`.
It is skipped when Terraform is not installed; the `quota-check-tests` workflow always runs it.
Set `FAKE_AWS_SCENARIO` to `ok`, `over` or `denied` to try the fake CLI by hand.

## Exit codes
0 within quota, 1 would exceed, 2 could not verify (also fails the job).

## Covered
VPCs, internet gateways, security groups, NAT gateways per AZ, Elastic IPs,
Standard On-Demand vCPUs (`aws_instance` only), ALBs, NLBs, RDS DB instances,
subnets per VPC, network ACLs per VPC, rules per network ACL (per direction) and
rules per security group (per direction, IPv4 and IPv6 separately, prefix lists weighted).

### Quota increase requests
`aws_servicequotas_service_quota` opens an increase request when its value is above the
current quota. AWS rejects the apply with `QuotaExceededException` when too many are open:
20 per account across all Regions, 2 per opt-in Region and 1 per quota. These caps are fixed,
so they are built into `scripts/quota_requests.py` rather than read from Service Quotas.
- Open means `PENDING` or `CASE_OPENED`. AWS does not define "active", so this is an inference.
- Every enabled Region's request history is read, one call per Region, but only when the
  plan would open a request.
- A value unknown at plan time is assumed to open a request.

### Network checks
- All subnets and ACLs in not-yet-created VPCs are pooled as if they shared one new VPC.
- A standalone rule on a new group that cannot be traced to it (for example, an ID passed
  between modules, or `for_each` groups) is pooled as one "unresolved" group. This can
  cause false failures.
- Unknown rule values are assumed to be one entry and listed under "Not checked".
- Not checked: security groups per network interface, route tables and routes.

## Limits
- Anything else is not checked. Add it in `QUOTAS`, `SIMPLE_TYPES` and `count_usage`.
- Auto Scaling groups, EKS node groups and fleets are listed as "Not checked", not counted.
- Resources created implicitly (EKS, load balancer controllers, etc.) are not in the plan.
- Per-resource `region` (AWS provider v6) is honoured. Provider aliases that set another
  region or account without it are checked against the default region and account.
- Deletions are not credited, except delete-then-create replacements.
- A NAT gateway in a not-yet-created subnet is assumed to land in the busiest AZ.
- Quotas can be consumed between plan and apply. Re-run this before apply if that matters.

## Security
`plan` executes providers and data sources from the PR with the role's credentials.
Keep the role read-only, and protect the workflow and script with CODEOWNERS.
Fork pull requests cannot obtain the OIDC token, so the check fails for them.
