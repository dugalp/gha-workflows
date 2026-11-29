# Enterprise AWS Service Quota Governance & Pre-Apply Validation Plan

## 1. Executive Summary
This document outlines a two-layer strategy to prevent mid-deployment `terraform apply` failures across **525+ AWS accounts** (25 core accounts and 500+ workload member accounts) spanning **4 AWS Organizations** (`AU-infradev`, `AU-main`, `NZ-infradev`, `NZ-main`) and **4,000+ CI/CD pipelines**. 

Because container platforms (EKS, GKE, ROSA) are managed externally, this plan focuses on **centralized hub-and-spoke networking (RAM-shared VPCs)**, **shared infrastructure**, and **workload compute/IAM limits**.

---

## 2. Target Architecture: Two-Layer Defense

Relying solely on AWS Service Quotas Automatic Management is insufficient for Terraform pipelines due to its reactive nature (triggers only *after* crossing 80%/95% utilization), up to 1-hour notification lag, and inability to auto-adjust hard or non-adjustable networking limits.

| Layer | Mechanism | Scope | Purpose |
| :--- | :--- | :--- | :--- |
| **Layer 1: Background Safety Net** | AWS Service Quotas Automatic Management (`NotifyAndAutoAdjust`) | All 525+ accounts across AU & NZ regions (`ap-southeast-2`, `ap-southeast-4`, `ap-southeast-6`) | Automatically handles gradual, organic growth for adjustable quotas (e.g., EC2 vCPUs, KMS keys) without human intervention. |
| **Layer 2A: Core Shift-Left Gate** | Native Terraform `check` blocks inside central platform modules | 25 Core Accounts (Network, Security, Shared Services) | Real-time API validation during `terraform plan` for hard/non-adjustable VPC, NACL, Route Table, and RAM sharing quotas. |
| **Layer 2B: Workload Shift-Left Gate** | Central CI/CD `plan.json` evaluation via OPA / Conftest (`--warn`) | 500+ Workload Accounts (4,000 pipelines) | Zero-touch pre-apply warning checks against a central daily quota cache without modifying workload HCL repositories. |

---

## 3. Priority Quota Matrix (Non-Container Scope)

### A. Core Network Accounts (Hub: `b2b`, `ingress`, `egress`, `common`, `workload` VPCs)
These quotas govern shared infrastructure and frequently represent hard ceilings that AWS Automatic Management cannot auto-increase.

| Service | Quota Name | Default Limit | Hard Ceiling / Notes | Risk Level |
| :--- | :--- | :--- | :--- | :--- |
| **VPC (NACLs)** | Rules per Network ACL (inbound or outbound) | 20 per direction | **Hard max: 40** (impacts network performance; cannot be auto-adjusted). | **Critical** |
| **VPC (NACLs)** | Network ACLs per VPC | 200 | Adjustable up to support limits. | Low |
| **VPC (Routing)** | Routes per route table (non-propagated) | 50 (or 500 depending on region/tier) | **Hard max: 1,000** (impacts performance; evaluated separately for IPv4/IPv6). | **Critical** |
| **VPC (Routing)** | Propagated routes per route table (BGP/DX/VPN) | 100 | **Non-adjustable hard limit.** | **Critical** |
| **VPC (Subnets)** | Subnets per VPC | 200 | Adjustable, but tightly coupled to RAM sharing across 500+ accounts. | **High** |
| **VPC (Core)** | VPCs per Region | 5 | Tied directly to Internet Gateways per Region; adjustable. | Medium |
| **VPC (Endpoints)** | Interface VPC endpoints per VPC | 50 (or 200 resource endpoints) | Adjustable; critical for `common` shared service VPCs. | **High** |
| **VPC (Security)** | Inbound or outbound rules per Security Group | 60 | Multiplied by SGs per ENI **must not exceed 1,000 rules per ENI**. | **High** |
| **RAM** | Resource shares per Region | 100 (varies by account age) | Critical bottleneck when sharing subnets from core network accounts to 500+ member accounts. | **Critical** |
| **Transit Gateway** | Transit Gateway attachments per VPC | 5 | Adjustable; monitor in `b2b`, `ingress`, and `egress` VPCs. | Medium |

### B. Workload Member Accounts (Spokes)
Because VPCs and subnets are RAM-shared from core accounts, workload pipelines do not create VPCs or NACLs. Checks here focus on account-level compute, interface, and identity limits.

| Service | Quota Name | Default Limit | Hard Ceiling / Notes | Risk Level |
| :--- | :--- | :--- | :--- | :--- |
| **VPC (ENIs)** | Network interfaces (ENIs) per Region | 5,000 | Adjustable; burst EC2/ALB/Lambda scaling can exhaust regional ENIs. | **High** |
| **VPC (Security)** | Security groups per Region | 2,500 | Adjustable up to 10,000. | Medium |
| **VPC (Security)** | Security groups per network interface | 5 | Adjustable up to 16 (reduces max rules per SG to keep total ≤ 1,000). | **High** |
| **EC2** | Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) vCPUs | Varies by account | Often lower in new `ap-southeast-4` (Melbourne) / `ap-southeast-6` (Auckland) accounts. | **High** |
| **IAM** | Roles per account | 1,000 | **Global quota** (must be queried in `us-east-1`); max 5,000. | **High** |
| **KMS** | Customer managed keys per Region | 100,000 | Rarely hit, but KMS API request rate quotas (`GenerateDataKey`) can throttle burst workloads. | Low |

---

## 4. Implementation Roadmap

### Phase 1: Enable AWS Automatic Management Across All 4 Orgs (Week 1)
* **Action:** Execute an AWS Organizations automation script across `AU-infradev`, `AU-main`, `NZ-infradev`, and `NZ-main` to enroll all 525+ accounts in AWS Service Quotas Automatic Management (`NotifyAndAutoAdjust` mode).
* **Regions Covered:** `ap-southeast-2` (Sydney), `ap-southeast-4` (Melbourne), `ap-southeast-6` (Auckland), and `us-east-1` (for global IAM/CloudFront tracking).
* **Alert Routing:** Route Service Quota notifications via AWS User Notifications / EventBridge to the Central Platform Slack/Teams channel.

### Phase 2: Embed HCL `check` Blocks in Core Network Modules (Weeks 2–3)
* **Action:** Update internal Terraform modules used by the 25 core accounts (`terraform-aws-vpc`, `terraform-aws-nacl`, `terraform-aws-ram-share`, `terraform-aws-tgw`) to include non-blocking `check` blocks.
* **Thresholds:**
  * **Soft Warning (80%):** Emits a warning in `terraform plan` when NACL rules reach 16/20 (or 32/40), route table entries reach 80% of applied limit, or RAM shares reach 80%.
  * **Hard Ceiling Guardrail (95%):** Emits an urgent warning when approaching non-adjustable AWS hard limits (e.g., 38/40 NACL rules or 95/100 propagated BGP routes) so engineers refactor using Managed Prefix Lists or CIDR aggregation before `terraform apply`.

### Phase 3: Central Quota Cache & CI/CD `plan.json` Rego Checks (Weeks 3–5)
* **Action (Central Cache):** Deploy a lightweight scheduled job (Lambda/Step Functions) in the central platform tooling account that queries `service-quotas` and current resource counts across all 500+ workload accounts daily, writing a single JSON lookup map to a central S3 bucket.
* **Action (Pipeline Hook):** Inject a standard post-plan step into the shared CI/CD pipeline templates used by the 4,000 pipelines:
  1. `terraform show -json tfplan > plan.json`
  2. `conftest test plan.json --policy s3://platform-opa-policies/quotas --warn`
* **Behavior:** Compares planned `create` deltas (new EC2 instances, IAM roles, Security Groups, ENIs) against the target account's remaining quota headroom. Uses `--warn` so pipelines surface clear pre-apply alerts without blocking urgent deployments.

### Phase 4: Regional Baseline Standardization (Week 6)
* **Action:** Audit newly vended workload accounts in `ap-southeast-4` (Melbourne) and `ap-southeast-6` (Auckland) against `ap-southeast-2` (Sydney) baselines.
* **Action:** Incorporate automated `request-service-quota-increase` API calls into the Account Factory / Landing Zone vending pipeline so every new workload account starts with standardized production headroom for EC2 vCPUs, ENIs, and IAM roles.

---

## 5. Architectural Mitigations for Hard Network Quotas
When pre-apply checks flag hard limits in core network accounts, teams should apply the following standard patterns rather than requesting further increases:
* **NACL Rule Exhaustion (Max 40):** Consolidate contiguous subnet blocks into supernet CIDRs; move fine-grained port filtering from stateless NACLs to stateful Security Groups or AWS Network Firewall.
* **Route Table Exhaustion (Max 100 Propagated / 1,000 Static):** Enable route summarization at the Transit Gateway or Direct Connect Gateway level rather than propagating individual `/28` or `/27` workload subnet routes.
* **Security Group Rule Exhaustion (Max 1,000 per ENI):** Replace repeated IP CIDR blocks across Security Groups with **AWS Managed Prefix Lists** (a prefix list counts as a single rule slot up to its defined max entries).
