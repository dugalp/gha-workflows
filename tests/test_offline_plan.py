"""End to end: a real `terraform plan` (no AWS access) run through check_quotas.py
against the fake AWS CLI in tests/fake-bin.

Skipped when terraform is not installed, unless REQUIRE_TERRAFORM is set (as in CI).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "terraform"
FAKE_BIN = ROOT / "tests" / "fake-bin"
SCRIPT = ROOT / "scripts" / "check_quotas.py"
TERRAFORM = shutil.which("terraform")


def run(cmd, **kwargs):
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd))} failed:\n{result.stdout}\n{result.stderr}")
    return result


@unittest.skipUnless(TERRAFORM or os.environ.get("REQUIRE_TERRAFORM"), "terraform is not installed")
class OfflinePlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not TERRAFORM:
            raise RuntimeError("REQUIRE_TERRAFORM is set but terraform is not on PATH")
        cls.tmp = tempfile.TemporaryDirectory()
        work = Path(cls.tmp.name) / "tf"
        # Keep .terraform.lock.hcl so the pinned provider version is used.
        shutil.copytree(FIXTURE, work, ignore=shutil.ignore_patterns(".terraform", "*.tfstate*"))
        env = {**os.environ, "TF_IN_AUTOMATION": "1"}
        tf = [TERRAFORM, f"-chdir={work}"]
        run([*tf, "init", "-input=false", "-no-color"], env=env)
        run([*tf, "plan", "-input=false", "-no-color", "-lock=false", "-out=tfplan"], env=env)
        cls.plan = Path(cls.tmp.name) / "plan.json"
        cls.plan.write_text(run([*tf, "show", "-json", "tfplan"], env=env).stdout)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, scenario):
        env = {**os.environ, "PATH": f"{FAKE_BIN}{os.pathsep}{os.environ.get('PATH', '')}",
               "FAKE_AWS_SCENARIO": scenario}
        env.pop("GITHUB_STEP_SUMMARY", None)
        return subprocess.run([sys.executable, str(SCRIPT), str(self.plan), "--region", "ap-southeast-2"],
                              capture_output=True, text=True, env=env)

    def assertRow(self, output, row):
        self.assertIn(f"| ap-southeast-2 | {row} |", output)

    def test_within_quota(self):
        result = self.check("ok")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = result.stdout
        self.assertRow(out, "VPCs per Region | 1 | 2 | 5 | ok")
        # one aws_security_group plus each new VPC's default group
        self.assertRow(out, "security groups per Region | 1 | 3 | 2500 | ok")
        self.assertRow(out, "Elastic IP | 0 | 1 | 5 | ok")
        # m5.2xlarge (8) plus m5.large (2) from the launch template
        self.assertRow(out, "Standard On-Demand vCPUs | 4 | 10 | 32 | ok")
        self.assertRow(out, "Subnets in (new VPCs) | 0 | 1 | 200 | ok")
        self.assertRow(out, "SG ingress IPv4 rules on aws_security_group.web | 0 | 2 | 60 | ok")
        self.assertRow(out, "SG egress IPv4 rules on aws_security_group.web | 0 | 1 | 60 | ok")
        self.assertRow(out, "NAT gateways in unknown AZ (worst case) | 0 | 1 | 5 | ok")
        self.assertRow(out, "IPv4 routes in route table aws_route_table.private | 1 | 1 | 500 | ok")
        self.assertRow(out, "Transit gateways attached to aws_vpc.main | 0 | 1 | 5 | ok")
        self.assertIn("| all Regions | Open quota increase requests per account | 0 | 1 | 20 | ok |", out)
        self.assertRow(out, "Open increase requests for vpc L-B4A6D682 | 0 | 1 | 1 | ok")

    def test_over_quota(self):
        result = self.check("over")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        out = result.stdout
        self.assertRow(out, "VPCs per Region | 4 | 2 | 5 | **EXCEEDED**")
        self.assertRow(out, "Standard On-Demand vCPUs | 28 | 10 | 32 | **EXCEEDED**")
        self.assertRow(out, "NAT gateways in unknown AZ (worst case) | 5 | 1 | 5 | **EXCEEDED**")
        self.assertIn("::error::ap-southeast-2: VPCs per Region would be 6, limit 5", out)
        self.assertIn("| all Regions | Open quota increase requests per account | 20 | 1 | 20 | **EXCEEDED** |", out)
        self.assertRow(out, "Open increase requests for vpc L-B4A6D682 | 1 | 1 | 1 | **EXCEEDED**")

    def test_access_denied_fails_closed(self):
        result = self.check("denied")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("AccessDenied", result.stderr)


if __name__ == "__main__":
    unittest.main()
