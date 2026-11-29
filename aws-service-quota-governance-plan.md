# Enterprise AWS Service Quota Governance & Pre-Apply Validation Plan

## 1. Executive Summary
This plan prevents mid-deployment `terraform apply` failures across **525+ AWS accounts**
(25 core, 500+ workload) in **4 AWS Organizations** (`AU-infradev`, `AU-main`, `NZ-infradev`,
`NZ-main`) and **4,000+ CI/CD pipelines**. Container platforms (EKS, GKE, ROSA) are managed
externally and out of scope. The focus is hub-and-spoke networking (RAM-shared VPCs), shared
infrastructure, and workload compute and IAM limits.

**Trigger incident.** An apply failed with `QuotaExceededException` because the account
already had too many open quota increase requests. Terraform's
`aws_servicequotas_service_quota` filed another request for *Network ACLs per VPC*, and
AWS rejected it. The limit that bit us was not a resource quota: it was the cap on
**open increase requests** (20 per account, **2 per account in an opt-in Region**, 1 per
quota). Melbourne (`ap-southeast-4`) and Auckland (`ap-southeast-6`) are both opt-in
Regions, so the 2-request cap applies there. This plan therefore governs increase requests
as a first-class quota (Section 4), alongside resource quotas.

**Operating model.** One engineer runs this end to end. Every phase must be automated,
low-maintenance, and alert to a single inbox. Nothing may depend on a team reviewing
dashboards. The phases are ordered by risk removed per hour of effort, not by layer.

---

## 2. Target Architecture: Two-Layer Defense

| Layer | Mechanism | Scope | Purpose | Enforcement |
| :--- | :--- | :--- | :--- | :--- |
| **Layer 1: Background safety net** | Service Quotas Automatic Management | All accounts; `ap-southeast-2`, `ap-southeast-4`, `ap-southeast-6`, `us-east-1` (global IAM) | Notifies at 80% and 95% usage; auto-adjusts organic growth on supported adjustable quotas | Notify only to start (Section 5, Phase 3) |
| **Layer 2A: Core gate** | `terraform-quota-check` reusable workflow (live AWS lookups) plus module `precondition`s | 25 core accounts (Network, Security, Shared Services) | Blocks plans that would exceed hard and non-adjustable network quotas or the open-request caps | **Fails the pipeline** |
| **Layer 2B: Workload gate** | Same checker against a central daily quota cache (no per-account API calls) | 500+ workload accounts, 4,000 pipelines | Pre-apply checks without changing workload HCL | Warn first, then fail (Section 6) |

**Why Automatic Management alone is not enough.** It reacts only after usage crosses 80%
or 95%. AWS says notifications typically arrive within an hour, and initial opt-in can take
up to 24 hours. Auto-adjust supports only a subset of adjustable quotas. Non-adjustable
quotas are monitored and notified, never raised. And auto-adjust works by **filing increase
requests**, which can compete with Terraform and vending for the same open-request caps
(Section 4).

**Why one checker instead of HCL `check` blocks and OPA/Conftest.** The pre-apply checker in
`dugalp/gha-workflows` already reads `plan.json` correctly: creates versus replacements,
values unknown at plan time, security group rules per direction and IP family, prefix-list
weights, launch templates, and resources inside `count`/`for_each` modules. It is tested
against real Terraform plans. Rewriting that logic in Rego would be a second implementation
to maintain, and a solo operator should run one. HCL `check` blocks are not used for
gating because they can only warn and see little of the planned change. Where a module
knows its own count, a `precondition` is simpler and does fail the plan (Phase 2).
The checker needs only Python 3 and the plan JSON, so it also runs in non-GitHub pipelines.

---

## 3. Priority Quota Matrix (Non-Container Scope)
Defaults come from AWS documentation as of 2026-11. **Verify** marks a value not yet
confirmed in AWS docs. **Checked** shows whether the pre-apply checker covers the quota today.

### A. Core Network Accounts (Hub: `b2b`, `ingress`, `egress`, `common`, `workload` VPCs)

| Service | Quota (code) | Default | Ceiling / notes | Risk | Checked |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **VPC (NACLs)** | Rules per network ACL (L-2AEEBF1A) | 20 per direction | Adjustable to **40 per direction**, no higher. More rules can hurt network performance. | **Critical** | Yes |
| **VPC (NACLs)** | Network ACLs per VPC (L-B4A6D682) | 200 | Adjustable. The quota in the trigger incident. | Low | Yes |
| **VPC (Routing)** | Routes per route table, non-propagated (L-93826ACB) | 500 | Adjustable to **1,000**. IPv4 and IPv6 are counted separately. | **Critical** | Yes |
| **VPC (Routing)** | Propagated routes per route table | 100 | **Not adjustable**; no quota code. | **Critical** | Estimated (new VPN gateway propagation only) |
| **VPC (Subnets)** | Subnets per VPC (L-407747CB) | 200 | Adjustable. Tightly coupled to RAM sharing across 500+ accounts. | **High** | Yes |
| **VPC (Core)** | VPCs per Region (L-F678F1CE) | 5 | Adjustable. Internet gateways per Region move with it. | Medium | Yes |
| **VPC (Endpoints)** | Interface endpoints per VPC | 50 (**verify**) | Adjustable (**verify**). Critical for the `common` shared-services VPC. | **High** | No |
| **VPC (Security)** | Inbound or outbound rules per security group (L-0EA8095F) | 60 | Rules per group × groups per network interface **cannot exceed 1,000**. | **High** | Yes |
| **RAM** | Resource shares per Region | **Verify** | Bottleneck when sharing subnets from core network accounts to 500+ members. | **Critical** | No |
| **Transit Gateway** | Transit gateways per VPC | 5 | **Not adjustable.** A transit gateway can have only one attachment to a given VPC. | Medium | Yes |
| **Transit Gateway** | Attachments per transit gateway | 5,000 | Adjustable. | Low | No |

### B. Workload Member Accounts (Spokes)
VPCs and subnets are RAM-shared from core accounts, so workload pipelines rarely create
VPCs, subnets or NACLs. Checks here focus on account-level compute, interface and identity
limits.

| Service | Quota (code) | Default | Ceiling / notes | Risk | Checked |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **VPC (ENIs)** | Network interfaces per Region (L-DF5E4CA3) | 5,000 | Adjustable; enforced per Availability Zone. EC2, ALB and Lambda bursts can exhaust it. | **High** | No |
| **VPC (Security)** | VPC security groups per Region (L-E79EC296) | 2,500 | Adjustable. | Medium | Yes |
| **VPC (Security)** | Security groups per network interface (L-2AFB9258) | 5 | Adjustable to 16. Raising it lowers the rules allowed per group (1,000 rule cap). | **High** | No |
| **EC2** | Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, in vCPUs (L-1216C47A) | Varies by account | Often lower in new Melbourne and Auckland accounts. | **High** | Yes (`aws_instance`, including launch templates) |
| **IAM** | Roles per account | 1,000 | Global quota, managed in Service Quotas in `us-east-1`. Adjustable to **10,000**; requests up to the maximum are approved automatically. | **High** | No |
| **KMS** | Customer managed keys per Region | 100,000 (**verify**) | Rarely hit. KMS API request-rate quotas (e.g. `GenerateDataKey`) can throttle bursty workloads. | Low | No |

### C. Quota Increase Requests (all accounts)
These caps are fixed and not visible in Service Quotas.

| Cap | Limit | Notes | Checked |
| :--- | :--- | :--- | :--- |
| Active requests per account (Global) | 20 | Assumed to span all Regions combined (**verify with AWS Support**). | Yes |
| Active requests per account per opt-in Region | 2 | Applies in Melbourne and Auckland. | Yes |
| Active requests per quota | 1 | A second Terraform *create* fails the apply; an *update* only warns and requests nothing. | Yes |

---

## 4. Quota Increase Request Governance
Four things file increase requests: Terraform (`aws_servicequotas_service_quota`),
Automatic Management auto-adjust, the account vending pipeline, and people in the console.
They all draw on the same open-request caps, so they need one owner and one budget.

1. **One path for requests.** Workload pipelines do not file increase requests. The
   checker flags `aws_servicequotas_service_quota` in workload repos, and an SCP denies
   `servicequotas:RequestServiceQuotaIncrease` to every principal except the platform
   request role and the vending role. **Verify** before enforcing that the SCP does not
   block Automatic Management's own requests, or exempt the principal it uses.
2. **A per-account budget.** Automated sources may hold at most **15 of the 20** global
   slots, keeping 5 for urgent manual requests. In opt-in Regions they may hold at most
   **1 of the 2**.
3. **Sequential requests in opt-in Regions.** The vending pipeline files Melbourne and
   Auckland requests one at a time, in priority order (vCPUs, then network interfaces,
   then IAM roles). It files the next only after the previous one closes.
4. **Prefer requests AWS approves automatically.** Request values within the
   auto-approval range (for example, IAM roles up to the maximum). Each request that turns
   into a support case (`CASE_OPENED`) needs manual follow-up and can hold a slot for days.
5. **Monitoring.** The daily cache job (Phase 4) records open requests per account and
   Region. It alerts when an account holds 15 or more globally, when an opt-in Region is
   full, or when a `CASE_OPENED` request is more than 5 days old.
6. **Pre-apply check.** The checker already fails a plan that would exceed any of the three
   caps (Section 3C).

---

## 5. Implementation Roadmap (Solo Operator)
Effort is in focused days. Each phase is useful on its own if the next one slips.

### Phase 1: Stop the Repeat Failure (≈2 days) — status: workflow and checker built; rollout, resource move and AWS Support questions not started
* Run the `terraform-quota-check` reusable workflow, pinned to a commit hash, as a required
  check on the core-account Terraform repos. It uses live AWS lookups and fails the pipeline.
* Add the checker IAM policy (`iam/quota-check-policy.json`) to each core plan role.
* Move any `aws_servicequotas_service_quota` resources out of shared modules into a single
  platform-owned root module, so increase requests come from one place.
* Ask AWS Support to confirm: (a) whether the 20-request cap spans all Regions, (b) which
  statuses count as "active", and (c) whether Automatic Management requests count toward
  the caps.

### Phase 2: Hard-Ceiling Guardrails in Core Modules (≈3 days)
* Add `precondition` blocks to the internal modules (`terraform-aws-vpc`,
  `terraform-aws-nacl`, `terraform-aws-ram-share`, `terraform-aws-tgw`) wherever the module
  knows the count itself. Examples: NACL rules per direction ≤ 40; static routes per route
  table ≤ the applied limit. These fail at plan time without any API call.
* Extend the checker to routes per route table, propagated routes (fixed at 100) and
  transit gateways per VPC (fixed at 5) — **done**. Still to add: interface endpoints and
  RAM resource shares, once their defaults are confirmed (Section 8).
* Add a warning band to the checker: warn at **80%** of a limit and fail above 100%. For
  non-adjustable limits, also warn at **95%**, so engineers refactor (Section 7) before
  they hit the wall.

### Phase 3: Automatic Management, Notify Only (≈2 days)
* There is no documented Organizations-wide switch. Enable it per account with
  `aws service-quotas start-auto-management --opt-in-level ACCOUNT --opt-in-type NotifyOnly`,
  run by a script that assumes a role in each account across the 4 Organizations, in
  `ap-southeast-2`, `ap-southeast-4`, `ap-southeast-6` and `us-east-1`. Re-run it from
  account vending for new accounts.
* Route notifications through AWS User Notifications or EventBridge to one channel, with
  one digest per day per account instead of one alert per quota.
* **Switch to auto-adjust only after** AWS Support answers Phase 1 (c). If its requests
  count toward the caps, enable auto-adjust on core accounts only, or exclude the Regions
  and quotas where requests are already governed.

### Phase 4: Central Quota Cache and Workload Rollout (≈5 days)
* **Cache job.** A scheduled Lambda (or Step Functions) in the platform tooling account
  assumes a read-only role in each workload account. Once a day, it writes one JSON file to
  S3 holding quota values, current usage for the checked quotas, and open increase
  requests, per account and Region. Each account is read within the Service Quotas rate
  limits; a slow nightly run is fine.
* **Checker cache mode.** Add `--usage-cache <file>`, so workload pipelines read the cache
  instead of calling AWS. If the cache is more than 36 hours old, the check reports
  "could not verify" rather than passing on stale data.
* **Pipeline hook.** Add one post-plan step to the shared pipeline templates:
  1. `terraform show -json tfplan > plan.json`
  2. `python3 check_quotas.py plan.json --region <region> --usage-cache quota-cache.json --warn-only`
* Add the workload quotas from Section 3B: network interfaces per Region, security groups
  per network interface, and IAM roles (read from `us-east-1`).

### Phase 5: Regional Baseline for New Accounts (≈3 days)
* Compare new Melbourne and Auckland accounts with the Sydney baseline using the cache data.
* Add increase requests to the vending pipeline under the Section 4 rules: sequential in
  opt-in Regions, within auto-approval ranges, and within the automated-request budget.

---

## 6. Enforcement Policy

| Situation | Core accounts | Workload accounts |
| :--- | :--- | :--- |
| Plan would exceed a limit | **Fail** | Warn for 4 weeks, then **fail** if false failures stay below 1% of runs |
| Plan would exceed an open-request cap | **Fail** | **Fail** (workloads should not file requests at all) |
| Usage after the plan ≥ 80% of a limit | Warn | Warn |
| ≥ 95% of a non-adjustable limit | Warn and open a refactor ticket | Warn |
| Could not verify (missing permissions, stale cache, unknown values) | **Fail** | Warn |
| Urgent deployment | Break-glass: re-run with a documented override label; logged and reviewed weekly | Not needed while warn-only |

Warnings alone do not prevent failed applies at 4,000 pipelines: people stop reading them.
Warn-only is a burn-in period for workloads, not the end state.

---

## 7. Architectural Mitigations for Hard Network Quotas
When a check flags a hard limit in a core network account, use these patterns rather than
requesting further increases:
* **NACL rule exhaustion (max 40 per direction):** Consolidate contiguous subnet blocks into
  supernet CIDRs. Move fine-grained port filtering from stateless NACLs to stateful security
  groups or AWS Network Firewall.
* **Route table exhaustion (100 propagated, not adjustable; 1,000 static max):** Summarize
  routes at the Transit Gateway or Direct Connect gateway instead of propagating individual
  `/28` or `/27` workload subnet routes.
* **Security group rule exhaustion (1,000 per network interface):** Replace CIDR blocks
  repeated across groups with managed prefix lists. A prefix list reference counts as its
  maximum number of entries, not as one rule, so size prefix lists tightly.

---

## 8. Open Questions and Verification
| Item | Why it matters | How to resolve |
| :--- | :--- | :--- |
| Does the 20-request cap span all Regions? | Sets the request budget | AWS Support |
| Which request statuses count as "active"? | The checker counts `PENDING` and `CASE_OPENED` | AWS Support |
| Do Automatic Management requests count toward the caps, and are they subject to SCPs? | Decides auto-adjust scope and the SCP design | AWS Support, then test in one infradev account |
| RAM resource-share quotas | Core sharing bottleneck; default unknown | AWS RAM quota docs or Service Quotas console |
| Interface endpoints per VPC; KMS keys per Region | Defaults not yet confirmed | AWS PrivateLink and KMS quota docs |

## 9. References
* Service Quotas limits on increase requests: https://docs.aws.amazon.com/servicequotas/latest/userguide/reference_limits.html
* Automatic Management: https://docs.aws.amazon.com/servicequotas/latest/userguide/automatic-management.html and the FAQ at https://docs.aws.amazon.com/servicequotas/latest/userguide/automatic-management-faq.html
* Opt-in Regions: https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html
* Amazon VPC quotas: https://docs.aws.amazon.com/vpc/latest/userguide/amazon-vpc-limits.html
* Transit Gateway quotas: https://docs.aws.amazon.com/vpc/latest/tgw/transit-gateway-quotas.html
* IAM quotas: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html
* Pre-apply checker: https://github.com/dugalp/gha-workflows
