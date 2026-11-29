#!/usr/bin/env python3
"""Fail if a Terraform plan would push an AWS account past a service quota.

Usage: check_quotas.py plan.json --region ap-southeast-2
Exit codes: 0 = within quota, 1 = would exceed, 2 = could not verify.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter

import quota_requests
from routing_quotas import ROUTE_TYPES, Routing
from network_quotas import (NACL_TYPES, SG_TYPES, Network, config_references,
                            expressions_for, referenced)

# key: (service, quota code, text expected in the quota name)
QUOTAS = {
    "vpc": ("vpc", "L-F678F1CE", "VPCs per Region"),
    "igw": ("vpc", "L-A4707A72", "Internet gateways per Region"),
    "sg": ("vpc", "L-E79EC296", "security groups per Region"),
    "nat": ("vpc", "L-FE5A380F", "NAT gateways per Availability Zone"),
    "eip": ("ec2", "L-0263D0A3", "Elastic IP"),
    "vcpu": ("ec2", "L-1216C47A", "On-Demand Standard"),
    "alb": ("elasticloadbalancing", "L-53DA6B97", "Application Load Balancers"),
    "nlb": ("elasticloadbalancing", "L-69A177A2", "Network Load Balancers"),
    "rds": ("rds", "L-7B6409FD", "DB instances"),
    "subnet": ("vpc", "L-407747CB", "Subnets per VPC"),
    "nacl": ("vpc", "L-B4A6D682", "Network ACLs per VPC"),
    "nacl_rules": ("vpc", "L-2AEEBF1A", "Rules per network ACL"),
    "sg_rules": ("vpc", "L-0EA8095F", "rules per security group"),
    "routes": ("vpc", "L-93826ACB", "Routes per route table"),
}

SIMPLE_TYPES = {
    "aws_vpc": "vpc",
    "aws_default_vpc": None,  # adopts an existing VPC
    "aws_internet_gateway": "igw",
    "aws_security_group": "sg",
    "aws_eip": "eip",
    "aws_db_instance": "rds",
    "aws_rds_cluster_instance": "rds",
}

# These consume quota in ways this script does not model.
UNMODELLED = {
    "aws_autoscaling_group", "aws_eks_node_group", "aws_ec2_fleet",
    "aws_spot_fleet_request", "aws_default_vpc",
}


class CheckError(Exception):
    """The check could not be completed, so the pipeline must not pass."""


_responses = {}


def aws(region, *args):
    """Run a read-only AWS CLI call. Identical calls are made once per run."""
    key = (region, *args)
    if key not in _responses:
        cmd = ["aws", *args, "--region", region, "--output", "json"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise CheckError(f"{' '.join(cmd)}\n{result.stderr.strip()}")
        _responses[key] = result.stdout
    return json.loads(_responses[key])  # a fresh copy, so callers cannot alter the cache


def quota_limit(region, key):
    service, code, expected = QUOTAS[key]
    args = ["--service-code", service, "--quota-code", code]
    try:
        quota = aws(region, "service-quotas", "get-service-quota", *args)["Quota"]
    except CheckError as err:
        if "NoSuchResource" not in str(err):
            raise
        quota = aws(region, "service-quotas", "get-aws-default-service-quota", *args)["Quota"]
    if expected.lower() not in quota["QuotaName"].lower():
        raise CheckError(f"Quota {code} is '{quota['QuotaName']}', expected '{expected}'")
    return quota["Value"]


def is_standard(instance_type):
    family = re.match(r"[a-z]*", instance_type).group()
    excluded = ("inf", "trn", "dl", "hpc", "mac")
    return family[:1] in set("acdhimrtz") and not family.startswith(excluded)


def vcpus_for(region, types):
    types, found = sorted(types), {}
    for i in range(0, len(types), 100):
        data = aws(region, "ec2", "describe-instance-types",
                   "--instance-types", *types[i:i + 100])
        for t in data["InstanceTypes"]:
            found[t["InstanceType"]] = t["VCpuInfo"]["DefaultVCpus"]
    return found


def quota_key(rtype, values):
    """Quota that a single resource counts against, or None."""
    if rtype in ("aws_lb", "aws_alb"):
        kind = values.get("load_balancer_type") or "application"
        return {"application": "alb", "network": "nlb"}.get(kind)
    if rtype == "aws_eip" and values.get("public_ipv4_pool") not in (None, "", "amazon"):
        return None  # bring-your-own-IP does not count
    return SIMPLE_TYPES.get(rtype)


def is_spot(options):
    return any(o.get("market_type") == "spot" for o in options or [])


def planned_launch_template(rc, plan, refs):
    """`after` of the launch template in the plan that the instance points at, or None."""
    changes = {r["address"]: r for r in plan.get("resource_changes", [])
               if r.get("mode") == "managed"}
    for block in expressions_for(rc, refs).get("launch_template") or []:
        for field in ("id", "name"):
            for ref in block.get(field, {}).get("references", []):
                if not ref.startswith("aws_launch_template."):
                    continue
                matches = referenced(rc, ref, changes)
                if len(matches) == 1:
                    return changes[matches[0]]["change"].get("after") or {}
    return None


def launch_template_type(rc, plan, refs, region):
    """(instance type or None, spot?) from the instance's launch template."""
    planned = planned_launch_template(rc, plan, refs)
    if planned is not None:
        return planned.get("instance_type"), is_spot(planned.get("instance_market_options"))
    change = rc["change"]
    block = ((change.get("after") or {}).get("launch_template") or [{}])[0]
    hidden = (change.get("after_unknown") or {}).get("launch_template")
    hidden = hidden[0] if isinstance(hidden, list) and hidden and isinstance(hidden[0], dict) else {}
    if hidden.get("version") is True or not (block.get("id") or block.get("name")):
        return None, False
    which = (["--launch-template-id", block["id"]] if block.get("id")
             else ["--launch-template-name", block["name"]])
    found = aws(region, "ec2", "describe-launch-template-versions", *which,
                "--versions", block.get("version") or "$Default")["LaunchTemplateVersions"]
    data = found[0]["LaunchTemplateData"] if found else {}
    market = (data.get("InstanceMarketOptions") or {}).get("MarketType")
    return data.get("InstanceType"), market == "spot"


def analyse_plan(plan, default_region):
    """Return {region: demand} and a list of warnings.

    Only creations add demand. Standalone deletions are not credited, because
    Terraform may create new resources before it removes old ones. A
    delete-then-create replacement nets to zero; create_before_destroy does not.
    """
    regions, warnings = {}, []
    refs = config_references(plan)

    def bucket(region):
        return regions.setdefault(region, {
            "count": Counter(), "nat": [], "instances": [], "network": []})

    for rc in plan.get("resource_changes", []):
        if rc.get("mode") != "managed":
            continue
        rtype, change, address = rc["type"], rc["change"], rc["address"]
        actions = change["actions"]
        if actions in (["no-op"], ["read"], ["delete"], ["forget"]):
            continue
        if rtype in UNMODELLED:
            warnings.append(f"{address}: {rtype} is not checked")
        before = change.get("before") or {}
        after = change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        region = after.get("region") or default_region
        creating = "create" in actions
        if rtype in SG_TYPES | NACL_TYPES | ROUTE_TYPES | {"aws_subnet"}:
            bucket(region)["network"].append(rc)
        if rtype == "aws_vpc" and actions in (["create"], ["create", "delete"]):
            bucket(region)["count"]["sg"] += 1  # the VPC's default security group
        delete_first = actions == ["delete", "create"]

        if rtype == "aws_instance":
            if after.get("tenancy") == "host":
                continue
            new = after.get("instance_type")
            old = before.get("instance_type")
            spot = is_spot(after.get("instance_market_options"))
            if not new or unknown.get("instance_type") is True:
                if not (after.get("launch_template") or unknown.get("launch_template")):
                    raise CheckError(f"{address}: instance_type is not known at plan time")
                new, template_spot = launch_template_type(rc, plan, refs, region)
                spot = spot or template_spot
                if not new and not spot:
                    warnings.append(f"{address}: instance type from the launch template is not "
                                    "known at plan time, so its vCPUs are not checked")
                    continue
            if spot:
                continue
            # A replacement with create_before_destroy needs room for both.
            release = old if (delete_first or actions == ["update"]) else None
            if actions == ["update"] and old == new:
                continue
            bucket(region)["instances"].append((new, release))
            continue

        if rtype == "aws_nat_gateway":
            if after.get("availability_mode") == "regional":
                warnings.append(f"{address}: regional NAT gateway is not checked")
            elif creating:
                old = before.get("subnet_id") if delete_first else None
                bucket(region)["nat"].append((after.get("subnet_id"), old))
            continue

        if creating:
            key = quota_key(rtype, after)
            if key:
                bucket(region)["count"][key] += 1
            if delete_first:
                old_key = quota_key(rtype, before)
                if old_key:
                    bucket(region)["count"][old_key] -= 1
    return regions, warnings


def count_usage(region, key):
    if key == "vpc":
        return len(aws(region, "ec2", "describe-vpcs")["Vpcs"])
    if key == "igw":
        return len(aws(region, "ec2", "describe-internet-gateways")["InternetGateways"])
    if key == "sg":
        return len(aws(region, "ec2", "describe-security-groups")["SecurityGroups"])
    if key == "eip":
        addresses = aws(region, "ec2", "describe-addresses")["Addresses"]
        return sum(a.get("PublicIpv4Pool", "amazon") == "amazon" for a in addresses)
    if key in ("alb", "nlb"):
        kind = "application" if key == "alb" else "network"
        lbs = aws(region, "elbv2", "describe-load-balancers")["LoadBalancers"]
        return sum(lb["Type"] == kind for lb in lbs)
    if key == "rds":
        return len(aws(region, "rds", "describe-db-instances")["DBInstances"])
    raise CheckError(f"No usage counter for {key}")


def check_vcpu(region, instances):
    reservations = aws(region, "ec2", "describe-instances", "--filters",
                       "Name=instance-state-name,Values=pending,running")["Reservations"]
    running = [i["InstanceType"] for r in reservations for i in r["Instances"]
               if not i.get("InstanceLifecycle")
               and i.get("Placement", {}).get("Tenancy") != "host"
               and is_standard(i["InstanceType"])]
    wanted = {t for pair in instances for t in pair if t and is_standard(t)}
    if not wanted:
        return None
    sizes = vcpus_for(region, wanted | set(running))
    missing = (wanted | set(running)) - set(sizes)
    if missing:
        raise CheckError(f"Unknown instance types: {sorted(missing)}")
    added = sum((sizes[n] if is_standard(n) else 0) -
                (sizes[o] if o and is_standard(o) else 0) for n, o in instances)
    return sum(sizes[t] for t in running), added


def check_nat(region, nats):
    """Yield (az, used, added). Unresolvable subnets are assumed worst case."""
    gateways = aws(region, "ec2", "describe-nat-gateways", "--filter",
                   "Name=state,Values=pending,available,deleting")["NatGateways"]
    subnets = {s["SubnetId"]: s["AvailabilityZone"]
               for s in aws(region, "ec2", "describe-subnets")["Subnets"]}
    used = Counter(subnets[g["SubnetId"]] for g in gateways
                   if g.get("SubnetId") in subnets
                   and g.get("AvailabilityMode") != "regional")
    added, unresolved = Counter(), 0
    for new, old in nats:
        if new in subnets:
            added[subnets[new]] += 1
        else:
            unresolved += 1
        if old in subnets:
            added[subnets[old]] -= 1
    for az in sorted(added):
        if added[az] + unresolved > 0:
            yield az, used[az], added[az] + unresolved
    if unresolved:
        busiest = max((used[a] for a in used if a not in added), default=0)
        yield "unknown AZ (worst case)", busiest, unresolved


def evaluate(regions, plan, warnings, default_region):
    """Return rows of (region, quota, used, added, limit)."""
    rows = quota_requests.rows(plan, default_region, aws, CheckError, warnings)
    for region, demand in sorted(regions.items()):
        for key, added in sorted(demand["count"].items()):
            if added > 0:
                rows.append((region, QUOTAS[key][2], count_usage(region, key),
                             added, quota_limit(region, key)))
        if demand["instances"]:
            result = check_vcpu(region, demand["instances"])
            if result and result[1] > 0:
                rows.append((region, "Standard On-Demand vCPUs", *result,
                             quota_limit(region, "vcpu")))
        network = Network(plan, region, aws, quota_limit, CheckError)
        routing = Routing(plan, region, aws, quota_limit, CheckError, network.prefix_weight)
        for rc in demand["network"]:
            network.add(rc)
            routing.add(rc)
        rows += network.rows() + routing.rows()
        warnings += network.warnings + routing.warnings
        if demand["nat"]:
            limit = quota_limit(region, "nat")
            for az, used, added in check_nat(region, demand["nat"]):
                rows.append((region, f"NAT gateways in {az}", used, added, limit))
    return rows


def report(rows, warnings):
    lines = ["## AWS quota check", ""]
    if rows:
        lines += ["| Region | Quota | Used | Plan adds | Limit | Result |",
                  "|---|---|---|---|---|---|"]
        for region, name, used, added, limit in rows:
            result = "**EXCEEDED**" if used + added > limit else "ok"
            lines.append(f"| {region} | {name} | {used} | {added} | {limit:g} | {result} |")
    else:
        lines.append("The plan adds nothing that this check covers.")
    if warnings:
        lines += ["", "Not checked:", *[f"- {w}" for w in warnings]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_json")
    parser.add_argument("--region", required=True, help="default provider region")
    args = parser.parse_args(argv)
    try:
        with open(args.plan_json) as handle:
            plan = json.load(handle)
        if "format_version" not in plan or plan.get("errored"):
            raise CheckError("Not a complete `terraform show -json` plan")
        regions, warnings = analyse_plan(plan, args.region)
        rows = evaluate(regions, plan, warnings, args.region)
    except Exception as err:  # anything unexpected means "could not verify", not "over quota"
        print(f"::error::Quota check could not complete: {err!r}", file=sys.stderr)
        return 2
    text = report(rows, warnings)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as handle:
            handle.write(text)
    over = [r for r in rows if r[2] + r[3] > r[4]]
    for region, name, used, added, limit in over:
        print(f"::error::{region}: {name} would be {used + added}, limit {limit:g}")
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main())
