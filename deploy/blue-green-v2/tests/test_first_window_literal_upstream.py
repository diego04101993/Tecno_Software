"""First-window controls for the literal legacy BLUE API upstream at generation 22."""

from copy import deepcopy
from hashlib import sha256
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from first_window_adapter import EDGE, EdgeHandoffAdapter, HandoffStop, digest


# Sanitized Docker/ledger identity from the blocked generation-22 precheck.
PROXY = "tecnocontrol_proxy_net"
PROXY_ID = "0a7155a042aa45ea91ada4f3f39493cbe03ae65e8727ab7153bfe66426b90c88"
APP = "tecnocontrol_app_net"
APP_ID = "41cd3e2739027aa430d2c08e61eda7808b52d9d280b8736dbca4fb7542010723"
BACKEND_ID = "7f705ff394df176f0e5825f2eb6a1a4a524ab76175a1d53f13f02f626c660e11"
ADDRESS = "172.30.250.3"
API_DIAL = ADDRESS + ":8000"


def endpoint(network_id, address, aliases=()):
    return {"NetworkID": network_id, "IPAddress": address, "Aliases": list(aliases),
            "DNSNames": list(aliases)}


class LiteralUpstreamTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.rows = {}
        self.bindings = {p + "/tcp": [{"HostIp": "0.0.0.0", "HostPort": p}] for p in ("80", "443")}
        image = "sha256:" + "b" * 64
        self.spec = {
            "bindings": self.bindings,
            "upstreams": {"api": API_DIAL, "frontend": "frontend-blue:80"},
            "api_upstream_network": {"name": PROXY, "id": PROXY_ID},
            "config_target": "/listener.json", "bodies": {"api": "api-body", "frontend": "frontend-body"},
            "renewal_lease": {"guardian_id": "f" * 64, "volume": "qa-lease", "image": image},
            "roles": {},
        }
        self.plan = {"image": image, "generation": 22, "public_endpoint": "0.0.0.0/80,443"}
        for role in (*EDGE, "preview", "backend-blue", "frontend-blue"):
            cid = BACKEND_ID if role == "backend-blue" else sha256(role.encode()).hexdigest()
            networks = {PROXY: endpoint(PROXY_ID, "", (role,))}
            if role in ("authority", "backend-blue"):
                networks[APP] = endpoint(APP_ID, "172.18.0.2" if role == "backend-blue" else "172.18.0.9")
            name = role
            if role == "backend-blue":
                name = "tecnocontrol-backend-1"
                networks[PROXY] = endpoint(PROXY_ID, ADDRESS, (name, "backend"))
                networks[PROXY]["DNSNames"].append(BACKEND_ID[:12])
            self.rows[role] = {
                "Id": cid, "Image": image, "Name": "/" + name, "Mounts": [], "networks": networks,
                "running": role != "listener", "pid": 0 if role == "listener" else 98,
                "health": None, "restarts": 0, "oom": False, "labels": {"role": role},
                "ports": self.bindings if role == "mono" else {},
                "bindings": self.bindings if role in ("mono", "listener") else {},
            }
            self.spec["roles"][role] = {"id": cid, "image": image, "labels": {"role": role},
                                        "networks": sorted(networks), "mounts": digest([])}
            if role in EDGE:
                self.plan[role] = cid
        self.backend = self.rows["backend-blue"]
        self.proxy = self.backend["networks"][PROXY]

    def docker(self, *args):
        self.calls.append(args)
        if args[0] == "ps":
            return "\n".join(r["Id"] for r in self.rows.values() if args[1] == "-aq" or r["running"])
        if args[:2] == ("inspect", "--type"):
            return "\n".join(json.dumps(r) for r in self.rows.values() if r["Id"] in args[5:])
        self.fail("Unexpected Docker operation: " + repr(args[:3]))

    def operator(self):
        return EdgeHandoffAdapter(self.docker, self.spec, digest(self.spec), self.plan,
                                  digest(self.plan), self.fail, self.fail)

    def rejected_before_ports(self, code="AMBIGUOUS_BLUE_UPSTREAM_backend-blue"):
        with self.assertRaises(HandoffStop) as error:
            self.operator().transfer(True)
        self.assertEqual(str(error.exception), code)
        self.assertTrue(all(call[0] in ("ps", "inspect") for call in self.calls))
        self.assertEqual(self.rows["mono"]["ports"], self.bindings)
        self.assertFalse(self.rows["listener"]["running"])

    def extra_owner(self, network, address):
        other = deepcopy(self.backend)
        other.update(Id="c" * 64, Name="/other", labels={"role": "other"},
                     networks={network: endpoint(PROXY_ID if network == PROXY else APP_ID, address)})
        self.rows["other"] = other
        return other

    def test_approved_literal_and_frontend_alias(self):
        self.assertEqual(self.operator().blue_receivers(), {
            "api": BACKEND_ID, "frontend": self.spec["roles"]["frontend-blue"]["id"]})

    def test_missing_address(self):
        self.proxy["IPAddress"] = ""
        self.rejected_before_ports()

    def test_reused_by_different_running_container(self):
        self.proxy["IPAddress"] = "172.30.250.8"
        self.extra_owner(PROXY, ADDRESS)
        self.rejected_before_ports()

    def test_only_in_other_shared_network(self):
        self.proxy["IPAddress"] = ""
        self.backend["networks"][APP]["IPAddress"] = ADDRESS
        self.rejected_before_ports()

    def test_duplicate_address_in_proxy_network(self):
        self.extra_owner(PROXY, ADDRESS)
        self.rejected_before_ports()

    def test_second_owner_in_other_authority_network(self):
        self.extra_owner(APP, ADDRESS)
        self.rejected_before_ports()

    def test_numeric_alias_cannot_supply_missing_ip(self):
        self.proxy["IPAddress"] = ""
        self.proxy["Aliases"].append(ADDRESS)
        self.proxy["DNSNames"].append(ADDRESS)
        self.rejected_before_ports()

    def test_network_recreated_under_same_name(self):
        for row in self.rows.values():
            row["networks"][PROXY]["NetworkID"] = "0" * 64
        self.rejected_before_ports("API_UPSTREAM_NETWORK_MISMATCH")

    def test_backend_network_id_differs_from_authority(self):
        self.proxy["NetworkID"] = "0" * 64
        self.rejected_before_ports()

    def test_missing_network_pin(self):
        del self.spec["api_upstream_network"]
        self.rejected_before_ports("INVALID_API_UPSTREAM_NETWORK_PIN")

    def test_dns_names_and_aliases_keep_working_without_ip_pin(self):
        del self.spec["api_upstream_network"]
        for hostname in ("backend", BACKEND_ID[:12], "tecnocontrol-backend-1"):
            with self.subTest(hostname=hostname):
                self.spec["upstreams"]["api"] = hostname + ":8000"
                self.assertEqual(self.operator().blue_receivers()["api"], BACKEND_ID)

    def test_ambiguous_hostname_remains_blocked(self):
        del self.spec["api_upstream_network"]
        self.spec["upstreams"]["api"] = "backend:8000"
        self.extra_owner(PROXY, "172.30.250.8")["networks"][PROXY]["Aliases"] = ["backend"]
        self.rejected_before_ports("AMBIGUOUS_BLUE_UPSTREAM_backend-blue")

    def test_logged_upstream_must_match_exact_address_and_port_before_transfer(self):
        hits = {r: {"uuid": str(uuid4()), "status": 200, "body_sha256": self.spec["bodies"][r]}
                for r in ("api", "frontend")}
        api = hits["api"]["uuid"]
        inner = [{"request_id": api, "route_generation": 22, "slot": "BLUE", "ingress": "public",
                  "status": 200, "upstream_status": 200, "proxy_retries": 0}]
        outer = [{"authority_uuid": api, "outer_uuid": str(uuid4()), "status": 200, "proxy_retries": 0}]
        preview = {"preview": {"State": {"Running": True, "Pid": 75}}}
        for logged in (ADDRESS + ":8001", "172.30.250.99:8000"):
            with self.subTest(logged=logged):
                adapter = self.operator()
                adapter.private_probe = lambda: hits
                inner[0]["upstream"] = logged
                with patch.object(adapter, "_side", return_value=preview), \
                     patch.object(adapter, "_logs", side_effect=[inner, outer]), \
                     self.assertRaisesRegex(HandoffStop, "WRONG_BLUE_ROUTE"):
                    adapter.transfer(True)
                self.assertEqual(self.calls, [])

    @unittest.skipUnless(os.name == "posix", "Native generation controller requires POSIX")
    def test_native_ledger_requires_exact_effective_upstream_including_port(self):
        from release_state import Stop
        from routectl import Controller, DEFAULT_HOSTS, RouteConfig
        from test_routectl import edge_config

        config = edge_config()
        servers = config["apps"]["http"]["servers"]
        for server in ("public", "preview-blue"):
            proxy, _, _ = RouteConfig._role_handlers(servers[server], DEFAULT_HOSTS["api"])
            proxy["upstreams"][0]["dial"] = API_DIAL
        effective = RouteConfig(config)
        api = {"container_id": BACKEND_ID, "upstream": API_DIAL}
        state = {"slots": {"BLUE": {"ready": {"api": {"identity": api}}}, "GREEN": None}}
        Controller._verify_route_bindings(state, effective)
        for recorded in (ADDRESS + ":8001", "172.30.250.99:8000"):
            with self.subTest(recorded=recorded):
                api["upstream"] = recorded
                with self.assertRaisesRegex(Stop, "ROUTE_SLOT_ENDPOINT_MISMATCH"):
                    Controller._verify_route_bindings(state, effective)
                self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
