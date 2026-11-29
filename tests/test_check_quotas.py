import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import check_quotas as cq


def rc(rtype, actions=("create",), before=None, after=None):
    return {"mode": "managed", "type": rtype, "address": f"{rtype}.x",
            "change": {"actions": list(actions), "before": before,
                       "after": after or {}, "after_unknown": {}}}


def fake_aws(vpcs=4, error=None, template=None):
    names = {code: name for _, code, name in cq.QUOTAS.values()}
    limits = {"L-F678F1CE": 5, "L-1216C47A": 8, "L-FE5A380F": 1}

    def call(region, service, op, *args):
        if error:
            raise cq.CheckError(error)
        if service == "service-quotas":
            code = args[args.index("--quota-code") + 1]
            return {"Quota": {"QuotaName": names[code], "Value": limits.get(code, 100.0)}}
        return {
            "describe-vpcs": {"Vpcs": [{}] * vpcs},
            "describe-security-groups": {"SecurityGroups": []},
            "describe-instances": {"Reservations": [
                {"Instances": [{"InstanceType": "m5.xlarge"}]}]},
            "describe-instance-types": {"InstanceTypes": [
                {"InstanceType": t, "VCpuInfo": {"DefaultVCpus": n}}
                for t, n in (("m5.xlarge", 4), ("m5.2xlarge", 8))]},
            "describe-nat-gateways": {"NatGateways": [{"SubnetId": "subnet-a"}]},
            "describe-subnets": {"Subnets": [
                {"SubnetId": "subnet-a", "AvailabilityZone": "az-a"}]},
            "describe-launch-template-versions": {"LaunchTemplateVersions": [
                {"LaunchTemplateData": template or {}}]},
        }[op]
    return call


def from_template(block, unknown_block=None):
    """An aws_instance whose type comes from a launch template."""
    change = rc("aws_instance", after={"launch_template": [block]})
    change["change"]["after_unknown"] = {"instance_type": True,
                                         "launch_template": [unknown_block or {}]}
    return change


class QuotaTests(unittest.TestCase):
    def run_check(self, changes, config=None, **kwargs):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"format_version": "1.2", "resource_changes": changes,
                       "configuration": config or {}}, f)
            f.flush()
            with mock.patch.object(cq, "aws", fake_aws(**kwargs)):
                return cq.main([f.name, "--region", "ap-southeast-2"])

    def test_exactly_at_limit_passes(self):
        self.assertEqual(self.run_check([rc("aws_vpc")]), 0)

    def test_over_limit_fails(self):
        self.assertEqual(self.run_check([rc("aws_vpc"), rc("aws_vpc")]), 1)

    def test_replacement(self):
        self.assertEqual(self.run_check([rc("aws_vpc", ("delete", "create"))], vpcs=5), 0)
        self.assertEqual(self.run_check([rc("aws_vpc", ("create", "delete"))], vpcs=5), 1)

    def test_vcpu(self):
        big = {"instance_type": "m5.2xlarge"}
        small = {"instance_type": "m5.xlarge"}
        self.assertEqual(self.run_check([rc("aws_instance", after=small)]), 0)
        self.assertEqual(self.run_check([rc("aws_instance", after=big)]), 1)
        self.assertEqual(self.run_check(
            [rc("aws_instance", ("update",), small, big)]), 0)

    def test_nat_known_and_unknown_subnet(self):
        self.assertEqual(self.run_check(
            [rc("aws_nat_gateway", after={"subnet_id": "subnet-a"})]), 1)
        self.assertEqual(self.run_check([rc("aws_nat_gateway")]), 1)

    def test_fails_closed(self):
        self.assertEqual(self.run_check([rc("aws_vpc")], error="AccessDenied"), 2)
        self.assertEqual(self.run_check([rc("aws_instance")]), 2)

    def test_unexpected_error_is_could_not_verify(self):
        broken = rc("aws_vpc")
        broken["change"]["after"] = ["not", "an", "object"]  # AttributeError inside the check
        self.assertEqual(self.run_check([broken]), 2)

    def test_existing_launch_template(self):
        instance = from_template({"id": "lt-1", "version": "$Default"})
        self.assertEqual(self.run_check([instance], template={"InstanceType": "m5.xlarge"}), 0)
        self.assertEqual(self.run_check([instance], template={"InstanceType": "m5.2xlarge"}), 1)
        spot = {"InstanceType": "m5.2xlarge", "InstanceMarketOptions": {"MarketType": "spot"}}
        self.assertEqual(self.run_check([instance], template=spot), 0)

    def test_launch_template_in_plan(self):
        template = rc("aws_launch_template", after={"instance_type": "m5.2xlarge"})
        template["address"] = "aws_launch_template.app"
        instance = from_template({"version": "$Latest"}, {"id": True})
        config = {"root_module": {"resources": [{
            "address": "aws_instance.x",
            "expressions": {"launch_template": [{"id": {"references": [
                "aws_launch_template.app.id", "aws_launch_template.app"]}}]}}]}}
        self.assertEqual(self.run_check([template, instance], config=config), 1)
        template["change"]["after"]["instance_type"] = "m5.xlarge"
        self.assertEqual(self.run_check([template, instance], config=config), 0)

    def test_launch_template_inside_module_instances(self):
        # Each copy of the module uses its own template: m5.xlarge in [0], m5.2xlarge in [1].
        changes = []
        for i, itype in ((0, "m5.xlarge"), (1, "m5.2xlarge")):
            module = f"module.m[{i}]"
            template = rc("aws_launch_template", after={"instance_type": itype})
            template.update(address=f"{module}.aws_launch_template.t", module_address=module)
            instance = from_template({"version": "$Latest"}, {"id": True})
            instance.update(address=f"{module}.aws_instance.x", module_address=module)
            changes += [template, instance]
        config = {"root_module": {"module_calls": {"m": {"module": {"resources": [{
            "address": "aws_instance.x",
            "expressions": {"launch_template": [{"id": {"references": [
                "aws_launch_template.t.id", "aws_launch_template.t"]}}]}}]}}}}}
        self.assertEqual(self.run_check(changes[:2], config=config), 0)  # 4 + 4 of 8
        self.assertEqual(self.run_check(changes, config=config), 1)      # 4 + 4 + 8 of 8

    def test_launch_template_type_unknown_is_skipped(self):
        # Template id unknown and not traceable to the plan: warn, do not fail.
        instance = from_template({"version": "$Latest"}, {"id": True})
        self.assertEqual(self.run_check([instance]), 0)


class NetworkTests(unittest.TestCase):
    def run_check(self, changes, live=0, prefix=None, config=None):
        base = fake_aws()
        limits = {"L-407747CB": 3, "L-B4A6D682": 3, "L-2AEEBF1A": 2, "L-0EA8095F": 60}
        names = {code: name for _, code, name in cq.QUOTAS.values()}

        def call(region, service, op, *args):
            if service == "service-quotas":
                code = args[args.index("--quota-code") + 1]
                return {"Quota": {"QuotaName": names[code], "Value": limits.get(code, 100)}}
            if op == "describe-subnets":
                return {"Subnets": [{"SubnetId": "s", "AvailabilityZone": "a"}] * live}
            if op == "describe-security-group-rules":
                return {"SecurityGroupRules": [{"IsEgress": False, "CidrIpv4": "x"}] * live}
            if op == "describe-network-acls":
                return {"NetworkAcls": [{"Entries": [
                    {"Egress": False, "RuleNumber": n} for n in [*range(live), 32767]]}]}
            if op == "describe-managed-prefix-lists":
                return {"PrefixLists": [prefix]}
            return base(region, service, op, *args)

        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"format_version": "1.2", "resource_changes": changes,
                       "configuration": config or {}}, f)
            f.flush()
            with mock.patch.object(cq, "aws", call):
                return cq.main([f.name, "--region", "ap-southeast-2"])

    def test_subnets_per_vpc(self):
        subnet = rc("aws_subnet", after={"vpc_id": "vpc-1"})
        self.assertEqual(self.run_check([subnet], live=2), 0)
        self.assertEqual(self.run_check([subnet, subnet], live=2), 1)
        self.assertEqual(self.run_check([rc("aws_subnet")] * 4), 1)

    def test_nacl_rules_ignore_default_deny(self):
        rule = rc("aws_network_acl_rule", after={"network_acl_id": "acl-1", "egress": False})
        self.assertEqual(self.run_check([rule], live=1), 0)
        self.assertEqual(self.run_check([rule], live=2), 1)

    def test_sg_standalone_on_existing_group(self):
        rule = rc("aws_vpc_security_group_ingress_rule",
                  after={"security_group_id": "sg-1", "cidr_ipv4": "10.0.0.0/8"})
        self.assertEqual(self.run_check([rule], live=59), 0)
        self.assertEqual(self.run_check([rule], live=60), 1)

    def test_sg_inline(self):
        def group(n):
            return rc("aws_security_group", after={"egress": [], "ingress": [
                {"cidr_blocks": [f"10.0.{i}.0/24" for i in range(n)]}]})
        self.assertEqual(self.run_check([group(60)]), 0)
        self.assertEqual(self.run_check([group(61)]), 1)

    def test_cloudfront_prefix_list_weight(self):
        prefix = {"OwnerId": "AWS", "AddressFamily": "IPv4",
                  "PrefixListName": "com.amazonaws.global.cloudfront.origin-facing"}
        rule = rc("aws_vpc_security_group_ingress_rule",
                  after={"security_group_id": "sg-1", "prefix_list_id": "pl-1"})
        self.assertEqual(self.run_check([rule], live=0, prefix=prefix), 0)
        self.assertEqual(self.run_check([rule, rule], live=0, prefix=prefix), 1)

    def test_new_group_resolved_from_configuration(self):
        changes, resources = [], []
        for name in ("a", "b"):
            group = rc("aws_security_group")
            group["address"] = f"aws_security_group.{name}"
            group["change"]["after_unknown"] = {"ingress": True, "egress": True}
            changes.append(group)
            for i in range(40):
                address = f"aws_vpc_security_group_ingress_rule.{name}{i}"
                rule = rc("aws_vpc_security_group_ingress_rule", after={"cidr_ipv4": "x"})
                rule["address"] = address
                changes.append(rule)
                resources.append({"address": address, "expressions": {"security_group_id": {
                    "references": [f"aws_security_group.{name}.id", f"aws_security_group.{name}"]}}})
        config = {"root_module": {"resources": resources}}
        self.assertEqual(self.run_check(changes, config=config), 0)  # 40 each
        self.assertEqual(self.run_check(changes), 1)                 # 80 pooled

    def test_rules_resolved_inside_module_instances(self):
        # module.m[0] and module.m[1] each have a group with 40 rules (count = 40).
        changes = []
        for i in (0, 1):
            module = f"module.m[{i}]"
            group = rc("aws_security_group")
            group.update(address=f"{module}.aws_security_group.g", module_address=module)
            group["change"]["after_unknown"] = {"ingress": True, "egress": True}
            changes.append(group)
            for n in range(40):
                rule = rc("aws_vpc_security_group_ingress_rule", after={"cidr_ipv4": "x"})
                rule.update(address=f"{module}.aws_vpc_security_group_ingress_rule.r[{n}]",
                            module_address=module)
                changes.append(rule)
        config = {"root_module": {"module_calls": {"m": {"module": {"resources": [{
            "address": "aws_vpc_security_group_ingress_rule.r",
            "expressions": {"security_group_id": {"references": [
                "aws_security_group.g.id", "aws_security_group.g"]}}}]}}}}}
        self.assertEqual(self.run_check(changes, config=config), 0)  # 40 on each copy


class RoutingTests(unittest.TestCase):
    """rtb-1 is an existing table; limit 5 routes per table (per family)."""

    def run_check(self, changes, static=4, v6=0, propagated=0, propagating=(),
                  vgw_routes=None, attachments=(), config=None):
        names = {code: name for _, code, name in cq.QUOTAS.values()}

        def call(region, service, op, *args):
            if service == "service-quotas":
                code = args[args.index("--quota-code") + 1]
                return {"Quota": {"QuotaName": names[code],
                                  "Value": 5 if code == "L-93826ACB" else 100}}
            if op == "describe-route-tables" and "--route-table-ids" in args:
                routes = ([{"DestinationCidrBlock": "10.0.0.0/16", "Origin": "CreateRoute"}] * static
                          + [{"DestinationIpv6CidrBlock": "::/0", "Origin": "CreateRoute"}] * v6
                          + [{"DestinationCidrBlock": "10.9.0.0/24", "GatewayId": "vgw-old",
                              "Origin": "EnableVgwRoutePropagation"}] * propagated)
                return {"RouteTables": [{"Routes": routes, "PropagatingVgws": [
                    {"GatewayId": g} for g in propagating]}]}
            if op == "describe-route-tables":  # tables a VPN gateway propagates into
                vgw = args[-1].split("Values=")[1]
                n = (vgw_routes or {}).get(vgw, 0)
                return {"RouteTables": [{"Routes": [
                    {"GatewayId": vgw, "Origin": "EnableVgwRoutePropagation"}] * n}] if n else []}
            if op == "describe-managed-prefix-lists":
                return {"PrefixLists": [{"OwnerId": "123456789012", "MaxEntries": 3,
                                         "AddressFamily": "IPv4", "PrefixListName": "corp"}]}
            if op == "describe-transit-gateway-vpc-attachments":
                return {"TransitGatewayVpcAttachments": [
                    {"TransitGatewayId": t} for t in attachments]}
            raise AssertionError(f"unexpected call {service} {op}")

        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"format_version": "1.2", "resource_changes": changes,
                       "configuration": config or {}}, f)
            f.flush()
            with mock.patch.object(cq, "aws", call):
                return cq.main([f.name, "--region", "ap-southeast-2"])

    def route(self, name="r", **after):
        change = rc("aws_route", after={"route_table_id": "rtb-1",
                                        "destination_cidr_block": "0.0.0.0/0", **after})
        change["address"] = f"aws_route.{name}"
        return change

    def test_route_on_existing_table(self):
        self.assertEqual(self.run_check([self.route()], static=4), 0)
        self.assertEqual(self.run_check([self.route()], static=5), 1)

    def test_ipv4_and_ipv6_counted_separately(self):
        v6 = self.route(destination_cidr_block="", destination_ipv6_cidr_block="::/0")
        self.assertEqual(self.run_check([v6], static=5, v6=4), 0)
        self.assertEqual(self.run_check([v6], static=0, v6=5), 1)

    def test_prefix_list_route_counts_max_entries(self):
        listed = self.route(destination_cidr_block="", destination_prefix_list_id="pl-1")
        self.assertEqual(self.run_check([listed], static=2), 0)  # 2 + 3
        self.assertEqual(self.run_check([listed], static=3), 1)  # 3 + 3

    def test_new_table_counts_local_route(self):
        def table(n):
            return rc("aws_route_table", after={"route": [
                {"cidr_block": f"10.{i}.0.0/16", "ipv6_cidr_block": ""} for i in range(n)]})
        self.assertEqual(self.run_check([table(4)]), 0)  # local + 4
        self.assertEqual(self.run_check([table(5)]), 1)  # local + 5

    def test_routes_resolved_to_new_tables(self):
        changes, resources = [], []
        for name in ("a", "b"):
            table = rc("aws_route_table", after={"route": []})
            table["address"] = f"aws_route_table.{name}"
            changes.append(table)
            for i in range(3):
                route = self.route(f"{name}{i}", route_table_id=None)
                changes.append(route)
                resources.append({"address": route["address"], "expressions": {"route_table_id": {
                    "references": [f"aws_route_table.{name}.id", f"aws_route_table.{name}"]}}})
        config = {"root_module": {"resources": resources}}
        self.assertEqual(self.run_check(changes, config=config), 0)  # local + 3 each
        self.assertEqual(self.run_check(changes), 1)                 # 6 pooled

    def test_gateway_endpoint_adds_a_route(self):
        endpoint = rc("aws_vpc_endpoint", after={"vpc_endpoint_type": "Gateway",
                                                 "route_table_ids": ["rtb-1"]})
        self.assertEqual(self.run_check([endpoint], static=4), 0)
        self.assertEqual(self.run_check([endpoint], static=5), 1)
        interface = rc("aws_vpc_endpoint", after={"vpc_endpoint_type": "Interface"})
        self.assertEqual(self.run_check([interface], static=5), 0)

    def test_propagation_estimated_from_other_tables(self):
        propagation = rc("aws_vpn_gateway_route_propagation",
                         after={"route_table_id": "rtb-1", "vpn_gateway_id": "vgw-1"})
        self.assertEqual(self.run_check([propagation], propagated=60, vgw_routes={"vgw-1": 40}), 0)
        self.assertEqual(self.run_check([propagation], propagated=60, vgw_routes={"vgw-1": 41}), 1)
        # Gateway propagates nowhere yet: unknown, so warned rather than failed.
        self.assertEqual(self.run_check([propagation], propagated=99), 0)
        # Already propagating from this gateway: nothing new.
        self.assertEqual(self.run_check([propagation], propagated=99, propagating=["vgw-1"],
                                        vgw_routes={"vgw-1": 50}), 0)

    def test_transit_gateways_per_vpc(self):
        attach = rc("aws_ec2_transit_gateway_vpc_attachment",
                    after={"vpc_id": "vpc-1", "transit_gateway_id": "tgw-new"})
        self.assertEqual(self.run_check([attach], attachments=["tgw-1", "tgw-2", "tgw-3", "tgw-4"]), 0)
        self.assertEqual(self.run_check([attach], attachments=["tgw-1", "tgw-2", "tgw-3", "tgw-4",
                                                               "tgw-5"]), 1)
        self.assertEqual(self.run_check([attach], attachments=["tgw-new"]), 1)  # same gateway twice


def quota_request(value=300, actions=("create",), before=None, region=None):
    after = {"service_code": "vpc", "quota_code": "L-B4A6D682", "value": value}
    if region:
        after["region"] = region
    return rc("aws_servicequotas_service_quota", actions, before, after)


class QuotaRequestTests(unittest.TestCase):
    """open: [(region, service code, quota code, status)] already in the request history."""

    def run_check(self, changes, open=(), current=200, opt_in=False):
        def call(region, service, op, *args):
            if op == "get-service-quota":
                return {"Quota": {"QuotaName": "Network ACLs per VPC", "Value": current}}
            if op == "describe-regions":
                return {"Regions": [
                    {"RegionName": "ap-southeast-2",
                     "OptInStatus": "opted-in" if opt_in else "opt-in-not-required"},
                    {"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"}]}
            if op == "list-requested-service-quota-change-history":
                return {"RequestedQuotas": [
                    {"ServiceCode": s, "QuotaCode": c, "Status": status}
                    for r, s, c, status in open if r == region]}
            raise AssertionError(f"unexpected call {service} {op}")

        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"format_version": "1.2", "resource_changes": changes}, f)
            f.flush()
            with mock.patch.object(cq, "aws", call):
                return cq.main([f.name, "--region", "ap-southeast-2"])

    @staticmethod
    def others(n, region="us-east-1", status="PENDING"):
        return [(region, "ec2", f"L-OTHER{i:03}", status) for i in range(n)]

    def test_request_with_room(self):
        self.assertEqual(self.run_check([quota_request()]), 0)

    def test_no_request_when_quota_already_high_enough(self):
        # 20 open requests would fail the check if this plan requested an increase.
        self.assertEqual(self.run_check([quota_request(200)], open=self.others(20)), 0)
        self.assertEqual(self.run_check(
            [quota_request(300, ("update",), {"value": 300})], open=self.others(20)), 0)

    def test_same_quota_already_open(self):
        for status in ("PENDING", "CASE_OPENED"):
            existing = [("ap-southeast-2", "vpc", "L-B4A6D682", status)]
            self.assertEqual(self.run_check([quota_request()], open=existing), 1)
        # Same quota open in another Region does not block this one.
        self.assertEqual(self.run_check(
            [quota_request()], open=[("us-east-1", "vpc", "L-B4A6D682", "PENDING")]), 0)

    def test_update_with_open_request_only_warns(self):
        # The provider turns "already open" into a warning on update, so it is not a failure
        # and no new request counts against the account-wide cap.
        update = quota_request(400, ("update",), {"value": 200})
        same = [("ap-southeast-2", "vpc", "L-B4A6D682", "PENDING")]
        self.assertEqual(self.run_check([update], open=same), 0)
        self.assertEqual(self.run_check([update], open=same + self.others(19)), 0)
        # Without an open request for that quota, the update does request.
        self.assertEqual(self.run_check([update], open=self.others(20)), 1)

    def test_two_requests_for_one_quota(self):
        second = quota_request()
        second["address"] = "aws_servicequotas_service_quota.y"
        self.assertEqual(self.run_check([quota_request(), second]), 1)

    def test_account_wide_cap_counts_every_region(self):
        self.assertEqual(self.run_check([quota_request()], open=self.others(19)), 0)
        twenty = self.others(10) + self.others(10, "ap-southeast-2", "CASE_OPENED")
        self.assertEqual(self.run_check([quota_request()], open=twenty), 1)

    def test_closed_requests_do_not_count(self):
        closed = [r for s in ("APPROVED", "DENIED", "CASE_CLOSED", "NOT_APPROVED")
                  for r in self.others(10, status=s)]
        self.assertEqual(self.run_check([quota_request()], open=closed), 0)

    def test_opt_in_region_cap(self):
        two = self.others(2, "ap-southeast-2")
        self.assertEqual(self.run_check([quota_request()], open=two, opt_in=True), 1)
        self.assertEqual(self.run_check([quota_request()], open=two), 0)

    def test_unknown_value_assumed_to_request(self):
        change = quota_request()
        del change["change"]["after"]["value"]
        change["change"]["after_unknown"] = {"value": True}
        existing = [("ap-southeast-2", "vpc", "L-B4A6D682", "PENDING")]
        self.assertEqual(self.run_check([change], open=existing), 1)


if __name__ == "__main__":
    unittest.main()
