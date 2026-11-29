"""Route table quotas and Transit Gateway attachments per VPC.

- Routes per route table (L-93826ACB): non-propagated routes, IPv4 and IPv6 counted
  separately. A prefix-list route counts as the list's maximum entries. The local route
  counts too, so a new table starts at 1 IPv4 route.
- Propagated routes per route table: 100, not adjustable. Routes come from the VPN
  gateway over BGP, so the plan cannot show them. New propagation is estimated from the
  most routes the same gateway already propagates into another table in the Region.
- Transit gateways per VPC: 5, not adjustable. A transit gateway can also attach to the
  same VPC only once.
"""
from collections import Counter

from network_quotas import (NEW_VPC, UNRESOLVED, config_references, expressions_for,
                            referenced, resolve_parent)

PROPAGATED_ROUTES_PER_TABLE = 100  # "Propagated routes per route table", not adjustable
TRANSIT_GATEWAYS_PER_VPC = 5       # "Transit gateways per VPC", not adjustable
ATTACHMENTS_PER_PAIR = 1           # one attachment per transit gateway per VPC

PROPAGATED = "EnableVgwRoutePropagation"
LIVE_ATTACHMENT_STATES = "initiating,initiatingRequest,pendingAcceptance,pending,available,modifying"
TABLE_TYPES = ("aws_route_table", "aws_default_route_table")
ROUTE_TYPES = {
    *TABLE_TYPES, "aws_route", "aws_vpc_endpoint", "aws_vpc_endpoint_route_table_association",
    "aws_vpn_gateway_route_propagation", "aws_ec2_transit_gateway_vpc_attachment",
}
SKIP = (["no-op"], ["read"], ["delete"], ["forget"])


class Routing:
    def __init__(self, plan, region, aws, quota_limit, error, prefix_weight):
        self.region, self.aws, self.quota_limit, self.error = region, aws, quota_limit, error
        self.prefix_weight = prefix_weight  # shared with Network, so lists are looked up once
        self.refs = config_references(plan)
        self.changes = {r["address"]: r for r in plan.get("resource_changes", [])
                        if r.get("mode") == "managed"}
        self.planned = list(self.changes)
        self.static = Counter()       # (table, family) -> routes added
        self.base = Counter()         # (table, family) -> routes a planned table already has
        self.propagation = []         # (table, vpn gateway, address)
        self.attachments = Counter()  # vpc -> attachments added
        self.pairs = Counter()        # (vpc, transit gateway) -> attachments added
        self.warnings = []
        self._live = {}

    # ---- resolving ------------------------------------------------------
    def table(self, rc, attr, after):
        if after.get(attr):
            return after[attr]
        for parent_type in TABLE_TYPES:
            found = resolve_parent(rc, attr, parent_type, self.refs, self.planned)
            if found:
                return found
        return f"{UNRESOLVED}aws_route_table)"

    def endpoint_tables(self, rc, before, after, unknown):
        """Route tables a gateway endpoint adds a route to."""
        tables = set(after.get("route_table_ids") or [])
        hidden = unknown.get("route_table_ids")
        if hidden is True or (isinstance(hidden, list) and any(h is True for h in hidden)):
            refs = expressions_for(rc, self.refs).get("route_table_ids", {}).get("references", [])
            found = {a for ref in refs if ref.startswith(tuple(f"{t}." for t in TABLE_TYPES))
                     for a in referenced(rc, ref, self.planned)}
            for address in found:
                known = (self.changes[address]["change"].get("after") or {}).get("id")
                tables.add(known or address)
            if not found:
                self.warnings.append(f"{rc['address']}: route tables not known at plan time, "
                                     "their endpoint routes are not checked")
        if rc["change"]["actions"] in (["update"], ["delete", "create"]):
            tables -= set(before.get("route_table_ids") or [])
        return tables

    # ---- weighing routes -------------------------------------------------
    def weigh(self, route, unknown, address, v4="destination_cidr_block",
              v6="destination_ipv6_cidr_block"):
        """Counter of family -> route slots taken by one route."""
        out = Counter()
        if route.get(v4) or unknown.get(v4) is True:
            out["IPv4"] += 1
        if route.get(v6) or unknown.get(v6) is True:
            out["IPv6"] += 1
        if route.get("destination_prefix_list_id") or unknown.get("destination_prefix_list_id") is True:
            w4, w6 = self.prefix_weight(route.get("destination_prefix_list_id"), address)
            out["IPv4"] += w4
            out["IPv6"] += w6
        if not out:
            self.warnings.append(f"{address}: route destination unknown, assumed 1 IPv4 route")
            out["IPv4"] += 1
        return out

    def inline(self, values, unknown, address):
        total = Counter()
        hidden = unknown.get("route") or []
        for i, route in enumerate(values.get("route") or []):
            mask = hidden[i] if i < len(hidden) and isinstance(hidden[i], dict) else {}
            total += self.weigh(route, mask, address, "cidr_block", "ipv6_cidr_block")
        return total

    # ---- collecting ------------------------------------------------------
    def add(self, rc):
        rtype, change, address = rc["type"], rc["change"], rc["address"]
        actions = change["actions"]
        if rtype not in ROUTE_TYPES or actions in SKIP:
            return
        before = change.get("before") or {}
        after = change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        creating = "create" in actions
        release = actions in (["update"], ["delete", "create"])

        if rtype in TABLE_TYPES:
            table = before.get("id") if actions == ["update"] else address
            if unknown.get("route") is True:
                self.warnings.append(f"{address}: inline routes not known at plan time")
            else:
                new = self.inline(after, unknown, address)
                old = self.inline(before, {}, address) if release and before else Counter()
                for family in ("IPv4", "IPv6"):
                    self.base[table, family] += old[family]
                    self.static[table, family] += new[family] - old[family]
            if unknown.get("propagating_vgws") is True:
                self.warnings.append(f"{address}: propagating VPN gateways not known at plan time")
            for vgw in set(after.get("propagating_vgws") or []) - set(before.get("propagating_vgws") or []):
                self.propagation.append((table, vgw, address))

        elif rtype == "aws_route" and creating:
            table = self.table(rc, "route_table_id", after)
            added = self.weigh(after, unknown, address)
            if release:
                added.subtract(self.weigh(before, {}, address))
            for family, n in added.items():
                self.static[table, family] += n

        elif rtype == "aws_vpc_endpoint" and (after.get("vpc_endpoint_type") or "Gateway") == "Gateway":
            for table in self.endpoint_tables(rc, before, after, unknown):
                self.static[table, "IPv4"] += 1

        elif rtype == "aws_vpc_endpoint_route_table_association" and creating:
            self.static[self.table(rc, "route_table_id", after), "IPv4"] += 1

        elif rtype == "aws_vpn_gateway_route_propagation" and creating:
            self.propagation.append((self.table(rc, "route_table_id", after),
                                     after.get("vpn_gateway_id"), address))

        elif rtype == "aws_ec2_transit_gateway_vpc_attachment" and creating:
            vpc = after.get("vpc_id") or resolve_parent(
                rc, "vpc_id", "aws_vpc", self.refs, self.planned) or NEW_VPC
            self.attachments[vpc] += 1
            if after.get("transit_gateway_id"):
                self.pairs[vpc, after["transit_gateway_id"]] += 1
            if actions == ["delete", "create"] and before.get("vpc_id"):
                self.attachments[before["vpc_id"]] -= 1
                if before.get("transit_gateway_id"):
                    self.pairs[before["vpc_id"], before["transit_gateway_id"]] -= 1

    # ---- reading AWS ------------------------------------------------------
    def live_table(self, table):
        """(static routes by family, propagated route count, propagating gateways)."""
        if table not in self._live:
            found = self.aws(self.region, "ec2", "describe-route-tables",
                             "--route-table-ids", table)["RouteTables"][0]
            static, propagated = Counter(), 0
            for route in found.get("Routes", []):
                if route.get("Origin") == PROPAGATED:
                    propagated += 1
                elif route.get("DestinationPrefixListId"):
                    w4, w6 = self.prefix_weight(route["DestinationPrefixListId"], table)
                    static["IPv4"] += w4
                    static["IPv6"] += w6
                else:
                    static["IPv6" if route.get("DestinationIpv6CidrBlock") else "IPv4"] += 1
            gateways = {g["GatewayId"] for g in found.get("PropagatingVgws", [])}
            self._live[table] = static, propagated, gateways
        return self._live[table]

    def gateway_routes(self, vgw):
        """Most routes this VPN gateway already propagates into one table, or None."""
        tables = self.aws(self.region, "ec2", "describe-route-tables", "--filters",
                          f"Name=route.gateway-id,Values={vgw}")["RouteTables"]
        counts = [sum(r.get("GatewayId") == vgw and r.get("Origin") == PROPAGATED
                      for r in t.get("Routes", [])) for t in tables]
        return max(counts) if any(counts) else None

    def live_attachments(self, vpc):
        data = self.aws(self.region, "ec2", "describe-transit-gateway-vpc-attachments", "--filters",
                        f"Name=vpc-id,Values={vpc}", f"Name=state,Values={LIVE_ATTACHMENT_STATES}")
        return [a.get("TransitGatewayId") for a in data["TransitGatewayVpcAttachments"]]

    # ---- comparing with limits --------------------------------------------
    def rows(self):
        rows = []
        for (table, family), added in sorted(self.static.items()):
            if added <= 0:
                continue
            if table.startswith("rtb-"):
                used = self.live_table(table)[0][family]
            else:
                used = self.base[table, family] + (family == "IPv4")  # the local route
            rows.append((self.region, f"{family} routes in route table {table}", used, added,
                         self.quota_limit(self.region, "routes")))

        incoming = Counter()
        for table, vgw, address in self.propagation:
            if not vgw:
                self.warnings.append(f"{address}: VPN gateway not known at plan time, "
                                     "propagated routes are not checked")
                continue
            if table.startswith("rtb-") and vgw in self.live_table(table)[2]:
                continue  # already propagating
            routes = self.gateway_routes(vgw)
            if routes is None:
                self.warnings.append(f"{address}: {vgw} propagates into no route table yet, "
                                     "so its route count is unknown")
                continue
            incoming[table] += routes
        for table, added in sorted(incoming.items()):
            if added <= 0:
                continue
            used = self.live_table(table)[1] if table.startswith("rtb-") else 0
            rows.append((self.region, f"Propagated routes in route table {table} (estimated)",
                         used, added, PROPAGATED_ROUTES_PER_TABLE))

        for vpc, added in sorted(self.attachments.items()):
            if added <= 0:
                continue
            existing = self.live_attachments(vpc) if vpc.startswith("vpc-") else []
            rows.append((self.region, f"Transit gateways attached to {vpc}", len(existing),
                         added, TRANSIT_GATEWAYS_PER_VPC))
            for (pair_vpc, tgw), pair_added in sorted(self.pairs.items()):
                if pair_vpc == vpc and pair_added > 0:
                    rows.append((self.region, f"Attachments of {tgw} to {vpc}",
                                 existing.count(tgw), pair_added, ATTACHMENTS_PER_PAIR))
        return rows
