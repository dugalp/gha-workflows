"""Service Quotas increase requests that the apply would open.

`aws_servicequotas_service_quota` asks AWS for an increase when its value is above
the current quota. AWS caps how many requests can be open at once, and the apply
fails when a cap is reached. These caps are fixed and not exposed in Service Quotas:
https://docs.aws.amazon.com/servicequotas/latest/userguide/reference_limits.html
"""
from collections import Counter

RESOURCE = "aws_servicequotas_service_quota"

ACTIVE_PER_ACCOUNT = 20       # "Active requests per account (Global)"
ACTIVE_PER_OPT_IN_REGION = 2  # "Active requests per account per opt-in Region"
ACTIVE_PER_QUOTA = 1          # "Active requests per quota"

# The docs do not define "active". These are the statuses still waiting on AWS.
OPEN = {"PENDING", "CASE_OPENED"}

SKIP = (["no-op"], ["read"], ["delete"], ["forget"])


def current_value(aws, error, region, service, code):
    args = ["--service-code", service, "--quota-code", code]
    try:
        return aws(region, "service-quotas", "get-service-quota", *args)["Quota"]["Value"]
    except error as err:
        if "NoSuchResource" not in str(err):
            raise
        return aws(region, "service-quotas", "get-aws-default-service-quota", *args)["Quota"]["Value"]


def planned_requests(plan, default_region, aws, error, warnings):
    """[(region, service code, quota code)], one per increase the apply would request."""
    requests = []
    for rc in plan.get("resource_changes", []):
        if rc.get("mode") != "managed" or rc["type"] != RESOURCE:
            continue
        change, address = rc["change"], rc["address"]
        if change["actions"] in SKIP:
            continue
        before = change.get("before") or {}
        after = change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        region = after.get("region") or default_region
        service, code = after.get("service_code"), after.get("quota_code")
        if not service or not code:
            raise error(f"{address}: service_code or quota_code is not known at plan time")
        value = after.get("value")
        if value is None or unknown.get("value") is True:
            warnings.append(f"{address}: value is not known at plan time, assumed to request an increase")
        elif change["actions"] == ["update"] and before.get("value") == value:
            continue
        elif value <= current_value(aws, error, region, service, code):
            continue  # already at or above the requested value, so nothing is requested
        requests.append((region, service, code))
    return requests


def rows(plan, default_region, aws, error, warnings):
    """Rows of (region, quota, open now, plan adds, limit)."""
    requests = planned_requests(plan, default_region, aws, error, warnings)
    if not requests:
        return []

    enabled = {r["RegionName"]: r.get("OptInStatus")
               for r in aws(default_region, "ec2", "describe-regions")["Regions"]}
    open_now = {}
    # The account-wide cap spans every Region, so read them all.
    for region in sorted(set(enabled) | {r for r, _, _ in requests}):
        history = aws(region, "service-quotas",
                      "list-requested-service-quota-change-history")["RequestedQuotas"]
        open_now[region] = [(q["ServiceCode"], q["QuotaCode"]) for q in history
                            if q.get("Status") in OPEN]

    result = [("all Regions", "Open quota increase requests per account",
               sum(map(len, open_now.values())), len(requests), ACTIVE_PER_ACCOUNT)]
    for region, added in sorted(Counter(r for r, _, _ in requests).items()):
        if enabled.get(region) == "opted-in":
            result.append((region, "Open quota increase requests in this opt-in Region",
                           len(open_now[region]), added, ACTIVE_PER_OPT_IN_REGION))
    for (region, service, code), added in sorted(Counter(requests).items()):
        used = open_now[region].count((service, code))
        result.append((region, f"Open increase requests for {service} {code}",
                       used, added, ACTIVE_PER_QUOTA))
    return result
