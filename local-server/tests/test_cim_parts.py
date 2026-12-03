from collections import Counter
from pathlib import Path

import pytest

from cimhelper import CIMHelper

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "WA-AK-01_1-0-0"  # Grid Kitchen sample, kept untracked
LEGACY = REPO / "models" / "CIM" / "IEEE13.xml"

needs_sample = pytest.mark.skipif(not SAMPLE.is_dir(), reason="WA-AK-01 sample not present")


def _load(paths):
    gjs, details = CIMHelper().cim_to_gjs(filepaths=[str(p) for p in paths])
    assert len(gjs) == 1
    (feeder_id, model), = gjs.items()
    objects = model["objects"]
    node_ids = {o["attributes"]["id"] for o in objects if o["elementType"] == "node"}
    dangling = [
        o for o in objects
        if o["elementType"] == "edge"
        and (o["attributes"].get("from") not in node_ids or o["attributes"].get("to") not in node_ids)
    ]
    assert not dangling
    assert details[feeder_id]
    return feeder_id, Counter(o["objectType"] for o in objects)


@needs_sample
def test_xml_and_jsonld_parts_give_the_same_feeder():
    xml_id, xml_counts = _load(sorted((SAMPLE / "xml").glob("*.xml")))
    jsonld_id, jsonld_counts = _load(sorted((SAMPLE / "jsonld").glob("*.jsonld")))

    assert xml_id == jsonld_id
    assert xml_counts == jsonld_counts
    for object_type in ("connectivity_node", "load", "transformer", "switch"):
        assert xml_counts[object_type] > 0


@needs_sample
def test_mixed_part_formats_are_rejected():
    with pytest.raises(ValueError):
        CIMHelper().cim_to_gjs(
            filepaths=[str(SAMPLE / "xml" / "reference.xml"), str(SAMPLE / "jsonld" / "reference.jsonld")]
        )


@pytest.mark.skipif(not LEGACY.is_file(), reason="IEEE13 sample not present")
@needs_sample
def test_single_file_cim_still_parses_after_a_parts_load():
    _load(sorted((SAMPLE / "jsonld").glob("*.jsonld")))
    feeder_id, counts = _load([LEGACY])
    assert feeder_id == "IEEE13.xml"
    assert counts["connectivity_node"] > 0


REGULATED = REPO / "WA-AQ-03_1-0-0"  # Grid Kitchen sample with 3 regulator banks, kept untracked


@pytest.mark.skipif(not REGULATED.is_dir(), reason="WA-AQ-03 sample not present")
def test_voltage_regulators_are_drawn_as_one_edge_per_bank():
    gjs, _ = CIMHelper().cim_to_gjs(filepaths=[str(p) for p in sorted((REGULATED / "jsonld").glob("*.jsonld"))])
    (objects,) = (model["objects"] for model in gjs.values())
    regulators = [o for o in objects if o["objectType"] == "regulator"]
    assert len(regulators) == 3
    for regulator in regulators:
        assert {"AN", "BN", "CN"} <= regulator["attributes"].keys()

    # The regulators join the feeder into one connected graph
    parent = {}
    def root(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x
    for o in objects:
        if o["elementType"] == "edge":
            parent[root(o["attributes"]["from"])] = root(o["attributes"]["to"])
        else:
            root(o["attributes"]["id"])
    assert len({root(x) for x in list(parent)}) == 1


@needs_sample
def test_connected_areas_tag_every_object_with_its_area_chain():
    gjs, _ = CIMHelper().cim_to_gjs(filepaths=[str(p) for p in sorted((SAMPLE / "jsonld").glob("*.jsonld"))])
    (objects,) = (model["objects"] for model in gjs.values())
    chains = {
        tuple((d["dist_area_type"], d["dist_area_name"]) for d in o["attributes"].get("dist_areas", []))
        for o in objects
    }
    feeder = (("Distribution Area", "AT"), ("Substation Service Area", "AK"), ("Feeder", "AK-01"))
    assert chains == {feeder, feeder[:2]}
