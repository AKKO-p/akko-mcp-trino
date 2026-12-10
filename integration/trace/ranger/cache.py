"""Write the policy cache a Ranger plugin of Trino reads when its Ranger admin cannot be
reached, for the checks of what each Ranger plugin keeps of a query (integration/trace).

No Ranger admin runs in the checks: the plugin's admin URL is a port nothing listens on, and the
plugin loads its service definition and its policies from this file, as it does in production
while its admin is down. The policies let alice, bob and mcp-service read every catalog, let
mcp-service impersonate, and audit every decision.

    python cache.py SERVICE_DEF_JSON SERVICE_NAME OUT_FILE
"""

import json
import sys

USERS = ["alice", "bob", "mcp-service"]


def policy(number: int, name: str, service: str, resources: dict, accesses: list[str]) -> dict:
    """One allow policy for USERS, audited."""
    return {
        "id": number,
        "guid": f"trace-{number}",
        "name": name,
        "service": service,
        "serviceType": "trino",
        "isEnabled": True,
        "isAuditEnabled": True,
        "policyType": 0,
        "version": 1,
        "resources": {
            key: {"values": values, "isExcludes": False, "isRecursive": False}
            for key, values in resources.items()
        },
        "policyItems": [
            {
                "accesses": [{"type": access, "isAllowed": True} for access in accesses],
                "users": USERS,
                "groups": [],
                "roles": [],
                "conditions": [],
                "delegateAdmin": False,
            }
        ],
        "denyPolicyItems": [],
        "allowExceptions": [],
        "denyExceptions": [],
        "dataMaskPolicyItems": [],
        "rowFilterPolicyItems": [],
    }


def main() -> None:
    definition_file, service, out = sys.argv[1:4]
    definition = json.load(open(definition_file, encoding="utf-8"))
    definition["id"] = 203
    resources = {r["name"] for r in definition["resources"]}
    accesses = [a["name"] for a in definition["accessTypes"]]
    data = {"catalog": ["*"], "schema": ["*"], "table": ["*"], "column": ["*"]}
    policies = [
        policy(1, "data", service, data, accesses),
        policy(2, "impersonation", service, {"trinouser": ["*"]}, ["impersonate"]),
        policy(3, "system properties", service, {"systemproperty": ["*"]}, ["alter"]),
        policy(
            4,
            "session properties",
            service,
            {"catalog": ["*"], "sessionproperty": ["*"]},
            ["alter"],
        ),
        policy(5, "functions", service, {"function": ["*"]}, ["execute"]),
    ]
    if "queryid" in resources:
        policies.append(policy(6, "queries", service, {"queryid": ["*"]}, ["execute"]))
    cache = {
        "serviceName": service,
        "serviceId": 1,
        "policyVersion": 1,
        "policies": policies,
        "serviceDef": definition,
        "auditMode": "audit-default",
    }
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(cache, handle, indent=1)
    print(f"{out}: {len(policies)} policies, queryid={'yes' if 'queryid' in resources else 'no'}")


if __name__ == "__main__":
    main()
