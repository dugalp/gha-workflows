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


def fake_aws(vpcs=4, error=None):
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
        }[op]
    return call


class QuotaTests(unittest.TestCase):
    def run_check(self, changes, **kwargs):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"format_version": "1.2", "resource_changes": changes}, f)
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


if __name__ == "__main__":
    unittest.main()
