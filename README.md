# Terraform quota gate

A reusable GitHub Actions workflow that runs a speculative `terraform plan` on each pull
request and fails if it would exceed an AWS quota.

## Setup
1. Create an OIDC role for pull requests with read access for `plan` (and state), plus
   `iam/quota-check-policy.json`. Save its ARN as the repo variable `AWS_PLAN_ROLE_ARN`.
2. Add a workflow like this to the repo that holds your Terraform:
   ```yaml
   name: quota-check
   on:
     pull_request:  # no path filter, so it is safe to make this a required check
   jobs:
     quota-check:
       uses: dugalp/gha-workflows/.github/workflows/terraform-quota-check.yml@<commit>
       permissions:
         contents: read
         id-token: write
       with:
         aws-region: ap-southeast-2
         aws-role-arn: ${{ vars.AWS_PLAN_ROLE_ARN }}
         working-directory: terraform
         checker-ref: <commit>                        # same commit as in `uses:`
         # init-args: -backend-config=env/dev.hcl
         # plan-args: -var-file=env/dev.tfvars
   ```
   Use a full commit hash for both `<commit>`s, so a change here cannot alter your gate
   until you update it. `terraform-version` defaults to 1.17.2.
3. Make `quota-check / speculative-plan` a required status check.

## Next steps: rolling out the current version
1. **Pin callers to the current checker:** use
   `85213e3794c2ce33f4ec2aaa7347d2d4436deaec` in both `uses:` and `checker-ref`. Later
   documentation-only commits don't change behaviour, so this hash stays valid until the
   checker itself changes.
2. **Update each plan role** to the current `iam/quota-check-policy.json`. If a role was
   created from the first version of the policy, these actions are new:
   - `servicequotas:ListRequestedServiceQuotaChangeHistory` and `ec2:DescribeRegions`:
     open quota increase requests
   - `ec2:DescribeLaunchTemplateVersions`: instances launched from a template
   - `ec2:DescribeRouteTables`: routes per route table and propagated routes
   - `ec2:DescribeTransitGatewayVpcAttachments`: transit gateways per VPC

   A missing action makes the check fail with "could not verify" (exit 2) on any plan
   that needs it.
3. **Start with the core-account repos.** That's Phase 1 of
   `aws-service-quota-governance-plan.md`, which also lists the remaining work.

Tests: `python3 -m unittest discover tests`

`tests/test_offline_plan.py` runs a real `terraform plan` of `tests/fixtures/terraform`
(dummy keys, no AWS access) and checks it against a fake `aws` CLI in `tests/fake-bin`.
It is skipped when Terraform is not installed; the `quota-check-tests` workflow always runs it.
Set `FAKE_AWS_SCENARIO` to `ok`, `over` or `denied` to try the fake CLI by hand.

## Exit codes
0 within quota, 1 would exceed, 2 could not verify (also fails the job). Any unexpected
error is reported as 2.

## Covered
VPCs, internet gateways, security groups, NAT gateways per AZ, Elastic IPs,
Standard On-Demand vCPUs (`aws_instance` only, including its launch template), ALBs, NLBs, RDS DB instances,
subnets per VPC, network ACLs per VPC, rules per network ACL (per direction),
rules per security group (per direction, IPv4 and IPv6 separately, prefix lists weighted),
routes per route table (IPv4 and IPv6 separately), propagated routes per route table
(estimated), and transit gateways per VPC.

### Quota increase requests
`aws_servicequotas_service_quota` opens an increase request when its value is above the
current quota. AWS rejects the apply with `QuotaExceededException` when too many are open:
20 per account across all Regions, 2 per opt-in Region and 1 per quota. These caps are fixed,
so they are built into `scripts/quota_requests.py` rather than read from Service Quotas.
- **Needs AWS Support verification:** that the 20-request cap counts requests across all
  Regions together is our reading of "per account (Global)" in the AWS docs, and so is the
  meaning of "active" below.
- Open means `PENDING` or `CASE_OPENED`.
- Creating the resource while a request for the same quota is open fails the apply, so
  the check fails. Updating it only gets a provider warning and requests nothing, so the
  check lists it under "Not checked" and does not count it.
- Every enabled Region's request history is read in parallel, but only when the plan
  would open a request.
- A value unknown at plan time is assumed to open a request.

### Instances and launch templates
When an `aws_instance` takes its type from a launch template, the type is read from the
template in the plan if the instance references it, otherwise from AWS by template ID or
name and version. A spot market setting in either place means it is not counted. If the
type is still unknown at plan time, the instance is listed under "Not checked".

### Network checks
- All subnets and ACLs in not-yet-created VPCs are pooled as if they shared one new VPC.
- A standalone rule on a new group that cannot be traced to it (for example, an ID passed
  between modules, or `for_each` groups) is pooled as one "unresolved" group. This can
  cause false failures.
- Unknown rule values are assumed to be one entry and listed under "Not checked".
- Not checked: security groups per network interface.

### Route tables and Transit Gateway
- Routes per route table counts `aws_route`, inline `route` blocks, gateway endpoint routes
  (`aws_vpc_endpoint` of type Gateway and its route table associations). A prefix-list route
  counts as the list's maximum entries. The local route is counted, so a new table starts at 1.
  Routes to tables that cannot be traced are pooled as one "unresolved" table.
- Propagated routes (100, not adjustable) arrive over BGP, so the plan cannot show them.
  When the plan turns on propagation from a VPN gateway, the check assumes it will bring as
  many routes as it already propagates into any other table. A gateway that propagates
  nowhere yet is listed under "Not checked".
- Transit gateways per VPC (5, not adjustable) counts live attachments in AWS, and also
  fails a second attachment of the same transit gateway to one VPC.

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
Keep the role read-only, and protect the workflow and script with CODEOWNERS. Actions are pinned to commit hashes; the test fixture pins the
AWS provider in `tests/fixtures/terraform/.terraform.lock.hcl`.
Fork pull requests cannot obtain the OIDC token, so the check fails for them.
