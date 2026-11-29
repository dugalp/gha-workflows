"""Per-VPC quotas (subnets, NACLs) and per-direction rule quotas (NACL, SG)."""
from collections import Counter

NEW_VPC = "(new VPCs)"
UNRESOLVED = "(unresolved, assumed to be one new "

# Weights published for AWS-managed prefix lists, matched on name suffix.
AWS_LIST_WEIGHTS = {
    "cloudfront.origin-facing": 55, "ec2-instance-connect": 2,
    "groundstation": 5, "route53-healthchecks": 25, ".dynamodb": 1, ".s3": 1,
    "s3express": 6, "secretsmanager-managed-external-secrets": 20,
    "vpc-lattice": 10,
}

SG_TYPES = {"aws_security_group", "aws_default_security_group",
            "aws_security_group_rule", "aws_vpc_security_group_ingress_rule",
            "aws_vpc_security_group_egress_rule"}
NACL_TYPES = {"aws_network_acl", "aws_default_network_acl", "aws_network_acl_rule"}


def config_references(plan):
    """{(module path, resource address): expressions} from the configuration."""
    found = {}

    def walk(module, path):
        for res in module.get("resources", []):
            found[(path, res["address"])] = res.get("expressions", {})
        for name, call in module.get("module_calls", {}).items():
            walk(call.get("module", {}), f"{path}module.{name}.")

    walk(plan.get("configuration", {}).get("root_module", {}), "")
    return found


def strip_index(address):
    out, depth = [], 0
    for char in address:
        depth += char == "["
        if not depth:
            out.append(char)
        depth -= char == "]"
    return "".join(out)


def expressions_for(rc, refs):
    """Configuration expressions of rc's resource block."""
    module = rc.get("module_address", "")
    prefix = f"{strip_index(module)}." if module else ""
    return refs.get((prefix, strip_index(rc["address"])[len(prefix):]), {})


def referenced(rc, ref, addresses):
    """Addresses that `ref` (e.g. "aws_x.y.id") can mean, from rc's own module instance.

    A reference inside a module points at a resource in the same module instance,
    so module.m[0] and module.m[1] each resolve to their own copy.
    """
    module = rc.get("module_address", "")
    prefix = f"{module}." if module else ""
    target = ".".join(strip_index(ref).split(".")[:2])
    return [a for a in addresses
            if a.startswith(prefix) and strip_index(a[len(prefix):]) == target]


def resolve_parent(rc, attr, parent_type, refs, planned):
    """Address of the planned resource that rc[attr] points at, or None."""
    for ref in expressions_for(rc, refs).get(attr, {}).get("references", []):
        if ref.startswith(parent_type + "."):
            matches = referenced(rc, ref, planned)
            if len(matches) == 1:
                return matches[0]
    return None


def size(values, unknown, field):
    """Number of items in a list attribute, counting unknown elements."""
    known, hidden = values.get(field), unknown.get(field)
    if hidden is True:
        return 1, True  # lower bound
    return max(len(known or []), len(hidden) if isinstance(hidden, list) else 0), False


class Network:
    def __init__(self, plan, region, aws, quota_limit, error):
        self.region, self.aws, self.quota_limit, self.error = region, aws, quota_limit, error
        self.refs = config_references(plan)
        self.planned = [r["address"] for r in plan.get("resource_changes", [])
                        if r.get("mode") == "managed"]
        self.members = Counter()          # (quota key, vpc) -> net additions
        self.added = Counter()            # (kind, parent, direction, family) -> additions
        self.base = Counter()             # same key, count taken from plan state
        self.live = set()                 # parents whose usage must be read from AWS
        self.warnings = []
        self.lists = {}

    # ---- prefix lists -------------------------------------------------
    def prefix_weight(self, list_id, address):
        """(ipv4 weight, ipv6 weight) of one prefix list reference."""
        if not list_id:
            self.warnings.append(f"{address}: unknown prefix list, assumed 1 IPv4 rule")
            return 1, 0
        if list_id not in self.lists:
            found = self.aws(self.region, "ec2", "describe-managed-prefix-lists",
                             "--prefix-list-ids", list_id)["PrefixLists"][0]
            weight = found.get("MaxEntries")
            if found.get("OwnerId") == "AWS":
                weight = next((w for s, w in AWS_LIST_WEIGHTS.items()
                               if found["PrefixListName"].endswith(s)), None)
            if not weight:
                raise self.error(f"{address}: no known weight for prefix list {list_id}")
            self.lists[list_id] = (weight, found["AddressFamily"])
        weight, family = self.lists[list_id]
        return (0, weight) if family == "IPv6" else (weight, 0)

    # ---- security group rules -----------------------------------------
    def inline_sg(self, values, unknown, address):
        total = Counter()
        for direction in ("ingress", "egress"):
            if unknown.get(direction) is True:
                self.warnings.append(f"{address}: no {direction} blocks known at plan time")
                continue
            hidden = unknown.get(direction) or []
            for i, block in enumerate(values.get(direction) or []):
                mask = hidden[i] if i < len(hidden) and isinstance(hidden[i], dict) else {}
                counts = {}
                for field in ("cidr_blocks", "ipv6_cidr_blocks", "security_groups", "prefix_list_ids"):
                    counts[field], partial = size(block, mask, field)
                    if partial:
                        self.warnings.append(f"{address}: {direction} {field} unknown, assumed 1")
                groups = counts["security_groups"] + bool(block.get("self"))
                total[direction, "IPv4"] += counts["cidr_blocks"] + groups
                total[direction, "IPv6"] += counts["ipv6_cidr_blocks"] + groups
                ids = block.get("prefix_list_ids") or []
                for n in range(counts["prefix_list_ids"]):
                    v4, v6 = self.prefix_weight(ids[n] if n < len(ids) else None, address)
                    total[direction, "IPv4"] += v4
                    total[direction, "IPv6"] += v6
        return total

    def single_sg_rule(self, rtype, values, unknown, address):
        """Weight of one standalone rule resource."""
        total = Counter()
        if not values:
            return total
        if rtype == "aws_security_group_rule":
            direction = values["type"]
            v4, _ = size(values, unknown, "cidr_blocks")
            v6, _ = size(values, unknown, "ipv6_cidr_blocks")
            group = bool(values.get("self") or values.get("source_security_group_id")
                         or unknown.get("source_security_group_id"))
            prefixes, _ = size(values, unknown, "prefix_list_ids")
            ids = values.get("prefix_list_ids") or []
        else:
            direction = "ingress" if "ingress" in rtype else "egress"
            has = lambda f: bool(values.get(f) or unknown.get(f))
            v4, v6 = has("cidr_ipv4"), has("cidr_ipv6")
            group = has("referenced_security_group_id")
            prefixes = has("prefix_list_id")
            ids = [values.get("prefix_list_id")]
        total[direction, "IPv4"] += v4 + group
        total[direction, "IPv6"] += v6 + group
        for n in range(prefixes):
            w4, w6 = self.prefix_weight(ids[n] if n < len(ids) else None, address)
            total[direction, "IPv4"] += w4
            total[direction, "IPv6"] += w6
        return total

    # ---- collecting ----------------------------------------------------
    def parent(self, rc, attr, parent_type, after):
        if after.get(attr):
            self.live.add(after[attr])
            return after[attr]
        return (resolve_parent(rc, attr, parent_type, self.refs, self.planned)
                or f"{UNRESOLVED}{parent_type})")

    def add(self, rc):
        rtype, change = rc["type"], rc["change"]
        actions = change["actions"]
        if actions in (["no-op"], ["read"], ["delete"], ["forget"]):
            return
        before = change.get("before") or {}
        after = change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        # create_before_destroy needs room for old and new at the same time
        release = actions in (["update"], ["delete", "create"])
        creating = "create" in actions

        if rtype in ("aws_subnet", "aws_network_acl") and creating:
            key = "subnet" if rtype == "aws_subnet" else "nacl"
            self.members[key, after.get("vpc_id") or NEW_VPC] += 1
            if release and before.get("vpc_id"):
                self.members[key, before["vpc_id"]] -= 1

        if rtype in ("aws_security_group", "aws_default_security_group"):
            parent = before.get("id") if actions == ["update"] else rc["address"]
            new = self.inline_sg(after, unknown, rc["address"])
            old = self.inline_sg(before, {}, rc["address"]) if release and before else Counter()
            for (direction, family), n in new.items():
                key = ("sg", parent, direction, family)
                self.base[key] += old[direction, family]
                self.added[key] += n - old[direction, family]
        elif rtype in SG_TYPES:
            parent = self.parent(rc, "security_group_id", "aws_security_group", after)
            new = self.single_sg_rule(rtype, after, unknown, rc["address"])
            if release:
                new.subtract(self.single_sg_rule(rtype, before, {}, rc["address"]))
            for (direction, family), n in new.items():
                self.added["sg", parent, direction, family] += n

        if rtype in ("aws_network_acl", "aws_default_network_acl"):
            parent = before.get("id") if actions == ["update"] else rc["address"]
            for direction in ("ingress", "egress"):
                if unknown.get(direction) is True:
                    self.warnings.append(f"{rc['address']}: no {direction} blocks known at plan time")
                    continue
                n = len(after.get(direction) or [])
                old = len(before.get(direction) or []) if release else 0
                key = ("nacl", parent, direction, "all")
                self.base[key] += old
                self.added[key] += n - old
        elif rtype == "aws_network_acl_rule" and creating:
            parent = self.parent(rc, "network_acl_id", "aws_network_acl", after)
            direction = "egress" if after.get("egress") else "ingress"
            self.added["nacl", parent, direction, "all"] += 1
            if release:
                old = "egress" if before.get("egress") else "ingress"
                self.added["nacl", parent, old, "all"] -= 1

    # ---- comparing with limits -----------------------------------------
    def live_rules(self, kind, parent):
        """Counter of (direction, family) currently on an existing group/ACL."""
        used = Counter()
        if kind == "sg":
            data = self.aws(self.region, "ec2", "describe-security-group-rules",
                            "--filters", f"Name=group-id,Values={parent}")
            for rule in data["SecurityGroupRules"]:
                direction = "egress" if rule["IsEgress"] else "ingress"
                if rule.get("PrefixListId"):
                    v4, v6 = self.prefix_weight(rule["PrefixListId"], parent)
                else:
                    group = "ReferencedGroupInfo" in rule
                    v4 = int(group or "CidrIpv4" in rule)
                    v6 = int(group or "CidrIpv6" in rule)
                used[direction, "IPv4"] += v4
                used[direction, "IPv6"] += v6
        else:
            data = self.aws(self.region, "ec2", "describe-network-acls",
                            "--network-acl-ids", parent)
            for entry in data["NetworkAcls"][0]["Entries"]:
                if entry["RuleNumber"] < 32767:  # skip the built-in deny entries
                    used["egress" if entry["Egress"] else "ingress", "all"] += 1
        return used

    def rows(self):
        rows = []
        for (key, vpc), added in sorted(self.members.items()):
            if added <= 0:
                continue
            if vpc == NEW_VPC:
                used = 1 if key == "nacl" else 0  # every VPC has a default NACL
            elif key == "subnet":
                used = len(self.aws(self.region, "ec2", "describe-subnets", "--filters",
                                    f"Name=vpc-id,Values={vpc}")["Subnets"])
            else:
                used = len(self.aws(self.region, "ec2", "describe-network-acls", "--filters",
                                    f"Name=vpc-id,Values={vpc}")["NetworkAcls"])
            name = "Subnets" if key == "subnet" else "Network ACLs"
            rows.append((self.region, f"{name} in {vpc}", used, added, self.quota_limit(self.region, key)))

        cache = {}
        for key, added in sorted(self.added.items()):
            kind, parent, direction, family = key
            if added <= 0:
                continue
            if parent in self.live or parent.startswith(("sg-", "acl-")):
                if (kind, parent) not in cache:
                    cache[kind, parent] = self.live_rules(kind, parent)
                used = cache[kind, parent][direction, family]
            else:
                used = self.base[key]
            label = "SG" if kind == "sg" else "NACL"
            suffix = "" if family == "all" else f" {family}"
            rows.append((self.region, f"{label} {direction}{suffix} rules on {parent}", used, added,
                         self.quota_limit(self.region, f"{kind}_rules")))
        return rows
