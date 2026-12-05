# =============================================================================
#  Title        : Tests: parse terraform
#  File         : oci-drawio-architect/tests/test_parse_terraform.py
#  Description  : Unit tests for scripts/parse_terraform.py
#  Author       : Sergio Farfan <sergio.farfan@gmail.com>
#  Version      : 1.5.0
#  Created      : 2026-09-12
#  Updated      : 2026-12-04
#  License      : MIT (see LICENSE)
#  Repository   : https://github.com/sergio-farfan/OCI-draw.io-Architect
#  Runtime      : Python 3
# =============================================================================
"""Unit tests for scripts/parse_terraform.py.

Run with:
    python3 -m unittest discover -s oci-drawio-architect/tests

Fixtures live under tests/fixtures/terraform/:
    three_tier/   HCL project: one VCN, lb/app/data subnets, instance, ADB, LB, IGW/NAT/SGW,
                  DRG + IPSec, bucket and vault (variables, locals, cidrsubnet(), heredocs).
    tfvars_map/   for_each-driven VCNs whose names/CIDRs only exist in *.auto.tfvars.
    hub_spoke/    two VCNs, one DRG with VCN / FastConnect / RPC attachments, an LPG pair
                  and a regional log group with no single VCN to attach it to.
    landing_zone/ two compartments, two VCNs, an OKE cluster with two node pools and a DRG
                  with two route tables.
    oke_mixed/    an OKE cluster sharing its subnet with an unrelated instance, once in a
                  subnet where the group box still fills whole icon rows and once not.
    plan.json     hand-written 'terraform show -json tfplan' with unknown values resolved
                  through configuration references, OCID links and nested modules.
"""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
FIXTURES = TESTS_DIR / "fixtures" / "terraform"
SCRIPT = SCRIPTS_DIR / "parse_terraform.py"

sys.path.insert(0, str(SCRIPTS_DIR))
import detect_settings as ds  # noqa: E402
import drawio_builder as db  # noqa: E402
import parse_terraform as pt  # noqa: E402

BUILDER_ICONS = set(db.ICON_ALIASES) | set(db.ICON_MAP)


def model_icons(model):
    for item in (model.get("hub") or {}).get("items") or []:
        yield item["icon"]
    for vcn in model["vcns"]:
        for sn in vcn["subnets"]:
            for item in sn["items"]:
                yield item["icon"]
        for coll in ("services", "controls", "gateways"):
            for item in vcn[coll]:
                yield item["icon"]
    for item in model["services"]:
        yield item["icon"]


def find_subnet(vcn, name):
    for sn in vcn["subnets"]:
        if sn["name"] == name:
            return sn
    raise AssertionError(f"subnet {name!r} not found in {[s['name'] for s in vcn['subnets']]}")


def items_by_type(coll):
    return {item["type"]: item for item in coll}


# ---------------------------------------------------------------------------
# HCL mode: three-tier fixture
# ---------------------------------------------------------------------------

class HclThreeTierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        cls.vcn = cls.model["vcns"][0]

    def test_validates_against_schema_and_builder_icons(self):
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])
        for icon in model_icons(self.model):
            self.assertIn(icon, BUILDER_ICONS)

    def test_header_fields(self):
        m = self.model
        self.assertEqual(m["schema_version"], pt.SCHEMA_VERSION)
        self.assertEqual(m["subject"], "vcn-shop")
        self.assertEqual(m["region"], "eu-frankfurt-1")
        self.assertEqual(m["region_label"], "Frankfurt")
        self.assertEqual(m["compartment"], "shop-prod")
        self.assertEqual(m["compartments"], ["shop-prod"])
        self.assertIsNone(m["tenancy_name"])
        self.assertEqual(m["source"]["mode"], "hcl")
        self.assertTrue(m["source"]["path"].endswith("three_tier"))

    def test_single_vcn_with_resolved_name_cidr_and_compartment(self):
        self.assertEqual(len(self.model["vcns"]), 1)
        self.assertEqual(self.vcn["name"], "vcn-shop")          # var.vcn_name via terraform.tfvars
        self.assertEqual(self.vcn["address"], "oci_core_vcn.main")
        self.assertEqual(self.vcn["cidr"], "10.0.0.0/16")       # cidr_blocks = [var.vcn_cidr]
        self.assertEqual(self.vcn["compartment"], "shop-prod")  # oci_identity_compartment.app.id

    def test_subnets_keep_definition_order_with_cidr_tier_and_public(self):
        subnets = self.vcn["subnets"]
        self.assertEqual([s["name"] for s in subnets], ["sn-lb-public", "sn-app", "sn-database"])
        self.assertEqual([s["address"] for s in subnets],
                         ["oci_core_subnet.lb", "oci_core_subnet.app", "oci_core_subnet.db"])
        # local.subnet_cidrs["lb"] / .app are cidrsubnet(var.vcn_cidr, 8, n); "db" is a literal.
        self.assertEqual([s["cidr"] for s in subnets], ["10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/24"])
        self.assertEqual([s["tier"] for s in subnets], ["lb", "app", "data"])
        self.assertEqual([s["public"] for s in subnets], [True, False, False])

    def test_items_are_placed_in_their_subnets(self):
        lb = find_subnet(self.vcn, "sn-lb-public")["items"]
        app = find_subnet(self.vcn, "sn-app")["items"]
        data = find_subnet(self.vcn, "sn-database")["items"]
        self.assertEqual([(i["icon"], i["label"], i["address"]) for i in lb],
                         [("load_balancer", "lb-shop", "oci_load_balancer_load_balancer.public")])
        self.assertEqual(len(app), 1)
        inst = app[0]
        self.assertEqual(inst["icon"], "vm")
        self.assertEqual(inst["label"], "app-server")                        # D1: the shape moved to metadata
        self.assertEqual(inst["metadata"]["shape"], "VM.Standard.E4.Flex")   # (var.app_shape)
        self.assertEqual(inst["address"], "oci_core_instance.app")           # base address, count kept as metadata
        self.assertEqual(inst["metadata"]["count"], 2)
        self.assertEqual(inst["metadata"]["ocpus"], 2)                       # nested shape_config block
        self.assertEqual([(i["icon"], i["label"]) for i in data], [("autonomous_db", "adb-shop")])
        self.assertEqual(data[0]["metadata"]["db_workload"], "OLTP")

    def test_gateways(self):
        gws = {g["type"]: g for g in self.vcn["gateways"]}
        self.assertEqual(set(gws), {"igw", "nat", "sgw"})          # the DRG is no longer a VCN gateway
        self.assertEqual(gws["igw"]["label"], "igw-shop")
        self.assertEqual(gws["igw"]["icon"], "internet_gateway")
        self.assertEqual(gws["nat"]["icon"], "nat_gateway")
        self.assertEqual(gws["sgw"]["icon"], "service_gateway")
        self.assertNotIn("peer", gws["sgw"])

    def test_hub_holds_only_the_on_premises_side(self):
        hub = self.model["hub"]
        self.assertEqual(hub["name"], "On-premises")
        self.assertIsNone(hub["link_label"])
        self.assertEqual([(i["icon"], i["label"], i["address"]) for i in hub["items"]],
                         [("cpe", "cpe-hq", "oci_core_cpe.onprem")])

    def test_drgs_and_attachments(self):
        m = self.model
        self.assertEqual(m["schema_version"], 2)
        self.assertEqual(m["drg_style"], "auto")
        self.assertEqual(m["drgs"], [{
            "name": "drg-shop", "address": "oci_core_drg.drg", "label": "DRG\ndrg-shop",
            "attachments": [
                {"type": "vcn", "address": "oci_core_drg_attachment.vcn", "label": "drg-att-shop",
                 "vcn": "vcn-shop", "target": None},
                {"type": "ipsec", "address": "oci_core_ipsec.vpn@oci_core_drg.drg", "label": "vpn-hq",
                 "vcn": None, "target": "oci_core_cpe.onprem"},
            ]}])
        self.assertIn("oci_core_drg.drg", list(pt.model_addresses(m)))
        self.assertIn("oci_core_ipsec.vpn@oci_core_drg.drg", list(pt.model_addresses(m)))

    def test_regional_services_attach_to_the_single_vcn(self):
        svc = items_by_type(self.vcn["services"])
        self.assertEqual(set(svc), {"oci_objectstorage_bucket", "oci_kms_vault"})
        self.assertEqual(svc["oci_objectstorage_bucket"]["icon"], "buckets")
        self.assertEqual(svc["oci_objectstorage_bucket"]["label"], "shop-assets")   # name attr
        self.assertEqual(svc["oci_kms_vault"]["icon"], "vault")
        self.assertTrue(svc["oci_objectstorage_bucket"]["regional"])
        self.assertTrue(svc["oci_kms_vault"]["regional"])
        self.assertEqual(self.model["services"], [])

    def test_network_controls_are_separated(self):
        ctl = items_by_type(self.vcn["controls"])
        self.assertEqual(set(ctl), {"oci_core_route_table", "oci_core_security_list",
                                    "oci_core_network_security_group"})
        self.assertEqual(ctl["oci_core_network_security_group"]["icon"], "nsg")

    def test_subnet_security_constructs_are_badge_fields(self):
        lb = find_subnet(self.vcn, "sn-lb-public")
        self.assertEqual(lb["route_table"], {"name": "rt-public", "address": "oci_core_route_table.public"})
        self.assertEqual(lb["security_lists"], [{"name": "sl-app", "address": "oci_core_security_list.app"}])
        app = find_subnet(self.vcn, "sn-app")
        self.assertIsNone(app["route_table"])
        self.assertEqual(app["security_lists"], [])

    def test_nsgs_are_item_badge_fields_never_workload_icons(self):
        lb = find_subnet(self.vcn, "sn-lb-public")["items"][0]
        self.assertEqual(lb["nsgs"], [{"name": "nsg-lb", "address": "oci_core_network_security_group.lb"}])
        inst = find_subnet(self.vcn, "sn-app")["items"][0]
        # create_vnic_details.nsg_ids plus the secondary oci_core_vnic_attachment (nsg-app deduplicated)
        self.assertEqual([n["name"] for n in inst["nsgs"]], ["nsg-app", "nsg-mgmt"])
        adb = find_subnet(self.vcn, "sn-database")["items"][0]
        self.assertEqual([n["address"] for n in adb["nsgs"]], ["oci_core_network_security_group.app"])
        for sn in self.vcn["subnets"]:
            for item in sn["items"]:
                self.assertNotIn(item["icon"], ("nsg", "security_list", "route_table"))
        self.assertNotIn("oci_core_vnic_attachment", json.dumps(self.model))       # placement helper, not an item
        self.assertEqual({i["type"] for i in self.vcn["controls"]},
                         {"oci_core_route_table", "oci_core_security_list", "oci_core_network_security_group"})

    def test_edges(self):
        edges = {(e["source"], e["target"]): e for e in self.model["edges"]}
        self.assertNotIn(("oci_core_cpe.onprem", "oci_core_drg.drg"), edges)   # drawn from drgs[] by the layout
        app_db = edges[("oci_core_instance.app", "oci_database_autonomous_database.shop")]
        self.assertEqual((app_db["label"], app_db["kind"], app_db["inferred"]), ("1522", "data", True))
        lb_app = edges[("oci_load_balancer_load_balancer.public", "oci_core_instance.app")]
        self.assertEqual((lb_app["label"], lb_app["inferred"]), ("443", True))
        self.assertEqual(len(edges), 2)

    def test_no_inferred_edges_keeps_only_reference_backed_ones(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier", inferred_edges=False)
        self.assertEqual(model["edges"], [])

    def test_dot_terraform_data_blocks_and_lb_children_are_ignored(self):
        dump = json.dumps(self.model)
        self.assertNotIn("must-not-appear", dump)          # .terraform/modules/... is never read
        self.assertNotIn('"data.', dump)                   # data sources are not resources
        for bad in ("oci_load_balancer_listener", "oci_load_balancer_backend_set"):
            self.assertNotIn(bad, dump)

    def test_the_parser_sets_the_hub_kind(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        self.assertEqual((model["hub"]["kind"], model["hub"]["name"]), ("onprem", "On-premises"))
        self.assertEqual(pt.validate_model(model), [])

    def test_validate_model_rejects_an_unknown_hub_kind(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        model["hub"]["kind"] = "datacentre"
        self.assertTrue(any(p.startswith("hub.kind:") for p in pt.validate_model(model)))

    def test_validate_model_accepts_a_hub_without_a_name(self):
        # section 6: name is optional and overrides the title derived from
        # kind; the command's MODEL template carries kind and items only, and
        # _layout_hub falls back to HUB_TITLES - so it must validate.
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        del model["hub"]["name"]
        self.assertEqual(pt.validate_model(model), [])
        model["hub"]["name"] = None
        self.assertEqual(pt.validate_model(model), [])
        model["hub"]["name"] = 7
        self.assertTrue(any(p.startswith("hub.name:") for p in pt.validate_model(model)))

    def test_validate_model_accepts_a_whitespace_only_hub_kind(self):
        # hub_kind() reads a whitespace-only value as absent and defaults to
        # "onprem"; the validator must accept exactly what renders.
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        model["hub"]["kind"] = "  "
        self.assertEqual(pt.validate_model(model), [])


# ---------------------------------------------------------------------------
# HCL mode: landing-zone fixture (compartments, OKE, DRG route tables)
# ---------------------------------------------------------------------------

class HclLandingZoneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = pt.parse_terraform_dir(FIXTURES / "landing_zone")
        cls.vcns = {v["name"]: v for v in cls.model["vcns"]}

    def test_valid_and_two_compartments(self):
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])
        self.assertEqual(self.model["compartments"], ["enclosing", "network"])
        self.assertEqual({v["name"]: v["compartment"] for v in self.model["vcns"]},
                         {"vcn-hub": "network", "vcn-spoke": "network"})

    def test_public_and_private_subnets(self):
        web = find_subnet(self.vcns["vcn-hub"], "sn-web")
        app = find_subnet(self.vcns["vcn-spoke"], "sn-app")
        self.assertEqual((web["public"], web["tier"], web["cidr"]), (True, "lb", "10.0.0.0/24"))
        self.assertEqual((app["public"], app["tier"], app["cidr"]), (False, "app", "10.1.1.0/24"))

    def test_oke_cluster_and_its_node_pools_become_one_group_box(self):
        app = find_subnet(self.vcns["vcn-spoke"], "sn-app")
        self.assertEqual(app["groups"], [{
            "type": "oke_cluster", "label": "oke-main",
            "key": "oke:oci_containerengine_cluster.main",
            "items": ["oci_containerengine_cluster.main",
                      "oci_containerengine_node_pool.system",
                      "oci_containerengine_node_pool.apps"]}])
        self.assertNotIn("groups", find_subnet(self.vcns["vcn-hub"], "sn-web"))
        self.assertEqual({i["address"] for i in app["items"]}, set(app["groups"][0]["items"]))

    def test_both_drg_route_tables_land_on_the_drg_in_address_order(self):
        self.assertEqual(self.model["drgs"][0]["route_table"], [
            {"name": "drg-rt-other", "address": "oci_core_drg_route_table.other"},
            {"name": "drg-rt-vcn", "address": "oci_core_drg_route_table.vcn"}])
        self.assertEqual(len(self.model["drgs"][0]["route_table"]), 2)   # both fit DRG_RT_MAX

    def test_the_internet_box_is_synthesised_from_the_igw(self):
        self.assertEqual(self.model["internet"], {"name": "Internet", "items": []})
        self.assertEqual(self.model["third_party"], [])

    def test_summarise_counts_compartments_and_group_boxes(self):
        line = pt.summarise(self.model)
        self.assertIn("2 compartment(s)", line)
        self.assertIn("1 group box(es)", line)

    def test_the_landing_zone_lays_out(self):
        import oci_layout as ol
        self.assertEqual(ol.build_diagram(self.model).check_overlaps(strict=True), [])


# ---------------------------------------------------------------------------
# HCL mode: an OKE cluster sharing its subnet with an unrelated instance
# ---------------------------------------------------------------------------

class HclOkeMixedTests(unittest.TestCase):
    """A group box may only span whole rows of its subnet's icon grid.

    ``build_diagram`` refuses a box that would enclose a sibling icon (spec
    section 6.5), so the parser orders the members into such a block or draws
    no box at all - either way the model it emits lays out.
    """

    @classmethod
    def setUpClass(cls):
        cls.model = pt.parse_terraform_dir(FIXTURES / "oke_mixed")
        cls.vcn = cls.model["vcns"][0]

    def test_valid(self):
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])

    def test_the_members_lead_the_grid_and_the_unrelated_instance_follows(self):
        app = find_subnet(self.vcn, "sn-app")
        self.assertEqual([i["address"] for i in app["items"]],
                         ["oci_containerengine_cluster.app",
                          "oci_containerengine_node_pool.app",
                          "oci_core_instance.bastion"])   # declared first, moved behind the box
        self.assertEqual(app["groups"], [{
            "type": "oke_cluster", "label": "oke-app",
            "key": "oke:oci_containerengine_cluster.app",
            "items": ["oci_containerengine_cluster.app",
                      "oci_containerengine_node_pool.app"]}])

    def test_members_that_fill_no_whole_row_get_no_box_but_a_warning(self):
        mgmt = find_subnet(self.vcn, "sn-mgmt")
        self.assertNotIn("groups", mgmt)                  # 3 members beside 1 other icon
        self.assertEqual([i["address"] for i in mgmt["items"]],
                         ["oci_core_instance.jump",
                          "oci_containerengine_cluster.mgmt",
                          "oci_containerengine_node_pool.mgmt_a",
                          "oci_containerengine_node_pool.mgmt_b"])
        self.assertEqual([w for w in self.model["warnings"]
                          if "oci_containerengine_cluster.mgmt" in w and "no OKE box" in w],
                         self.model["warnings"])

    def test_the_parsed_model_lays_out_and_passes_the_gate(self):
        import oci_layout as ol
        self.assertEqual(ol.build_diagram(self.model).check_overlaps(strict=True), [])

    def test_a_second_cluster_in_one_subnet_stays_a_plain_icon(self):
        """Two boxes stacked in one icon grid always collide, so only the first is drawn."""
        tf = """
resource "oci_core_vcn" "a" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  display_name   = "vcn-a"
  cidr_blocks    = ["10.6.0.0/16"]
}

resource "oci_core_subnet" "app" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  vcn_id         = oci_core_vcn.a.id
  display_name   = "sn-app"
  cidr_block     = "10.6.1.0/24"
}
"""
        for name in ("one", "two"):
            tf += """
resource "oci_containerengine_cluster" "%s" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  vcn_id         = oci_core_vcn.a.id
  name           = "oke-%s"
  endpoint_config {
    subnet_id = oci_core_subnet.app.id
  }
}

resource "oci_containerengine_node_pool" "%s" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  cluster_id     = oci_containerengine_cluster.%s.id
  name           = "np-%s"
  node_shape     = "VM.Standard.E4.Flex"
  node_config_details {
    placement_configs {
      subnet_id = oci_core_subnet.app.id
    }
  }
}
""" % (name, name, name, name, name)
        import oci_layout as ol
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text(tf, encoding="utf-8")
            model = pt.parse_terraform_dir(Path(tmp))
        subnet = model["vcns"][0]["subnets"][0]
        self.assertEqual([g["key"] for g in subnet["groups"]],
                         ["oke:oci_containerengine_cluster.one"])
        self.assertTrue(any("oci_containerengine_cluster.two" in w and "plain icon" in w
                            for w in model["warnings"]), model["warnings"])
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        self.assertEqual(ol.build_diagram(model).check_overlaps(strict=True), [])

    def test_two_clusters_with_the_same_display_name_get_distinct_keys(self):
        """The same module instantiated for two subnets: keying the box on the
        cluster's display name made both boxes claim one cell id and
        build_diagram raised instead of drawing anything."""
        tf = """
resource "oci_core_vcn" "a" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  display_name   = "vcn-a"
  cidr_blocks    = ["10.7.0.0/16"]
}
"""
        for name in ("one", "two"):
            tf += """
resource "oci_core_subnet" "%s" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  vcn_id         = oci_core_vcn.a.id
  display_name   = "sn-%s"
  cidr_block     = "10.7.%s.0/24"
}

resource "oci_containerengine_cluster" "%s" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  vcn_id         = oci_core_vcn.a.id
  name           = "main"
  endpoint_config {
    subnet_id = oci_core_subnet.%s.id
  }
}

resource "oci_containerengine_node_pool" "%s" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  cluster_id     = oci_containerengine_cluster.%s.id
  name           = "np-%s"
  node_shape     = "VM.Standard.E4.Flex"
  node_config_details {
    placement_configs {
      subnet_id = oci_core_subnet.%s.id
    }
  }
}
""" % (name, name, 1 if name == "one" else 2, name, name, name, name, name, name)
        import oci_layout as ol
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text(tf, encoding="utf-8")
            model = pt.parse_terraform_dir(Path(tmp))
        keys = [g["key"] for v in model["vcns"] for sn in v["subnets"]
                for g in sn.get("groups") or []]
        self.assertEqual(keys, ["oke:oci_containerengine_cluster.one",
                                "oke:oci_containerengine_cluster.two"])
        self.assertEqual([g["label"] for v in model["vcns"] for sn in v["subnets"]
                          for g in sn.get("groups") or []], ["main", "main"])
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        self.assertEqual(ol.build_diagram(model).check_overlaps(strict=True), [])

    def test_a_member_block_that_fills_whole_rows_is_kept_whatever_the_order(self):
        subnet = pt.new_subnet("sn-x", "oci_core_subnet.x", "10.0.1.0/24", False, "app")
        items = [pt.new_item("vm", n, "oci_core_instance", n) for n in ("a", "b", "c", "d")]
        cols = pt._group_grid_cols(subnet, len(items))
        self.assertEqual(cols, 2)
        self.assertEqual([i["address"] for i in pt._row_block_order(items, ["c", "a"], cols)],
                         ["c", "a", "b", "d"])
        self.assertIsNone(pt._row_block_order(items, ["a", "b", "c"], cols))   # 3 of 4: no order
        self.assertEqual(pt._row_block_order(items, ["a", "b", "c", "d"], cols), items)
        self.assertIsNone(pt._row_block_order(items, ["a", "zz"], cols))       # not an item here
        self.assertEqual(pt._group_grid_cols({"tier": "data"}, 7), 5)


# ---------------------------------------------------------------------------
# HCL mode: tfvars-driven VCN map
# ---------------------------------------------------------------------------

class HclTfvarsMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = pt.parse_terraform_dir(FIXTURES / "tfvars_map")

    def test_valid(self):
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])

    def test_vcns_and_subnets_come_from_the_tfvars_map(self):
        vcns = {v["name"]: v for v in self.model["vcns"]}
        self.assertEqual(set(vcns), {"vcn-hub", "vcn-spoke-app"})
        self.assertNotIn("this", vcns)                                       # for_each placeholder dropped
        self.assertEqual(vcns["vcn-hub"]["cidr"], "10.10.0.0/16")
        self.assertEqual(vcns["vcn-spoke-app"]["cidr"], "10.20.0.0/16")
        hub = vcns["vcn-hub"]["subnets"]
        self.assertEqual([(s["name"], s["cidr"], s["tier"], s["public"]) for s in hub],
                         [("sn-mgmt", "10.10.0.0/24", "mgmt", False), ("sn-web", "10.10.1.0/24", "lb", True)])
        spoke = vcns["vcn-spoke-app"]["subnets"]
        self.assertEqual([(s["name"], s["tier"]) for s in spoke], [("sn-app", "app")])
        self.assertEqual(self.model["subject"], "tfvars_map")               # several VCNs -> directory name

    def test_unplaceable_item_goes_to_top_level_services(self):
        self.assertEqual([(i["icon"], i["label"]) for i in self.model["services"]], [("bastion", "bastion-ops")])
        self.assertEqual(self.model["hub"], None)


# ---------------------------------------------------------------------------
# HCL mode: hub-and-spoke with a region-level DRG
# ---------------------------------------------------------------------------

class HclHubSpokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = pt.parse_terraform_dir(FIXTURES / "hub_spoke")
        cls.vcns = {v["name"]: v for v in cls.model["vcns"]}

    def test_valid(self):
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])
        self.assertEqual(set(self.vcns), {"vcn-hub", "vcn-spoke"})
        self.assertEqual(self.model["subject"], "hub_spoke")

    def test_drg_with_four_typed_attachments(self):
        drgs = self.model["drgs"]
        self.assertEqual(len(drgs), 1)
        d = drgs[0]
        self.assertEqual((d["name"], d["address"]), ("drg-core", "oci_core_drg.core"))
        atts = {a["address"]: a for a in d["attachments"]}
        self.assertEqual([a["type"] for a in d["attachments"]], ["vcn", "vcn", "virtual_circuit", "rpc"])
        self.assertEqual((atts["oci_core_drg_attachment.hub"]["vcn"], atts["oci_core_drg_attachment.hub"]["label"]),
                         ("vcn-hub", "att-hub"))
        self.assertEqual(atts["oci_core_drg_attachment.spoke"]["vcn"], "vcn-spoke")
        fc = atts["oci_core_virtual_circuit.fc@oci_core_drg.core"]
        self.assertEqual((fc["label"], fc["target"]), ("fc-hq", "oci_core_virtual_circuit.fc"))
        rpc = atts["oci_core_remote_peering_connection.dr@oci_core_drg.core"]
        self.assertEqual((rpc["label"], rpc["target"]), ("rpc-dr", "oci_core_remote_peering_connection.dr"))

    def test_hub_has_the_virtual_circuit_and_the_rpc_peer(self):
        hub = self.model["hub"]
        self.assertEqual(hub["name"], "On-premises")
        self.assertEqual([(i["icon"], i["label"]) for i in hub["items"]],
                         [("cpe", "fc-hq"), ("remote_peering_gateway", "rpc-dr")])
        self.assertNotIn("drg", [i["icon"] for i in hub["items"]])

    def test_lpg_pair_and_local_peering_edge(self):
        hub_gws = {g["type"]: g for g in self.vcns["vcn-hub"]["gateways"]}
        spoke_gws = {g["type"]: g for g in self.vcns["vcn-spoke"]["gateways"]}
        # only the requestor declares peer_id; both sides must carry the peer so each
        # LPG lands on the border facing the other VCN
        self.assertEqual(hub_gws["lpg"]["peer"], "oci_core_local_peering_gateway.spoke")
        self.assertEqual(spoke_gws["lpg"]["peer"], "oci_core_local_peering_gateway.hub")
        self.assertEqual(set(spoke_gws), {"sgw", "lpg"})
        peering = [e for e in self.model["edges"] if e["label"] == "Local Peering"]
        self.assertEqual(peering, [pt.new_edge("oci_core_local_peering_gateway.hub",
                                               "oci_core_local_peering_gateway.spoke",
                                               "Local Peering", "attachment", False)])

    def test_regional_service_without_a_single_vcn_goes_to_model_services(self):
        self.assertEqual([(i["icon"], i["label"], i["regional"]) for i in self.model["services"]],
                         [("logging", "lg-app", True)])

    def test_select_vcn_prunes_attachments_of_dropped_vcns(self):
        model = pt.parse_terraform_dir(FIXTURES / "hub_spoke")
        self.assertTrue(pt.select_vcn(model, "vcn-spoke"))
        atts = model["drgs"][0]["attachments"]
        self.assertEqual([a["type"] for a in atts], ["vcn", "virtual_circuit", "rpc"])
        self.assertEqual(atts[0]["vcn"], "vcn-spoke")
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        self.assertEqual([e["label"] for e in model["edges"]], [])      # the peering edge lost an endpoint

    def test_summary_mentions_drgs(self):
        self.assertIn("1 DRG(s) / 4 attachment(s)", pt.summarise(self.model))


# ---------------------------------------------------------------------------
# HCL mode: a DRG attachment pointing at a for_each VCN whose name lives in tfvars
# ---------------------------------------------------------------------------

DRG_FOR_EACH_MAIN_TF = """
variable "compartment_ocid" {
  type = string
}

variable "vcns" {
  type = any
}

resource "oci_core_vcn" "this" {
  for_each       = var.vcns
  compartment_id = var.compartment_ocid
  display_name   = each.value.display_name
  cidr_blocks    = [each.value.cidr]
}

resource "oci_core_drg" "core" {
  compartment_id = var.compartment_ocid
  display_name   = "drg-core"
}

%s"""

DRG_FOR_EACH_ATTACHMENT = """
resource "oci_core_drg_attachment" "hub" {
  drg_id       = oci_core_drg.core.id
  display_name = "att-hub"
  network_details {
    id   = oci_core_vcn.this["hub"].id
    type = "VCN"
  }
}
"""

DRG_FOR_EACH_TFVARS = """
compartment_ocid = "ocid1.compartment.oc1..aaaamap"

vcns = {
%s}
"""

VCN_ENTRY = """  %s = {
    display_name = "%s"
    cidr         = "%s"
    subnets = {
      mgmt = { name = "sn-%s", cidr = "%s", is_public = false }
    }
  }
"""


class PublicVirtualCircuitTests(unittest.TestCase):
    """A public FastConnect circuit peers with Oracle's public services, not with a DRG."""

    MAIN_TF = """
provider "oci" {
  region = "eu-frankfurt-1"
}

variable "drg_ocid" {
  type = string
}

resource "oci_core_vcn" "a" {
  display_name = "vcn-a"
  cidr_blocks  = ["10.0.0.0/16"]
}

resource "oci_core_drg" "core" {
  display_name = "drg-core"
}

resource "oci_core_drg_attachment" "a" {
  drg_id       = oci_core_drg.core.id
  display_name = "att-a"
  network_details {
    id   = oci_core_vcn.a.id
    type = "VCN"
  }
}

resource "oci_core_virtual_circuit" "public" {
  display_name = "fc-public"
  type         = "PUBLIC"
}

resource "oci_core_virtual_circuit" "private" {
  display_name = "fc-private"
  type         = "PRIVATE"
  gateway_id   = var.drg_ocid
}
"""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text(cls.MAIN_TF)
            cls.model = pt.parse_terraform_dir(Path(tmp))

    def test_only_the_private_circuit_becomes_a_drg_attachment(self):
        atts = self.model["drgs"][0]["attachments"]
        self.assertEqual([(a["type"], a["label"]) for a in atts],
                         [("vcn", "att-a"), ("virtual_circuit", "fc-private")])
        self.assertNotIn("oci_core_virtual_circuit.public@oci_core_drg.core", [a["address"] for a in atts])
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])

    def test_both_circuits_stay_on_premises_items(self):
        self.assertEqual([i["label"] for i in self.model["hub"]["items"]], ["fc-public", "fc-private"])

    def test_the_diagram_of_that_model_validates(self):
        import oci_layout as ol
        with contextlib.redirect_stderr(io.StringIO()):
            d = ol.build_diagram(self.model)
        self.assertEqual([m for m in d.validate(strict=True)
                          if not db.is_warning(m)], [])


class DrgAttachmentEvidenceTests(unittest.TestCase):
    """A43: the parser never asserts a DRG attachment the configuration does not declare."""

    BASE = """
resource "oci_core_drg" "hub" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  display_name   = "drg-hub"
}

resource "oci_core_vcn" "prod" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  display_name   = "vcn-prod"
  cidr_block     = "10.0.0.0/16"
}

resource "oci_core_cpe" "hq" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  display_name   = "cpe-hq"
  ip_address     = "203.0.113.10"
}
"""

    def _model(self, extra):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text(self.BASE + extra, encoding="utf-8")
            return pt.parse_terraform_dir(Path(tmp))

    def test_an_ipsec_with_no_drg_id_is_not_attached(self):
        model = self._model("""
resource "oci_core_ipsec" "vpn" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  cpe_id         = oci_core_cpe.hq.id
  display_name   = "vpn-hq"
  static_routes  = ["10.0.0.0/16"]
}
""")
        # _build_drgs synthesises a VCN attachment for a DRG that would otherwise have none,
        # so compare only the non-VCN attachments.
        self.assertEqual([a for a in model["drgs"][0]["attachments"] if a["type"] != "vcn"], [])
        self.assertTrue(any("no drg_id" in w for w in model["warnings"]), model.get("warnings"))
        self.assertEqual([i["label"] for i in model["hub"]["items"]], ["cpe-hq"])

    def test_an_unresolvable_drg_id_still_attaches_to_the_only_drg_with_a_warning(self):
        model = self._model("""
resource "oci_core_ipsec" "vpn" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  cpe_id         = oci_core_cpe.hq.id
  drg_id         = oci_core_drg.remote.id
  display_name   = "vpn-hq"
  static_routes  = ["10.0.0.0/16"]
}
""")
        self.assertEqual([a["type"] for a in model["drgs"][0]["attachments"] if a["type"] != "vcn"], ["ipsec"])
        self.assertTrue(any("does not resolve" in w for w in model["warnings"]), model.get("warnings"))

    def test_an_explicit_reference_attaches_without_a_warning(self):
        model = self._model("""
resource "oci_core_ipsec" "vpn" {
  compartment_id = "ocid1.compartment.oc1..aaaa"
  cpe_id         = oci_core_cpe.hq.id
  drg_id         = oci_core_drg.hub.id
  display_name   = "vpn-hq"
  static_routes  = ["10.0.0.0/16"]
}
""")
        self.assertEqual([a["type"] for a in model["drgs"][0]["attachments"] if a["type"] != "vcn"], ["ipsec"])
        self.assertNotIn("warnings", model)

    def test_the_hub_spoke_fixture_is_unchanged(self):
        model = pt.parse_terraform_dir(FIXTURES / "hub_spoke")
        self.assertEqual(len(model["drgs"][0]["attachments"]), 4)
        self.assertNotIn("warnings", model)


class LpgPeerMirrorTests(unittest.TestCase):
    """``peer`` is symmetric even though only the requestor declares ``peer_id``."""

    @staticmethod
    def _gw(model, address):
        return next(g for v in model["vcns"] for g in v["gateways"] if g["address"] == address)

    def parse(self, peer_a="peer_id     = oci_core_local_peering_gateway.b.id", peer_b="",
              vcn_b="oci_core_vcn.b.id"):
        body = """
provider "oci" {
  region = "eu-frankfurt-1"
}

resource "oci_core_vcn" "a" {
  display_name = "vcn-a"
  cidr_blocks  = ["10.0.0.0/16"]
}

resource "oci_core_vcn" "b" {
  display_name = "vcn-b"
  cidr_blocks  = ["10.1.0.0/16"]
}

resource "oci_core_local_peering_gateway" "a" {
  vcn_id       = oci_core_vcn.a.id
  display_name = "lpg-a"
  %s
}

resource "oci_core_local_peering_gateway" "b" {
  vcn_id       = %s
  display_name = "lpg-b"
  %s
}
""" % (peer_a, vcn_b, peer_b)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text(body)
            return pt.parse_terraform_dir(Path(tmp))

    def test_the_acceptor_gets_the_peer_of_the_requestor(self):
        model = self.parse()
        self.assertEqual(self._gw(model, "oci_core_local_peering_gateway.a")["peer"],
                         "oci_core_local_peering_gateway.b")
        self.assertEqual(self._gw(model, "oci_core_local_peering_gateway.b")["peer"],
                         "oci_core_local_peering_gateway.a")
        self.assertEqual([e["label"] for e in model["edges"] if e["label"] == "Local Peering"], ["Local Peering"])
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])

    def test_both_sides_declaring_peer_id_are_left_alone(self):
        model = self.parse(peer_b="peer_id     = oci_core_local_peering_gateway.a.id")
        self.assertEqual(self._gw(model, "oci_core_local_peering_gateway.a")["peer"],
                         "oci_core_local_peering_gateway.b")
        self.assertEqual(self._gw(model, "oci_core_local_peering_gateway.b")["peer"],
                         "oci_core_local_peering_gateway.a")

    def test_an_unpaired_lpg_keeps_a_null_peer(self):
        model = self.parse(peer_a="")
        for address in ("oci_core_local_peering_gateway.a", "oci_core_local_peering_gateway.b"):
            self.assertIsNone(self._gw(model, address)["peer"], address)
        self.assertEqual([e for e in model["edges"] if e["label"] == "Local Peering"], [])

    def test_a_peer_lpg_missing_from_the_model_is_cleared(self):
        """A42: an LPG whose own vcn_id does not resolve never reaches the model, so the
        peer address its requestor declares must not survive into model['gateways'][].peer."""
        model = self.parse(vcn_b="var.peer_vcn_ocid")
        self.assertEqual([g["address"] for v in model["vcns"] for g in v["gateways"]],
                         ["oci_core_local_peering_gateway.a"])
        self.assertIsNone(self._gw(model, "oci_core_local_peering_gateway.a")["peer"])
        self.assertTrue(any("is not in the model" in w for w in model["warnings"]),
                        model.get("warnings"))
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])


class DrgAttachmentTfvarsVcnTests(unittest.TestCase):
    """``_build_drgs()`` runs before ``_merge_loose()``; the VCN back-reference must survive it."""

    HUB = VCN_ENTRY % ("hub", "vcn-hub", "10.10.0.0/16", "mgmt", "10.10.0.0/24")
    SPOKE = VCN_ENTRY % ("spoke", "vcn-spoke", "10.20.0.0/16", "app", "10.20.1.0/24")

    @staticmethod
    def write(tmp, entries, attachment=DRG_FOR_EACH_ATTACHMENT):
        (Path(tmp) / "main.tf").write_text(DRG_FOR_EACH_MAIN_TF % attachment)
        (Path(tmp) / "vcns.auto.tfvars").write_text(DRG_FOR_EACH_TFVARS % "".join(entries))
        return Path(tmp)

    def parse(self, entries, attachment=DRG_FOR_EACH_ATTACHMENT):
        with tempfile.TemporaryDirectory() as tmp:
            return pt.parse_terraform_dir(self.write(tmp, entries, attachment))

    def test_renamed_placeholder_vcn_keeps_the_attachment(self):
        model = self.parse([self.HUB])
        self.assertEqual([v["name"] for v in model["vcns"]], ["vcn-hub"])
        self.assertEqual(model["drgs"][0]["attachments"],
                         [pt.new_attachment("vcn", "oci_core_drg_attachment.hub", "att-hub", vcn="vcn-hub")])
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])

    def test_implicit_attachment_label_follows_the_renamed_vcn(self):
        model = self.parse([self.HUB], attachment="")            # no attachment resource -> implicit one
        self.assertEqual(model["drgs"][0]["attachments"],
                         [pt.new_attachment("vcn", "oci_core_drg.core@oci_core_vcn.this",
                                            "VCN attachment\nvcn-hub", vcn="vcn-hub")])
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])

    def test_dropped_placeholder_vcn_drops_its_attachment(self):
        model = self.parse([self.HUB, self.SPOKE])                          # placeholder dropped, not renamed
        self.assertEqual([v["name"] for v in model["vcns"]], ["vcn-hub", "vcn-spoke"])
        self.assertEqual(model["drgs"][0]["attachments"], [])               # the VCN it pointed at is gone
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])

    def test_cli_exits_zero_for_the_renamed_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write(tmp, [self.HUB])
            proc = subprocess.run([sys.executable, str(SCRIPT), tmp], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["drgs"][0]["attachments"][0]["vcn"], "vcn-hub")


class DefaultRouteTableAndSecurityListTests(unittest.TestCase):
    """A subnet that uses the VCN's default route table / security list still gets badges.

    ``oci_core_default_route_table`` / ``oci_core_default_security_list`` are what the Oracle
    network modules and the CIS landing zone hand a subnet; they carry no ``vcn_id`` - they
    point at the VCN through ``manage_default_resource_id``.
    """

    MAIN_TF = """
provider "oci" {
  tenancy_ocid = "ocid1.tenancy.oc1..aaaa"
  region       = "us-ashburn-1"
}

resource "oci_core_vcn" "a" {
  compartment_id = var.compartment_ocid
  cidr_block     = "10.0.0.0/16"
  display_name   = "vcn-a"
}

resource "oci_core_vcn" "b" {
  compartment_id = var.compartment_ocid
  cidr_block     = "10.1.0.0/16"
  display_name   = "vcn-b"
}

resource "oci_core_default_route_table" "a" {
  manage_default_resource_id = oci_core_vcn.a.default_route_table_id
  display_name               = "rt-default-a"
}

resource "oci_core_default_security_list" "a" {
  manage_default_resource_id = oci_core_vcn.a.default_security_list_id
  display_name               = "sl-default-a"
}

resource "oci_core_security_list" "extra" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.a.id
  display_name   = "sl-shared"
}

resource "oci_core_subnet" "app" {
  compartment_id    = var.compartment_ocid
  vcn_id            = oci_core_vcn.a.id
  cidr_block        = "10.0.1.0/24"
  display_name      = "sn-app"
  route_table_id    = oci_core_default_route_table.a.id
  security_list_ids = [oci_core_default_security_list.a.id, oci_core_security_list.extra.id]
}

resource "oci_core_instance" "app" {
  compartment_id = var.compartment_ocid
  display_name   = "app-vm"

  create_vnic_details {
    subnet_id = oci_core_subnet.app.id
  }
}
"""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text(cls.MAIN_TF)
            cls.model = pt.parse_terraform_dir(Path(tmp))
        cls.vcn = next(v for v in cls.model["vcns"] if v["name"] == "vcn-a")

    def test_default_route_table_becomes_the_subnet_badge(self):
        sn = find_subnet(self.vcn, "sn-app")
        self.assertEqual(sn["route_table"],
                         pt.badge_ref("rt-default-a", "oci_core_default_route_table.a"))

    def test_default_and_managed_security_lists_share_the_badge(self):
        sn = find_subnet(self.vcn, "sn-app")
        self.assertEqual([(s["name"], s["address"]) for s in sn["security_lists"]],
                         [("sl-default-a", "oci_core_default_security_list.a"),
                          ("sl-shared", "oci_core_security_list.extra")])

    def test_default_resources_stay_in_the_controls_inventory_of_their_vcn(self):
        ctl = items_by_type(self.vcn["controls"])
        self.assertEqual(set(ctl), {"oci_core_default_route_table", "oci_core_default_security_list",
                                    "oci_core_security_list"})
        self.assertEqual(ctl["oci_core_default_route_table"]["icon"], "route_table")
        self.assertEqual(ctl["oci_core_default_security_list"]["icon"], "security_list")
        other = next(v for v in self.model["vcns"] if v["name"] == "vcn-b")
        self.assertEqual(other["controls"], [])          # placed by manage_default_resource_id, not guessed

    def test_default_resources_are_never_workload_icons(self):
        self.assertEqual([i["icon"] for i in find_subnet(self.vcn, "sn-app")["items"]], ["vm"])
        self.assertEqual(self.vcn["services"], [])
        self.assertEqual(self.model["services"], [])
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])

    def test_the_diagram_of_that_model_carries_both_badges(self):
        import oci_layout as ol
        with contextlib.redirect_stderr(io.StringIO()):
            d = ol.build_diagram(self.model)
        self.assertEqual([m for m in d.validate(strict=True)
                          if not db.is_warning(m)], [])
        tips = {el.get("id"): el.get("tooltip") for el in d.root if el.tag == "object" and el.get("tooltip")}
        sid = "subnet-sn-app"
        self.assertEqual(tips[f"{sid}-rt"], "Route table: rt-default-a")
        self.assertEqual(tips[f"{sid}-sl"], "Security lists: sl-default-a, sl-shared")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class HelperTests(unittest.TestCase):
    def test_infer_tier(self):
        cases = [("sn-lb-public", "lb"), ("web_subnet", "lb"), ("dmz", "lb"), ("frontend", "lb"),
                 ("sn-app", "app"), ("api-private", "app"), ("worker-sn", "app"), ("public-app", "app"),
                 ("oke-nodes", "compute"), ("compute", "compute"), ("k8s", "compute"),
                 ("mgmt", "mgmt"), ("bastion-sn", "mgmt"), ("ops", "mgmt"),
                 ("sn-database", "data"), ("db", "data"), ("appdb", "data"), ("adb-private", "data"),
                 ("misc", "other"), ("", "other")]
        for name, tier in cases:
            with self.subTest(name=name):
                self.assertEqual(pt.infer_tier(name), tier)
        self.assertTrue(set(t for _, t in cases) <= set(pt.TIERS))

    def test_infer_public(self):
        self.assertFalse(pt.infer_public("sn-lb-public", prohibit_public_ip=True))   # explicit attr wins
        self.assertTrue(pt.infer_public("sn-app", prohibit_public_ip=False))
        self.assertTrue(pt.infer_public("sn-lb-public"))
        self.assertTrue(pt.infer_public("web"))
        self.assertFalse(pt.infer_public("public-private"))                           # private token wins
        self.assertFalse(pt.infer_public("sn-app"))

    def test_cidr_resolution_with_variables_lists_and_cidrsubnet(self):
        ctx = ds.TerraformContext(FIXTURES / "three_tier")
        self.assertEqual(pt._cidr_from(ctx, "[var.vcn_cidr]"), "10.0.0.0/16")
        self.assertEqual(pt._cidr_from(ctx, "cidrsubnet(var.vcn_cidr, 8, 3)"), "10.0.3.0/24")
        self.assertEqual(pt._cidr_from(ctx, 'local.subnet_cidrs["app"]'), "10.0.1.0/24")
        self.assertEqual(pt._cidr_from(ctx, "local.subnet_cidrs.db"), "10.0.2.0/24")
        self.assertEqual(pt._cidr_from(ctx, 'cidrsubnet("192.168.0.0/16", 4, 2)'), "192.168.32.0/20")
        self.assertIsNone(pt._cidr_from(ctx, "each.value.cidr"))
        self.assertIsNone(pt._cidr_from(ctx, None))

    def test_refs_in(self):
        self.assertEqual(pt._refs_in("oci_core_subnet.app.id"), ["oci_core_subnet.app"])
        self.assertEqual(pt._refs_in("[oci_core_subnet.a.id, oci_core_subnet.b.id]"),
                         ["oci_core_subnet.a", "oci_core_subnet.b"])
        self.assertEqual(pt._refs_in("data.oci_core_subnets.x.subnets[0].id"), [])
        self.assertEqual(pt._refs_in('module.net.subnet_ids["app"]'), ["module.net"])
        self.assertEqual(pt._refs_in('oci_core_subnet.this["hub-mgmt"].id'), ['oci_core_subnet.this["hub-mgmt"]'])
        self.assertEqual(pt._refs_in("oci_core_instance.app[count.index].private_ip"), ["oci_core_instance.app"])
        self.assertEqual(pt._refs_in("module.net.oci_core_vcn.main.id"), ["module.net.oci_core_vcn.main"])

    def test_address_helpers(self):
        self.assertEqual(pt.base_address('module.a[0].oci_core_subnet.app["x"]'), "module.a.oci_core_subnet.app")
        self.assertEqual(pt.index_key('oci_core_subnet.app["x"]'), "x")
        self.assertEqual(pt.index_key("oci_core_subnet.app[3]"), "3")
        self.assertIsNone(pt.index_key("oci_core_subnet.app"))

    def test_every_mapped_icon_exists_in_drawio_builder(self):
        for rtype, (icon, label) in pt.RESOURCE_ICONS.items():
            with self.subTest(rtype=rtype):
                self.assertIn(icon, BUILDER_ICONS)
                self.assertTrue(label)
        for _prefix, (icon, _label) in pt.RESOURCE_ICON_PREFIXES:
            self.assertIn(icon, BUILDER_ICONS)
        for icon in pt.GATEWAY_ICONS.values():
            self.assertIn(icon, BUILDER_ICONS)
        for rtype in list(pt.GATEWAY_TYPES) + list(pt.HUB_TYPES) + [pt.DRG_TYPE] + sorted(pt.CONTROL_TYPES):
            self.assertIn(rtype, pt.RESOURCE_ICONS, rtype)

    def test_icon_for_type_prefixes(self):
        self.assertEqual(pt.icon_for_type("oci_generative_ai_agent_agent")[0], "ai")
        self.assertEqual(pt.icon_for_type("oci_ai_language_project")[0], "ai")
        self.assertEqual(pt.icon_for_type("oci_core_instance"), ("vm", "Instance"))
        self.assertIsNone(pt.icon_for_type("oci_identity_policy"))

    def test_required_mappings_from_spec(self):
        expected = {
            "oci_core_volume": "block_storage", "oci_file_storage_file_system": "file_storage",
            "oci_objectstorage_bucket": "buckets", "oci_load_balancer_load_balancer": "load_balancer",
            "oci_load_balancer": "load_balancer", "oci_network_load_balancer_network_load_balancer": "load_balancer",
            "oci_functions_application": "functions", "oci_containerengine_cluster": "oke",
            "oci_containerengine_node_pool": "vm", "oci_database_autonomous_database": "autonomous_db",
            "oci_database_db_system": "db_system", "oci_mysql_mysql_db_system": "mysql", "oci_nosql_table": "nosql",
            "oci_redis_redis_cluster": "nosql", "oci_kms_vault": "vault", "oci_kms_key": "key_management",
            "oci_certificates_management_certificate": "certificates", "oci_waf_web_app_firewall": "waf",
            "oci_network_firewall_network_firewall": "firewall", "oci_bastion_bastion": "bastion",
            "oci_core_network_security_group": "nsg", "oci_core_security_list": "security_list",
            "oci_core_route_table": "route_table", "oci_core_internet_gateway": "internet_gateway",
            "oci_core_nat_gateway": "nat_gateway", "oci_core_service_gateway": "service_gateway",
            "oci_core_drg": "drg", "oci_core_local_peering_gateway": "remote_peering_gateway",
            "oci_core_remote_peering_connection": "remote_peering_gateway", "oci_core_cpe": "cpe",
            "oci_core_ipsec": "cpe", "oci_dns_zone": "dns", "oci_dns_resolver": "dns",
            "oci_logging_log_group": "logging", "oci_monitoring_alarm": "alarms", "oci_apm_apm_domain": "apm",
            "oci_streaming_stream": "streaming", "oci_queue_queue": "queuing", "oci_events_rule": "events",
            "oci_sch_service_connector": "service_connector_hub", "oci_datascience_project": "data_science",
            "oci_analytics_analytics_instance": "big_data", "oci_apigateway_gateway": "api_gateway",
            "oci_devops_project": "devops", "oci_artifacts_container_repository": "container_registry",
            "oci_ons_notification_topic": "notifications",
        }
        for rtype, icon in expected.items():
            with self.subTest(rtype=rtype):
                self.assertEqual(pt.RESOURCE_ICONS[rtype][0], icon)

    def test_select_vcn(self):
        model = pt.parse_terraform_dir(FIXTURES / "tfvars_map")
        self.assertFalse(pt.select_vcn(dict(model), "nope"))
        self.assertTrue(pt.select_vcn(model, "VCN-HUB"))
        self.assertEqual([v["name"] for v in model["vcns"]], ["vcn-hub"])
        self.assertEqual(model["subject"], "vcn-hub")
        model = pt.parse_terraform_dir(FIXTURES / "tfvars_map")
        self.assertTrue(pt.select_vcn(model, "spoke"))                       # unique substring
        self.assertEqual(model["subject"], "vcn-spoke-app")

    def test_select_vcn_clears_a_peer_pointing_at_a_pruned_lpg(self):
        """A42: --vcn drops the peer VCN, so its LPG address is gone from the model."""
        model = pt.parse_terraform_dir(FIXTURES / "hub_spoke")
        self.assertTrue(pt.select_vcn(model, "vcn-hub"))
        peers = [g.get("peer") for v in model["vcns"] for g in v["gateways"]]
        self.assertEqual(peers, [None])
        self.assertEqual(pt.validate_model(model), [])

    def test_validate_model_rejects_an_unresolvable_peer(self):
        model = pt.parse_terraform_dir(FIXTURES / "hub_spoke")
        model["vcns"][0]["gateways"][0]["peer"] = "oci_core_local_peering_gateway.ghost"
        self.assertTrue(any(".peer:" in p and "ghost" in p for p in pt.validate_model(model)))

    def test_validate_model_reports_violations(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        self.assertEqual(pt.validate_model(model), [])
        model["vcns"][0]["subnets"][0]["tier"] = "frontend"
        model["edges"].append(pt.new_edge("nope", "oci_core_drg.drg", "", "data"))
        model["edges"].append(pt.new_edge("oci_core_drg.drg", "oci_core_cpe.onprem", "", "sideways"))
        model["services"].append(pt.new_item("no_such_icon", "x", "t", "oci_core_drg.drg"))
        model["drgs"][0]["attachments"][0]["type"] = "tunnel"
        model["drgs"][0]["attachments"].append(pt.new_attachment("vcn", "att-x", "x", vcn="no-such-vcn"))
        model["drg_style"] = "fancy"
        problems = pt.validate_model(model, BUILDER_ICONS)
        joined = "\n".join(problems)
        self.assertIn("tier", joined)
        self.assertIn("'nope' is not an address", joined)
        self.assertIn("kind", joined)
        self.assertIn("unknown icon key", joined)
        self.assertIn("appears 2 times", joined)
        self.assertIn("attachments[0].type", joined)
        self.assertIn("is not a VCN name", joined)
        self.assertIn("drg_style", joined)
        self.assertEqual(pt.validate_model([]), ["model: expected dict, got list"])

    def test_validate_model_checks_the_view_keys(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        for key, good, bad in (("locations", "nested", "sideways"),
                               ("gateway_edge", "top", "diagonal"),
                               ("subnet_label", "inline", "threeline"),
                               ("attachment_style", "dotted", "wavy")):
            with self.subTest(key=key):
                model[key] = good
                self.assertEqual(pt.validate_model(model), [], key)
                model[key] = bad
                self.assertTrue(any(p.startswith(f"{key}:") for p in pt.validate_model(model)), key)
                del model[key]
        model["show_compartments"] = True
        self.assertEqual(pt.validate_model(model), [])
        model["show_compartments"] = "yes"
        self.assertIn("show_compartments: expected bool, got str", pt.validate_model(model))
        del model["show_compartments"]
        model["vcns"][0]["gateways"][0]["side"] = "top"
        self.assertEqual(pt.validate_model(model), [])
        model["vcns"][0]["gateways"][0]["side"] = "up"
        self.assertTrue(any(".side: 'up' not in" in p for p in pt.validate_model(model)))

    def test_validate_model_accepts_both_compartment_forms_mixed(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        model["compartments"] = ["shop-prod", {"name": "Network", "parent": "Enclosing",
                                               "vcns": ["vcn-shop"]},
                                 {"name": "Enclosing", "parent": None}]
        self.assertEqual(pt.validate_model(model), [])
        model["compartments"] = [{"name": 7}, {"name": "ok", "vcns": [3]}, 9]
        problems = pt.validate_model(model)
        self.assertIn("compartments[0].name: expected str, got int", problems)
        self.assertIn("compartments[1].vcns[0]: expected str, got int", problems)
        self.assertIn("compartments[2]: expected str, got int", problems)

    def test_validate_model_checks_the_location_boxes_and_the_drg_route_table(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        model["internet"] = {"name": "Internet", "items": [
            pt.new_hub_item("user", "Customers", "internet", "internet.users")]}
        model["third_party"] = [{"name": "3rd Party Cloud", "items": []}]
        model["drgs"][0]["route_table"] = "drg-rt-vcn"
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        model["drgs"][0]["route_table"] = [{"name": "a", "address": None}, "b"]
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        model["internet"] = 7
        model["third_party"] = [{"items": "no"}]
        model["drgs"][0]["route_table"] = [{"name": 5}]
        problems = pt.validate_model(model, BUILDER_ICONS)
        self.assertIn("internet: expected dict, got int", problems)
        self.assertIn("third_party[0].items: expected list, got str", problems)
        self.assertIn("drgs[0].route_table[0].name: expected str, got int", problems)

    def test_validate_model_checks_the_group_boxes(self):
        model = pt.parse_terraform_dir(FIXTURES / "landing_zone")
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        vcn = next(v for v in model["vcns"] if v["name"] == "vcn-spoke")
        # a VCN group lists SUBNETS of that VCN, not VCN names (spec section 5)
        vcn["groups"] = [pt.new_group("tier", "Application Tier", ["sn-app"], scope="vcn")]
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        subnet = find_subnet(vcn, "sn-app")
        subnet["groups"][0]["type"] = "kubernetes"
        subnet["groups"][0]["items"] = ["not-an-address"]
        subnet["groups"][0]["key"] = 7
        vcn["groups"][0]["subnets"] = ["no-such-subnet"]
        problems = pt.validate_model(model, BUILDER_ICONS)
        joined = "\n".join(problems)
        self.assertIn("groups[0].type: 'kubernetes' not in", joined)
        self.assertIn("groups[0].items[0]: 'not-an-address' is not an item of this subnet", joined)
        self.assertIn("groups[0].key: expected", joined)
        self.assertIn("got int", joined)
        self.assertIn("groups[0].subnets[0]: 'no-such-subnet' is not a subnet of this VCN", joined)

    def test_an_edge_may_terminate_on_a_group_key(self):
        """G8 / decision 9: a groups[] key is a legal endpoint although it is not an address."""
        model = pt.parse_terraform_dir(FIXTURES / "landing_zone")
        vcn = next(v for v in model["vcns"] if v["name"] == "vcn-spoke")
        subnet = find_subnet(vcn, "sn-app")
        self.assertEqual(subnet["groups"][0]["key"], "oke:oci_containerengine_cluster.main")
        model["edges"].append({"source": subnet["items"][0]["address"],
                               "target": "oke:oci_containerengine_cluster.main",
                               "label": "443", "kind": "data", "inferred": False})
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        idx = len(model["edges"]) - 1
        model["edges"][idx]["target"] = "no-such-box"
        self.assertIn(f"edges[{idx}].target: 'no-such-box' is not an address in the model",
                      pt.validate_model(model, BUILDER_ICONS))

    def test_two_group_boxes_may_not_share_a_key_or_shadow_an_address(self):
        """A groups[].key is a cell id, so validate_model has to catch a repeat
        for the same reason it catches a repeated address: build_diagram raises
        "Duplicate cell key" and draws nothing."""
        model = pt.parse_terraform_dir(FIXTURES / "landing_zone")
        vcn = next(v for v in model["vcns"] if v["name"] == "vcn-spoke")
        subnet = find_subnet(vcn, "sn-app")
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        vcn["groups"] = [{"type": "tier", "label": "App tier", "key": subnet["groups"][0]["key"],
                          "subnets": [subnet["name"]]}]
        self.assertIn(f"groups[].key {subnet['groups'][0]['key']!r} appears 2 times",
                      pt.validate_model(model, BUILDER_ICONS))
        vcn["groups"][0]["key"] = subnet["items"][0]["address"]
        self.assertIn(f"groups[].key {subnet['items'][0]['address']!r} is also an address "
                      f"in the model", pt.validate_model(model, BUILDER_ICONS))

    def test_location_box_items_are_addresses_of_the_model(self):
        """Section 5: internet / third_party items use the hub's item shape - so they are
        addresses, an edge may terminate on one, and two cells may not share one."""
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        target = model["vcns"][0]["subnets"][0]["items"][0]["address"]
        model["internet"] = {"name": "Internet",
                             "items": [pt.new_hub_item("user", "Customers", "internet",
                                                       "internet.users")]}
        model["third_party"] = [{"name": "3rd Party Cloud",
                                 "items": [pt.new_hub_item("vm", "Peer", "internet", "tp.peer")]}]
        addresses = set(pt.model_addresses(model))
        self.assertIn("internet.users", addresses)
        self.assertIn("tp.peer", addresses)
        model["edges"].append(pt.new_edge("internet.users", target, "443"))
        model["edges"].append(pt.new_edge("tp.peer", target, "443"))
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])
        # the duplicate-address rule is the safety net against two cells claiming
        # one draw.io id: the builder raises "Duplicate cell key" without it
        model["internet"]["items"][0]["address"] = target
        self.assertIn(f"address {target!r} appears 2 times",
                      pt.validate_model(model, BUILDER_ICONS))

    def test_new_group_builds_both_scopes(self):
        self.assertEqual(pt.new_group("oke_cluster", "oke-main", ["a", "b"], key="oke:oke-main"),
                         {"type": "oke_cluster", "label": "oke-main", "items": ["a", "b"],
                          "key": "oke:oke-main"})
        self.assertEqual(pt.new_group("tier", "App", ["vcn-a"], scope="vcn"),
                         {"type": "tier", "label": "App", "subnets": ["vcn-a"], "key": None})
        with self.assertRaises(ValueError):
            pt.new_group("tier", "App", [], scope="region")

    def test_validate_model_reports_bad_container_types_instead_of_raising(self):
        """A41: model_addresses() must not walk drgs/vcns before their types are checked."""
        model = pt.new_model("x")
        model["drgs"] = "not-a-list"
        problems = pt.validate_model(model)
        self.assertTrue(any(p.startswith("drgs: expected list") for p in problems), problems)
        model = pt.new_model("x")
        model["drgs"] = ["not-a-dict"]
        self.assertTrue(any(p.startswith("drgs[0]: expected dict") for p in pt.validate_model(model)))
        model = pt.new_model("x")
        model["vcns"] = 7
        self.assertTrue(any(p.startswith("vcns: expected list") for p in pt.validate_model(model)))

    def test_merged_placeholder_items_carry_the_regional_flag(self):
        """A38: every model['services'] entry carries the flag the docs promise."""
        model = pt.parse_terraform_dir(FIXTURES / "tfvars_map")
        flags = {i["address"]: i.get("regional") for i in model["services"]}
        self.assertEqual(flags, {"oci_bastion_bastion.ops": False})

    def test_is_regional_type_covers_the_prefix_tuple(self):
        """A40: a typo in REGIONAL_TYPE_PREFIXES must fail a test."""
        self.assertEqual(pt.REGIONAL_TYPE_PREFIXES, ("oci_ai_", "oci_generative_ai_"))
        self.assertTrue(pt.is_regional_type("oci_ai_anomaly_detection_project"))
        self.assertTrue(pt.is_regional_type("oci_generative_ai_dedicated_ai_cluster"))
        self.assertTrue(pt.is_regional_type("oci_logging_log_group"))
        self.assertFalse(pt.is_regional_type("oci_core_instance"))

    def test_model_is_empty(self):
        self.assertTrue(pt.model_is_empty(pt.new_model()))
        self.assertFalse(pt.model_is_empty(pt.parse_terraform_dir(FIXTURES / "three_tier")))

    def test_badge_fields_from_json_shaped_resources(self):
        res = [pt.Res("oci_core_vcn.v", "oci_core_vcn", "v", {"display_name": "v"}),
               pt.Res("oci_core_subnet.s", "oci_core_subnet", "s", {"display_name": "sn-app", "cidr": "10.0.1.0/24"},
                      {"vcn_id": ["oci_core_vcn.v"], "route_table_id": ["oci_core_route_table.rt"],
                       "security_list_ids": ["oci_core_security_list.a", "oci_core_security_list.b"]}),
               pt.Res("oci_core_route_table.rt", "oci_core_route_table", "rt", {"display_name": "rt-x"},
                      {"vcn_id": ["oci_core_vcn.v"]}),
               pt.Res("oci_core_security_list.a", "oci_core_security_list", "a", {"display_name": "sl-a"},
                      {"vcn_id": ["oci_core_vcn.v"]}),
               pt.Res("oci_core_security_list.b", "oci_core_security_list", "b", {}, {"vcn_id": ["oci_core_vcn.v"]}),
               pt.Res("oci_core_network_security_group.n", "oci_core_network_security_group", "n",
                      {"display_name": "nsg-x"}, {"vcn_id": ["oci_core_vcn.v"]}),
               pt.Res("oci_network_load_balancer_network_load_balancer.nlb",
                      "oci_network_load_balancer_network_load_balancer", "nlb", {"display_name": "nlb"},
                      {"subnet_id": ["oci_core_subnet.s"], "network_security_group_ids": ["oci_core_network_security_group.n"]}),
               pt.Res("oci_database_db_system.dbs", "oci_database_db_system", "dbs", {"display_name": "dbs"},
                      {"subnet_id": ["oci_core_subnet.s"], "nsg_ids": ["oci_core_network_security_group.n"]})]
        model = pt.ModelBuilder(res, "x").build()
        sn = model["vcns"][0]["subnets"][0]
        self.assertEqual(sn["route_table"], pt.badge_ref("rt-x", "oci_core_route_table.rt"))
        self.assertEqual([s["name"] for s in sn["security_lists"]], ["sl-a", "b"])       # no display_name -> resource name
        self.assertEqual([(i["address"].rsplit(".", 1)[-1], [n["name"] for n in i["nsgs"]]) for i in sn["items"]],
                         [("nlb", ["nsg-x"]), ("dbs", ["nsg-x"])])
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])

    def test_validate_model_reports_bad_badge_fields(self):
        model = pt.parse_terraform_dir(FIXTURES / "three_tier")
        sn = model["vcns"][0]["subnets"][0]
        sn["route_table"] = 5
        sn["security_lists"] = [{"address": "x"}]
        sn["items"][0]["nsgs"] = "nsg"
        joined = "\n".join(pt.validate_model(model))
        self.assertIn("vcns[0].subnets[0].route_table: expected str, got int", joined)
        self.assertIn("vcns[0].subnets[0].security_lists[0].name: expected str, got NoneType", joined)
        self.assertIn("vcns[0].subnets[0].items[0].nsgs: expected list, got str", joined)


# ---------------------------------------------------------------------------
# Plan / state JSON mode
# ---------------------------------------------------------------------------

class PlanJsonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = pt.parse_show_json(FIXTURES / "plan.json", "plan")
        cls.vcn = cls.model["vcns"][0]

    def test_valid_and_header(self):
        self.assertEqual(pt.validate_model(self.model, BUILDER_ICONS), [])
        self.assertEqual(self.model["source"]["mode"], "plan")
        self.assertEqual(self.model["region"], "uk-london-1")          # provider region -> var.region -> variables
        self.assertEqual(self.model["region_label"], "London")
        self.assertEqual(self.model["subject"], "vcn-plan")
        self.assertEqual(len(self.model["vcns"]), 1)
        self.assertEqual(self.vcn["cidr"], "10.1.0.0/16")

    def test_subnets_resolved_via_configuration_and_ocids(self):
        subnets = {s["name"]: s for s in self.vcn["subnets"]}
        self.assertEqual(set(subnets), {"sn-web", "sn-app", "sn-data"})   # vcn_id unknown -> configuration refs
        self.assertEqual((subnets["sn-web"]["tier"], subnets["sn-web"]["public"]), ("lb", True))
        self.assertEqual((subnets["sn-app"]["tier"], subnets["sn-app"]["public"]), ("app", False))
        self.assertEqual(subnets["sn-data"]["tier"], "data")                # vcn_id known as OCID -> id index

    def test_items_with_indexed_addresses(self):
        app = find_subnet(self.vcn, "sn-app")["items"]
        self.assertEqual([i["address"] for i in app], ["oci_core_instance.app[0]", "oci_core_instance.app[1]"])
        self.assertEqual(app[0]["label"], "app-0")
        self.assertEqual(app[0]["metadata"]["shape"], "VM.Standard.E4.Flex")
        self.assertEqual(app[0]["metadata"]["availability_domain"], "AD-1")
        web = find_subnet(self.vcn, "sn-web")["items"]
        self.assertEqual([(i["icon"], i["address"]) for i in web],
                         [("load_balancer", "oci_load_balancer_load_balancer.web")])   # subnet_ids via configuration
        data = find_subnet(self.vcn, "sn-data")["items"]
        self.assertEqual([(i["icon"], i["label"]) for i in data], [("mysql", "mysql-app")])
        self.assertEqual(data[0]["metadata"]["shape_name"], "MySQL.VM.Standard.E4.1.8GB")

    def test_module_resources_and_gateway(self):
        svc = {i["address"]: i for i in self.vcn["services"]}
        self.assertEqual(set(svc), {"module.storage.oci_objectstorage_bucket.logs",
                                    "module.storage.module.nested.oci_kms_vault.main"})
        self.assertEqual(svc["module.storage.oci_objectstorage_bucket.logs"]["label"], "plan-logs")
        self.assertEqual([(g["type"], g["label"]) for g in self.vcn["gateways"]], [("igw", "igw-plan")])

    def test_explicit_backend_edges_use_index_matching(self):
        edges = {(e["source"], e["target"]): e for e in self.model["edges"]}
        for idx in (0, 1):
            e = edges[("oci_load_balancer_load_balancer.web", f"oci_core_instance.app[{idx}]")]
            self.assertEqual((e["label"], e["kind"], e["inferred"]), ("8080", "data", False))
            e = edges[(f"oci_core_instance.app[{idx}]", "oci_mysql_mysql_db_system.db")]
            self.assertEqual((e["label"], e["inferred"]), ("3306", True))
        self.assertEqual(len(edges), 4)

    def test_tags_and_data_sources_do_not_leak(self):
        dump = json.dumps(self.model)
        # 6.5: tags are kept in item["tags"] now; what must never happen is a
        # tag value turning into a caption.
        self.assertNotIn('"label": "tag-must-not-leak"', dump)
        self.assertNotIn("oci_identity_availability_domains", dump)

    def test_plan_json_indexed_instances_get_their_vnic_attachment_nsg(self):
        """A45: _build_vnic_nsgs must resolve instance_id across count indices in plan JSON."""
        model = pt.parse_show_json(FIXTURES / "plan.json", "plan")
        items = {i["address"]: i for v in model["vcns"] for s in v["subnets"] for i in s["items"]}
        for addr in ("oci_core_instance.app[0]", "oci_core_instance.app[1]"):
            self.assertIn(addr, items)
            self.assertEqual([n["name"] for n in items[addr].get("nsgs") or []], ["nsg-mgmt"], addr)

    def test_state_mode_uses_values_root_module(self):
        plan = json.loads((FIXTURES / "plan.json").read_text())
        state = {"format_version": "1.0", "values": plan["planned_values"]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps(state))
            model = pt.parse_show_json(path)                                 # mode auto-detected
        self.assertEqual(model["source"]["mode"], "state")
        self.assertIsNone(model["region"])                                   # no configuration block in state
        self.assertEqual(model["vcns"][0]["name"], "vcn-plan")
        # without configuration refs only the OCID-linked subnet stays attached; the others fall back to the single VCN
        self.assertEqual({s["name"] for s in model["vcns"][0]["subnets"]}, {"sn-web", "sn-app", "sn-data"})
        self.assertEqual(pt.validate_model(model, BUILDER_ICONS), [])

    def test_invalid_json_raises_input_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json")
            with self.assertRaises(pt.InputError):
                pt.parse_show_json(path)
            path.write_text("[1, 2]")
            with self.assertRaises(pt.InputError):
                pt.parse_show_json(path)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class CliTests(unittest.TestCase):
    def run_cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                              cwd=str(cwd or FIXTURES), timeout=60)

    def test_help(self):
        proc = self.run_cli("-h")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("usage", proc.stdout.lower())

    def test_hcl_dir_prints_model_json(self):
        proc = self.run_cli(str(FIXTURES / "three_tier"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        model = json.loads(proc.stdout)
        self.assertEqual(model["subject"], "vcn-shop")
        self.assertIn("vcn-shop: 1 VCN(s), 3 subnet(s)", proc.stderr)

    def test_plan_json_flag(self):
        proc = self.run_cli("--plan-json", str(FIXTURES / "plan.json"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["source"]["mode"], "plan")

    def test_state_json_with_tf_dir_for_region(self):
        plan = json.loads((FIXTURES / "plan.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"values": plan["planned_values"]}))
            proc = self.run_cli(str(FIXTURES / "three_tier"), "--state-json", str(path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        model = json.loads(proc.stdout)
        self.assertEqual(model["source"]["mode"], "state")
        self.assertEqual(model["region"], "eu-frankfurt-1")                  # from the HCL provider block

    def test_out_writes_file_and_keeps_stdout_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "model.json"
            proc = self.run_cli(str(FIXTURES / "three_tier"), "--out", str(out))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(json.loads(out.read_text())["subject"], "vcn-shop")
        self.assertIn("Wrote", proc.stderr)

    def test_vcn_filter(self):
        proc = self.run_cli(str(FIXTURES / "tfvars_map"), "--vcn", "VCN-HUB")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        model = json.loads(proc.stdout)
        self.assertEqual([v["name"] for v in model["vcns"]], ["vcn-hub"])
        proc = self.run_cli(str(FIXTURES / "tfvars_map"), "--vcn", "nope")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Available: vcn-hub, vcn-spoke-app", proc.stderr)

    def test_no_inferred_edges_flag_keeps_reference_backed_edges(self):
        """A39: the hub_spoke fixture keeps exactly its Local Peering edge under the flag."""
        proc = self.run_cli(str(FIXTURES / "hub_spoke"), "--no-inferred-edges")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        edges = json.loads(proc.stdout)["edges"]
        self.assertEqual([(e["label"], e["inferred"]) for e in edges], [("Local Peering", False)])
        self.assertEqual((edges[0]["source"], edges[0]["target"]),
                         ("oci_core_local_peering_gateway.hub", "oci_core_local_peering_gateway.spoke"))

    def test_bad_paths_exit_2(self):
        proc = self.run_cli(str(FIXTURES / "does_not_exist"))
        self.assertEqual((proc.returncode, proc.stdout), (2, ""))
        self.assertIn("does not exist", proc.stderr)
        proc = self.run_cli("--plan-json", str(FIXTURES / "missing.json"))
        self.assertEqual(proc.returncode, 2)
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("nope")
            proc = self.run_cli("--plan-json", str(bad))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("cannot read", proc.stderr)

    def test_nothing_recognised_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "main.tf").write_text('provider "oci" {\n  region = "us-ashburn-1"\n}\n')
            proc = self.run_cli(tmp, cwd=tmp)
        self.assertEqual((proc.returncode, proc.stdout), (1, ""))
        self.assertIn("No OCI resources recognised", proc.stderr)

    def test_main_in_process(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = pt.main([str(FIXTURES / "three_tier")])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["vcns"][0]["name"], "vcn-shop")


if __name__ == "__main__":
    unittest.main()
