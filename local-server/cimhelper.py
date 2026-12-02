import json
import os
import re
import threading
from dataclasses import fields, is_dataclass
from urllib.parse import urlsplit

import cimgraph.data_profile.cimhub_2023 as cim
import cimgraph.utils as cim_utils
from cimgraph.databases.blazegraph.blazegraph import BlazegraphConnection
from cimgraph.databases.fileparsers.json_ld_parser import JSONLDFile
from cimgraph.databases.fileparsers.xml_parser import XMLFile
from cimgraph.models.feeder_model import FeederModel
from SPARQLWrapper import JSON as SPARQL_JSON
from SPARQLWrapper import POST as SPARQL_POST
from SPARQLWrapper import SPARQLWrapper

import cimgraph_patch

# Speeds up cimgraph's edge construction — see cimgraph_patch for what it
# replaces and why it is safe. Byte-identical output; set GLIMPSE_CIMGRAPH_PATCH=0
# to run on the library's own implementation instead.
cimgraph_patch.apply()

def _env_default(name: str, value: str) -> None:
    if not os.environ.get(name, "").strip():
        os.environ[name] = value

def _gridappsd_host() -> str:
    """Host part of GRIDAPPSD_ADDRESS — a bare hostname or a URI like
    tcp://broker:61613 — falling back to localhost."""
    address = os.environ.get("GRIDAPPSD_ADDRESS", "").strip()
    if not address:
        return "localhost"
    parsed = urlsplit(address if "//" in address else f"//{address}")
    return parsed.hostname or "localhost"

_blazegraph_host = _gridappsd_host()
_env_default("CIMG_CIM_PROFILE", "cimhub_2023")
_env_default("CIMG_URL", f"http://{_blazegraph_host}:8889/bigdata/namespace/kb/sparql")
_env_default("CIMG_DATABASE", "powergridmodel")
_env_default("CIMG_HOST", _blazegraph_host)
_env_default("CIMG_PORT", "61613")
_env_default("CIMG_USERNAME", "test_app_user")
_env_default("CIMG_PASSWORD", "4Test")
_env_default("CIMG_NAMESPACE", "http://iec.ch/TC57/CIM100#")
_env_default("CIMG_IEC61970_301", "8")
_env_default("CIMG_USE_UNITS", "False")
# Restored before each Blazegraph / single-file load; part-file models switch to their own profile.
_LEGACY_ENV = {k: os.environ[k] for k in ("CIMG_CIM_PROFILE", "CIMG_USE_UNITS")}
_PROFILE_RE = re.compile(r"CIM-Profiles/([\w.-]+)/")


def _declared_profile(path: str) -> str | None:
    """Profile a Grid Kitchen part file names in its header (XML conformsTo / JSON-LD @context)."""
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        match = _PROFILE_RE.search(f.read(4096))
    return match.group(1) if match else None

SPARQL_QUERY_TIMEOUT = int(os.environ.get("GLIMPSE_SPARQL_TIMEOUT", "120"))
SPARQL_MAX_CONCURRENT = int(os.environ.get("GLIMPSE_SPARQL_MAX_CONCURRENT", "4"))


class SafeBlazegraphConnection(BlazegraphConnection):
    def __init__(self):
        self._query_slots = threading.BoundedSemaphore(SPARQL_MAX_CONCURRENT)
        super().__init__()

    def _run_query(self, message: str):
        wrapper = SPARQLWrapper(self.url)
        wrapper.setReturnFormat(SPARQL_JSON)
        wrapper.setMethod(SPARQL_POST)
        wrapper.setTimeout(SPARQL_QUERY_TIMEOUT)
        wrapper.setQuery(message)
        with self._query_slots:
            return wrapper.query()

    def _execute_raw_query(self, query_message: str):
        return self._run_query(query_message).convert()

    def _update_raw(self, update_message: str):
        return self._run_query(update_message)


# By class name so the check works for whichever profile a model was loaded with
UNDERGROUND_INFO = {"ConcentricNeutralCableInfo", "TapeShieldCableInfo", "CableInfo"}

SWITCH_TYPES = [
    cim.Breaker,
    cim.Fuse,
    cim.Switch,
    cim.Sectionaliser,
    cim.LoadBreakSwitch,
    cim.Disconnector,
    cim.Recloser,
]

# Single-terminal equipment drawn as a node, by CIM class -> objectType
EQUIPMENT_NODE_TYPES = {
    "RotatingMachine": "diesel_dg",
    "SynchronousMachine": "diesel_dg",
    "AsynchronousMachine": "diesel_dg",
    "EnergySource": "diesel_dg",
    "ShuntCompensator": "capacitor",
    "LinearShuntCompensator": "capacitor",
    "SeriesCompensator": "capacitor",
    "PowerElectronicsConnection": "inverter_dyn",
    "EnergyConsumer": "load",
    "ConformLoad": "load",
    "NonConformLoad": "load",
}

# Reference fields summarized (list length or referenced name) in _add_attributes
DENSE_FIELDS = {
    "ConnectivityNode",
    "ConductingEquipment",
    "ConnectivityNodeContainer",
    "Location",
    "PowerElectronicsConnection",
    "PerLengthImpedance",
    "PowerTransformer",
    "TransformerEnds",
    "BaseVoltage",
    "VoltageLevel",
    "TransformerTankInfo",
    "LoadResponse",
    "RegulatingControl",
    "GeneratingUnit",
    "WireSpacingInfo",
}


# Current CIM network model - this holds the main graph data
class CIMHelper:
    def __init__(self) -> None:
        self.release()

    def release(self) -> None:
        self.active_measurement_map: dict = {"Discrete": {}, "Analog": {}}
        self.FEEDERS: dict[str, FeederModel] = {}
        # feeder_id -> { member mRID: ancestry record } (see _build_*_area_map)
        self.area_maps: dict[str, dict] = {}
        # feeder_id -> { mRID: {"name", "objectType", "elementType"} }
        self.object_index: dict[str, dict] = {}
        # feeder_id -> { normalized id: CIM object }; see _build_mrid_index.
        self._mrid_indexes: dict[str, dict] = {}

    def _instances(self, feeder_id: str, class_name: str):
        """Objects of a CIM class by name, in whichever profile the feeder was loaded with."""
        feeder = self.FEEDERS[feeder_id]
        cim_class = getattr(feeder.cim, class_name, None)
        return feeder.graph.get(cim_class, {}).values() if cim_class else ()

    def classify_line(self, line: object) -> str:
        # Gather WireInfo objects from every phase of this segment
        infos = []
        for phs in line.ACLineSegmentPhases or []:
            if phs.WireInfo is not None:
                infos.append(phs.WireInfo)

        # Fallback: check Assets/AssetInfo if phases aren't populated
        if not infos:
            for asset in getattr(line, "Assets", None) or []:
                if getattr(asset, "AssetInfo", None) is not None:
                    infos.append(asset.AssetInfo)

        if not infos:
            return "overhead_line"  # or "unknown" — pick a default

        if any(type(i).__name__ in UNDERGROUND_INFO for i in infos):
            return "underground_line"
        if any(type(i).__name__ == "OverheadWireInfo" for i in infos):
            return "overhead_line"
        return "line"

    # gjs: GLIMPSE JSON Structure
    def cim_to_gjs(
        self,
        model_IDs: list[str] | None = None,
        filepaths: list[str] | None = None,
        topology_outputs: dict[str, dict] | None = None,
        progress_cb=None,
    ):
        topology_outputs = topology_outputs or {}
        # Reset once per load request (not per model) so a multi-model load
        # keeps every FeederModel available for object lookups and exports.
        self.release()
        gjs: dict[str, dict] = {}
        object_details: dict[str, dict] = {}

        if model_IDs is not None:
            for id in model_IDs:
                objects, object_details[id] = self._parse_model(
                    model_id=id,
                    topology_json=topology_outputs.get(id),
                    progress_cb=progress_cb,
                )
                gjs[id] = {"objects": objects}
        elif filepaths is not None:
            # Part files (Grid Kitchen XML / JSON-LD) together make one feeder model;
            # any other file is a whole model on its own, as before.
            profiles = {path: _declared_profile(path) for path in filepaths}
            parts = [p for p in filepaths if profiles[p] or p.lower().endswith(".jsonld")]
            if parts:
                if len({os.path.splitext(p)[1].lower() for p in parts}) > 1:
                    raise ValueError(
                        "Upload one format of a feeder's part files: all .xml or all .jsonld."
                    )
                profile = next((profiles[p] for p in parts if profiles[p]), "cim18v17")
                objects, details, feeder_id = self._parse_model(
                    part_paths=parts, profile=profile
                )
                gjs[feeder_id] = {"objects": objects}
                object_details[feeder_id] = details
            for path in (p for p in filepaths if p not in parts):
                filename = os.path.basename(path)
                objects, object_details[filename] = self._parse_model(
                    filepath=path, topology_json=topology_outputs.get(filename)
                )
                gjs[filename] = {"objects": objects}

        return gjs, object_details

    def _parse_model(
        self,
        model_id: str | None = None,
        filepath: str | None = None,
        topology_json: dict | None = None,
        progress_cb=None,
        part_paths: list[str] | None = None,
        profile: str | None = None,
    ):
        """
        Converts CIM XML to GLIMPSE JSON Structure for GLIMPSE visualization.

        Returns (objects, object_details) — see _build_object_details. With
        part_paths, also returns the feeder id the parts were loaded under.
        """
        feeder_id: str | None = None
        # Connections read CIMG_* at construction; loads are serialised by cim_load_lock.
        if part_paths:
            # cim18 profiles fail to load with units off (cimgraph set_default_bases)
            os.environ.update({"CIMG_CIM_PROFILE": profile, "CIMG_USE_UNITS": "true"})
        else:
            os.environ.update(_LEGACY_ENV)

        if part_paths:
            parser = JSONLDFile if part_paths[0].lower().endswith(".jsonld") else XMLFile
            connection = parser(part_paths)
            model = FeederModel(container=connection.cim.Feeder(), connection=connection)
            feeder_id = next(
                (f.name for f in model.graph.get(connection.cim.Feeder, {}).values() if f.name),
                os.path.splitext(os.path.basename(part_paths[0]))[0],
            )
            self.FEEDERS[feeder_id] = model
        elif model_id is not None:
            load_stages = [
                ("connectivity nodes", [cim.ConnectivityNode, cim.Terminal]),
                ("lines", [cim.ACLineSegment, cim.ACLineSegmentPhase]),
                ("transformers", [
                    cim.PowerTransformer,
                    cim.TransformerTank,
                    cim.TransformerTankEnd,
                    cim.PowerTransformerEnd,
                    cim.RatioTapChanger,
                ]),
                ("distribution areas", [
                    cim.DistributionArea,
                    cim.FeederArea,
                    cim.SwitchArea,
                    cim.SecondaryArea,
                ]),
                ("loads", [cim.EnergyConsumer, cim.ConformLoad, cim.NonConformLoad]),
                ("generation & storage", [
                    cim.RotatingMachine,
                    cim.SynchronousMachine,
                    cim.AsynchronousMachine,
                    cim.EnergySource,
                    cim.ShuntCompensator,
                    cim.LinearShuntCompensator,
                    cim.SeriesCompensator,
                    cim.PowerElectronicsConnection,
                    cim.BatteryUnit,
                ]),
                ("switches", SWITCH_TYPES),
                ("measurements", [cim.Analog, cim.Discrete]),
            ]
            total_steps = len(load_stages) + 2  # + feeder graph + coordinates

            def report(stage: str, step: int):
                if progress_cb is not None:
                    progress_cb({
                        "model": model_id,
                        "stage": stage,
                        "step": step,
                        "total": total_steps,
                    })

            feeder_id = model_id
            report("feeder graph", 1)
            self.FEEDERS[feeder_id] = FeederModel(
                connection=SafeBlazegraphConnection(), container=cim.Feeder(mRID=model_id)
            )

            for index, (stage, cim_classes) in enumerate(load_stages, start=2):
                report(stage, index)
                for cim_class in cim_classes:
                    self.FEEDERS[feeder_id].get_all_edges(cim_class)

            report("coordinates", total_steps)
            cim_utils.get_all_location_data(self.FEEDERS[feeder_id])
        elif filepath is not None:
            # For regular CIM file reading without multi-feeder support
            cim_file = XMLFile(filepath)
            filename = os.path.basename(filepath)
            self.FEEDERS[filename] = FeederModel(container=cim.Feeder(), connection=cim_file)
            feeder_id = filename

        objects = []

        # Track equipment we've already emitted as a node so the same
        # single-terminal device isn't added twice if it shows up on
        # multiple connectivity nodes.
        seen_equipment: set = set()
        if topology_json:
            area_map = self._build_topology_area_map(topology_json, feeder_id)
        else:
            area_map = self._build_distribution_area_map(feeder_id)
            if not area_map and any(self._instances(feeder_id, "ConnectedArea")):
                area_map = self._build_connected_area_map(feeder_id)

        # Kept for the lifetime of the load so /api/gridappsd/agents can rebuild
        # the area hierarchy without re-querying Blazegraph.
        self.area_maps[feeder_id] = area_map

        for node in self._instances(feeder_id, "ConnectivityNode"):
            new_node = {
                "objectType": "connectivity_node",
                "elementType": "node",
                "attributes": {
                    "id": node.mRID,
                    "name": node.name if node.name else "",
                    "feeder_id": feeder_id,
                },
            }

            # Stamp the node with the feeder/switch/secondary area ids it belongs
            # to (plus a dist_areas list for the area tree and hover tooltip).
            new_node["attributes"].update(self._area_attrs(area_map.get(node.mRID)))

            coordinates = self.find_shared_coordinates(node)
            if coordinates["x"] is not None and coordinates["y"] is not None:
                new_node["attributes"]["x"] = coordinates["x"]
                new_node["attributes"]["y"] = coordinates["y"]

            for terminal in node.Terminals:
                # equipment is the actual cim object ex: ShuntCompensator
                equipment = terminal.ConductingEquipment
                if equipment is not None:
                    class_type = equipment.__class__.__name__

                    if class_type in EQUIPMENT_NODE_TYPES and equipment.mRID not in seen_equipment:
                        seen_equipment.add(equipment.mRID)
                        new_obj = {
                            "objectType": EQUIPMENT_NODE_TYPES[class_type],
                            "elementType": "node",
                            "attributes": {
                                "id": equipment.mRID,
                                "name": equipment.name if equipment.name else "",
                                "class_type": class_type,
                                "feeder_id": feeder_id,
                            },
                        }

                        new_obj["attributes"].update(self._area_attrs(area_map.get(equipment.mRID)))
                        self._add_attributes(equipment, new_obj)
                        objects.append(new_obj)

                        # Connect the equipment node to the connectivity node with an edge
                        objects.append({
                            "objectType": "line",
                            "elementType": "edge",
                            "attributes": {
                                "id": f"{node.mRID}->{terminal.mRID}",
                                "from": node.mRID,
                                "to": equipment.mRID,
                                "feeder_id": feeder_id,
                                **self._area_attrs(area_map.get(equipment.mRID)),
                            },
                        })

            self._add_attributes(node, new_node)
            objects.append(new_node)

        for line in self._instances(feeder_id, "ACLineSegment"):
            terminals = line.Terminals
            if (
                len(terminals) < 2
                or terminals[0].ConnectivityNode is None
                or terminals[1].ConnectivityNode is None
            ):
                continue

            new_edge = {
                "objectType": self.classify_line(line),
                "elementType": "edge",
                "attributes": {
                    "id": line.mRID,
                    "from": terminals[0].ConnectivityNode.mRID,
                    "to": terminals[1].ConnectivityNode.mRID,
                    "class_type": line.__class__.__name__,
                    "length": line.length,
                    "feeder_id": feeder_id,
                },
            }

            new_edge["attributes"].update(self._area_attrs(area_map.get(line.mRID)))
            self._add_attributes(line, new_edge)
            objects.append(new_edge)

        for p_transformer in self._instances(feeder_id, "PowerTransformer"):
            is_regulator = False
            new_edge = {
                "objectType": "transformer",
                "elementType": "edge",
                "attributes": {
                    "id": p_transformer.mRID,
                    "class_type": p_transformer.__class__.__name__,
                    "feeder_id": feeder_id,
                    "mRID": p_transformer.mRID,
                    "name": p_transformer.name if p_transformer.name is not None else "",
                },
            }

            for terminal in p_transformer.Terminals:
                if terminal.ConnectivityNode is None:
                    continue
                if terminal.sequenceNumber == 1:
                    new_edge["attributes"]["from"] = terminal.ConnectivityNode.mRID
                elif terminal.sequenceNumber == 2:
                    new_edge["attributes"]["to"] = terminal.ConnectivityNode.mRID

            for transformer_end in p_transformer.PowerTransformerEnd:  # windings of a transformer
                if transformer_end.RatioTapChanger is not None:
                    is_regulator = True
                    for phase in ["AN", "BN", "CN"]:
                        new_edge["attributes"][phase] = {
                            "step": transformer_end.RatioTapChanger.step,
                            "tap": transformer_end.RatioTapChanger.mRID,
                        }

                    new_edge["attributes"]["class_type"] = "regulator"
                    break

            if not is_regulator:

                for transformer_tank in p_transformer.TransformerTanks:
                    for tank_end in getattr(transformer_tank, "TransformerTankEnds", None) or []:
                        phase = getattr(getattr(tank_end, "orderedPhases", None), "value", None)
                        if phase in ("AN", "BN", "CN"):
                            if tank_end.RatioTapChanger is not None:
                                is_regulator = True
                                new_edge["attributes"]["class_type"] = "regulator"
                                new_edge["attributes"][phase] = {
                                    "step": tank_end.RatioTapChanger.step,
                                    "tap": tank_end.RatioTapChanger.mRID,
                                }

            if is_regulator:
                new_edge["objectType"] = "regulator"
            new_edge["attributes"].update(self._area_attrs(area_map.get(p_transformer.mRID)))
            objects.append(new_edge)

        # cim18 profiles model each regulator phase as its own VoltageRegulator; draw the
        # phases between the same two buses as one regulator edge.
        regulator_banks: dict = {}
        for regulator in self._instances(feeder_id, "VoltageRegulator"):
            buses = {t.sequenceNumber: t.ConnectivityNode for t in regulator.Terminals}
            if buses.get(1) is None or buses.get(2) is None:
                continue
            bank = regulator_banks.setdefault((buses[1].mRID, buses[2].mRID), {
                "objectType": "regulator",
                "elementType": "edge",
                "attributes": {
                    "id": regulator.mRID,
                    "from": buses[1].mRID,
                    "to": buses[2].mRID,
                    "class_type": "regulator",
                    "feeder_id": feeder_id,
                    "mRID": regulator.mRID,
                    "name": regulator.name or "",
                    **self._area_attrs(area_map.get(regulator.mRID)),
                },
            })
            for end in regulator.AutoTransformerEnd or []:
                phase = getattr(end.phase, "value", None)
                if phase and end.RatioTapChanger is not None:
                    bank["attributes"][phase] = {
                        "step": end.RatioTapChanger.step,
                        "tap": end.RatioTapChanger.mRID,
                    }
        objects.extend(regulator_banks.values())

        for cim_type in SWITCH_TYPES:
            for switch_obj in self._instances(feeder_id, cim_type.__name__):
                switch_terminals = switch_obj.Terminals
                if (
                    len(switch_terminals) < 2
                    or switch_terminals[0].ConnectivityNode is None
                    or switch_terminals[1].ConnectivityNode is None
                ):
                    continue

                measurement_mrids = [
                    str(m.mRID) for m in (getattr(switch_obj, "Measurements", None) or []) if m.mRID
                ]
                normal_open = bool(switch_obj.normalOpen)
                switch_status = bool(switch_obj.open) if switch_obj.open is not None else normal_open
                rated_current = (
                    str(switch_obj.ratedCurrent) if switch_obj.ratedCurrent is not None else None
                )

                new_edge = {
                    "objectType": "switch",
                    "elementType": "edge",
                    "attributes": {
                        "id": switch_obj.mRID,
                        "from": switch_terminals[0].ConnectivityNode.mRID,
                        "to": switch_terminals[1].ConnectivityNode.mRID,
                        "class_type": switch_obj.__class__.__name__,
                        "normalStatus": "OPEN" if normal_open else "CLOSED",
                        "open": switch_status,
                        "ratedCurrent": rated_current,
                        "measurement_mrids": measurement_mrids,
                        "feeder_id": feeder_id,
                    },
                }

                if getattr(switch_obj, "breakingCapacity", None) is not None:
                    new_edge["attributes"]["breakingCapacity"] = str(switch_obj.breakingCapacity)

                new_edge["attributes"].update(self._area_attrs(area_map.get(switch_obj.mRID)))
                self._add_attributes(switch_obj, new_edge)
                objects.append(new_edge)

        for battery in self._instances(feeder_id, "BatteryUnit"):
            new_battery = {
                "objectType": "battery",
                "elementType": "node",
                "attributes": {
                    "id": battery.mRID,
                    "name": battery.name,
                    "class_type": battery.__class__.__name__,
                    "feeder_id": feeder_id,
                },
            }

            battery_area_attrs = self._area_attrs(area_map.get(battery.mRID))
            new_battery["attributes"].update(battery_area_attrs)
            self._add_attributes(battery, new_battery)
            objects.append(new_battery)

            pec = battery.PowerElectronicsConnection
            if pec is None or len(pec.Terminals) < 1 or pec.Terminals[0].ConnectivityNode is None:
                continue

            from_id = pec.Terminals[0].ConnectivityNode.mRID
            to_id = battery.mRID

            new_edge = {
                "objectType": "line",
                "elementType": "edge",
                "attributes": {
                    "id": f"{from_id}->{to_id}",
                    "from": from_id,
                    "to": to_id,
                    "feeder_id": feeder_id,
                    **battery_area_attrs,
                },
            }
            objects.append(new_edge)

        # Build measurement map: measurement MRID -> equipment info
        # This is used to map simulation output measurements to CIM objects.
        self._build_measurement_map(feeder_id)
        self.object_index[feeder_id] = {
            obj["attributes"]["id"]: {
                "name": obj["attributes"].get("name", ""),
                "objectType": obj["objectType"],
                "elementType": obj["elementType"],
                "class_type": obj["attributes"].get("class_type", ""),
                "phases": str(obj["attributes"].get("phases", "")),
            }
            for obj in objects
            if obj.get("attributes", {}).get("id")
        }

        details = self._build_object_details(feeder_id, objects)
        return (objects, details, feeder_id) if part_paths else (objects, details)

    def _build_object_details(self, feeder_id: str, objects: list) -> dict:
        if self.FEEDERS.get(feeder_id) is None:
            return {}

        details: dict[str, dict] = {}
        for obj in objects:
            mrid = obj.get("attributes", {}).get("id")
            if not mrid or mrid in details or "->" in str(mrid):
                continue
            cim_obj = self.resolve_object(feeder_id, mrid)
            if cim_obj is None:
                continue
            details[mrid] = self._object_to_detail(cim_obj)

        return details

    def _area_attrs(self, record: dict | None) -> dict:
        if not record:
            return {}

        if "dist_areas" in record:  # already the full ancestry (_build_connected_area_map)
            return dict(record)

        attrs = dict(record)
        dist_areas = []
        for level, type_name in (
            ("feeder_area", "FeederArea"),
            ("switch_area", "SwitchArea"),
            ("secondary_area", "SecondaryArea"),
        ):
            area_id = record.get(f"{level}_id")
            if area_id:
                dist_areas.append({
                    "dist_area_type": type_name,
                    "dist_area_id": area_id,
                    "dist_area_name": record.get(f"{level}_name", ""),
                })
        attrs["dist_areas"] = dist_areas
        return attrs

    @staticmethod
    def _uuid_tail(mrid) -> str:
        return str(mrid).split("-")[-1]

    def _build_distribution_area_map(self, feeder_id: str) -> dict:
        area_by_mrid: dict = {}

        for feeder_area in self._instances(feeder_id, "FeederArea"):
            feeder_ctx = {
                "feeder_area_id": feeder_area.mRID,
                "feeder_area_name": feeder_area.name or self._uuid_tail(feeder_area.mRID),
            }
            self._tag_cim_area_members(feeder_area, feeder_ctx, area_by_mrid)

            for switch_area in getattr(feeder_area, "SwitchAreas", None) or []:
                switch_ctx = {
                    **feeder_ctx,
                    "switch_area_id": switch_area.mRID,
                    "switch_area_name": switch_area.name or self._uuid_tail(switch_area.mRID),
                }
                self._tag_cim_area_members(switch_area, switch_ctx, area_by_mrid)

                for secondary_area in getattr(switch_area, "SecondaryAreas", None) or []:
                    secondary_ctx = {
                        **switch_ctx,
                        "secondary_area_id": secondary_area.mRID,
                        "secondary_area_name": secondary_area.name
                        or self._uuid_tail(secondary_area.mRID),
                    }
                    self._tag_cim_area_members(secondary_area, secondary_ctx, area_by_mrid)

        return area_by_mrid

    def _build_connected_area_map(self, feeder_id: str) -> dict:
        """CIM18 models: each bus and device's ConnectedArea ancestry, read from the
        container it sits in. A Feeder stands in for its feeder area (which has no
        members), nested in the area holding its head bus; a Substation's buses go in
        the area of the feeders it energizes."""
        chains: dict = {}

        def chain(container) -> list:
            if container is None:
                return []
            key = id(container)
            if key in chains:
                return chains[key]
            chains[key] = []  # stops a containment cycle
            class_name = type(container).__name__
            if class_name == "Substation":
                feeders = getattr(container, "NormalEnergizedFeeder", None) or []
                chains[key] = chain(feeders[0])[:-1] if feeders else []
                return chains[key]
            if class_name == "ConnectedArea":
                parent = chain(container.ContainedWithin)
                kind = getattr(container.kind, "value", "") or "connectedArea"
                area_type = re.sub(r"(?=[A-Z])", " ", kind).title()  # "Substation Service Area"
            elif class_name == "Feeder":
                heads = container.NormalHeadTerminal
                heads = heads if isinstance(heads, list) else [heads]
                head_bus = next((t.ConnectivityNode for t in heads if t and t.ConnectivityNode), None)
                parent = chain(head_bus.ConnectivityNodeContainer) if head_bus else []
                area_type = "Feeder"
            else:
                return []
            chains[key] = parent + [{
                "dist_area_type": area_type,
                "dist_area_id": container.mRID,
                "dist_area_name": container.name or container.mRID,
            }]
            return chains[key]

        area_by_mrid: dict = {}
        for instances in self.FEEDERS[feeder_id].graph.values():
            for obj in instances.values():
                container = getattr(obj, "ConnectivityNodeContainer", None) or getattr(
                    obj, "EquipmentContainer", None
                )
                areas = chain(container)
                if areas:
                    area_by_mrid[obj.mRID] = {"dist_areas": areas}
        return area_by_mrid

    def _tag_cim_area_members(self, area, context: dict, area_by_mrid: dict) -> None:
        """Stamp the ancestry context onto every mRID a CIM area object reaches."""
        mrids: set = set()

        for equipment in getattr(area, "ContainedEquipment", None) or []:
            mrids.add(equipment.mRID)  # the equipment itself (edge / equipment-node)
            for terminal in getattr(equipment, "Terminals", None) or []:
                cn = terminal.ConnectivityNode
                if cn is not None:
                    mrids.add(cn.mRID)

        for terminal in getattr(area, "BoundaryTerminals", None) or []:
            cn = terminal.ConnectivityNode
            if cn is not None:
                mrids.add(cn.mRID)

        for mrid in mrids:
            area_by_mrid.setdefault(mrid, {}).update(context)

    @staticmethod
    def _norm_mrid(mrid) -> str:
        """Normalize an mRID for dict-key comparison (case + legacy '_' prefix)."""
        return str(mrid).lstrip("_").lower()

    def _build_mrid_index(self, feeder_id: str) -> dict:
        cached = self._mrid_indexes.get(feeder_id)
        if cached is not None:
            return cached

        index: dict = {}
        graph = self.FEEDERS[feeder_id].graph
        # mRID first and allowed to overwrite, preserving the resolution this
        # index had when it only held mRIDs; `identifier` then fills gaps only,
        # so an alias can never displace an object already registered.
        for instances in graph.values():
            for obj in instances.values():
                mrid = getattr(obj, "mRID", None)
                if mrid:
                    index[self._norm_mrid(mrid)] = obj
        for instances in graph.values():
            for obj in instances.values():
                identifier = getattr(obj, "identifier", None)
                if identifier:
                    index.setdefault(self._norm_mrid(identifier), obj)

        self._mrid_indexes[feeder_id] = index
        return index

    def resolve_object(self, feeder_id: str, uuid) -> object | None:
        """The CIM instance for an id, or None. Never touches SPARQL or the XML."""
        feeder = self.FEEDERS.get(feeder_id)
        if feeder is None or not uuid:
            return None
        return self._build_mrid_index(feeder_id).get(self._norm_mrid(uuid))

    def _lookup_mrid(self, feeder_id: str, mrid_index: dict, mrid) -> object | None:
        """Resolve an mRID via the in-memory index; fall back to a live
        get_object query only for references the bulk load didn't cover."""
        if not mrid:
            return None
        obj = mrid_index.get(self._norm_mrid(mrid))
        if obj is not None:
            return obj
        try:
            return self.FEEDERS[feeder_id].get_object(mrid)
        except Exception:
            return None

    def _resolve_area_name(self, feeder_id: str, area_mrid: str, mrid_index: dict) -> str:
        obj = self._lookup_mrid(feeder_id, mrid_index, area_mrid)
        return getattr(obj, "name", None) or self._uuid_tail(area_mrid)

    def _build_topology_area_map(self, topology_json: dict, feeder_id: str) -> dict:
        area_by_mrid: dict = {}
        distribution_area = (topology_json or {}).get("DistributionArea", {})

        mrid_index = self._build_mrid_index(feeder_id)

        for substation in distribution_area.get("Substations", []) or []:
            for feeder in substation.get("NormalEnergizedFeeder", []) or []:
                feeder_area = feeder.get("FeederArea")
                if not feeder_area:
                    continue

                feeder_ctx = self._topology_area_context(
                    feeder_area, feeder_id, "feeder_area", mrid_index
                )
                self._tag_topology_area_members(
                    feeder_area, feeder_ctx, feeder_id, area_by_mrid, mrid_index
                )

                for switch_area in feeder_area.get("SwitchAreas", []) or []:
                    switch_ctx = {
                        **feeder_ctx,
                        **self._topology_area_context(
                            switch_area, feeder_id, "switch_area", mrid_index
                        ),
                    }
                    self._tag_topology_area_members(
                        switch_area, switch_ctx, feeder_id, area_by_mrid, mrid_index
                    )

                    for secondary_area in switch_area.get("SecondaryAreas", []) or []:
                        secondary_ctx = {
                            **switch_ctx,
                            **self._topology_area_context(
                                secondary_area, feeder_id, "secondary_area", mrid_index
                            ),
                        }
                        self._tag_topology_area_members(
                            secondary_area, secondary_ctx, feeder_id, area_by_mrid, mrid_index
                        )

        return area_by_mrid

    def _topology_area_context(
        self, area: dict, feeder_id: str, level: str, mrid_index: dict
    ) -> dict:
        """Build the {<level>_id, <level>_name} pair for one topology-area dict."""
        area_id = area.get("@id")
        if not area_id:
            return {}
        return {
            f"{level}_id": area_id,
            f"{level}_name": self._resolve_area_name(feeder_id, area_id, mrid_index),
        }

    def _tag_topology_area_members(
        self, area: dict, context: dict, feeder_id: str, area_by_mrid: dict, mrid_index: dict
    ) -> None:
        """Stamp the ancestry context onto every mRID a topology-area dict reaches."""
        mrids: set = set()

        # Equipment: tag the equipment's own mRID (edges / equipment-nodes) and the
        # connectivity nodes on its terminals.
        for key in ("AddressableEquipment", "UnaddressableEquipment"):
            for entry in area.get(key, []) or []:
                equipment = self._lookup_mrid(feeder_id, mrid_index, entry.get("@id"))
                if equipment is None:
                    continue
                mrids.add(equipment.mRID)
                for terminal in getattr(equipment, "Terminals", None) or []:
                    cn = terminal.ConnectivityNode
                    if cn is not None:
                        mrids.add(cn.mRID)

        # BoundaryTerminals -> ConnectivityNode
        for entry in area.get("BoundaryTerminals", []) or []:
            terminal = self._lookup_mrid(feeder_id, mrid_index, entry.get("@id"))
            if terminal is None:
                continue
            cn = getattr(terminal, "ConnectivityNode", None)
            if cn is not None:
                mrids.add(cn.mRID)

        for mrid in mrids:
            area_by_mrid.setdefault(mrid, {}).update(context)

    def _build_measurement_map(self, feeder_id: str) -> None:
        for measurement_type in ("Analog", "Discrete"):
            for measurement in self._instances(feeder_id, measurement_type):
                if not measurement.mRID:
                    continue

                # Analog or Discrete
                measurement_class = measurement.__class__.__name__

                entry = {
                    "measurement_mrid": measurement.mRID,
                    "name": measurement.name if measurement.name else "",
                    "measurement_type": measurement.measurementType,
                    "phases": str(measurement.phases) if measurement.phases else "",
                    "measurement_class": measurement_class
                }

                # Link to conducting equipment via Terminal
                if measurement.Terminal and measurement.Terminal.ConductingEquipment:
                    equipment = measurement.Terminal.ConductingEquipment
                    entry["conducting_equipment_mrid"] = str(equipment.mRID) if equipment.mRID else ""
                    entry["conducting_equipment_name"] = equipment.name if equipment.name else ""
                    entry["conducting_equipment_type"] = equipment.__class__.__name__

                if measurement.Terminal and measurement.Terminal.ConnectivityNode:
                    cn = measurement.Terminal.ConnectivityNode
                    entry["connectivity_node_mrid"] = str(cn.mRID) if cn.mRID else ""

                if measurement.PowerSystemResource and "conducting_equipment_mrid" not in entry:
                    psr = measurement.PowerSystemResource
                    entry["conducting_equipment_mrid"] = str(psr.mRID) if psr.mRID else ""
                    entry["conducting_equipment_name"] = psr.name if psr.name else ""
                    entry["conducting_equipment_type"] = psr.__class__.__name__

                self.active_measurement_map[measurement_class][measurement.mRID] = entry


    def get_measurement_catalog(self) -> list:
        catalog = []
        for measurement_class in ("Analog", "Discrete"):
            for entry in self.active_measurement_map.get(measurement_class, {}).values():
                catalog.append({
                    "measurement_mrid": entry.get("measurement_mrid", ""),
                    "measurement_type": entry.get("measurement_type", ""),
                    "equipment_name": entry.get("conducting_equipment_name", ""),
                    "equipment_type": entry.get("conducting_equipment_type", ""),
                    "phases": entry.get("phases", ""),
                })
        return catalog


    def _object_to_detail(self, obj):
        if not obj:
            return {}

        detail = {
            "identifier": str(
                getattr(obj, "identifier", getattr(obj, "mRID", "unknown"))
            ),
            "class_name": obj.__class__.__name__,
            "display_name": getattr(
                obj, "name", str(getattr(obj, "identifier", "unnamed"))
            ),
            "attributes": {},
            "associations": {},
        }

        # Get all dataclass fields if this is a dataclass
        if is_dataclass(obj):
            for field in fields(obj):
                value = getattr(obj, field.name, None)
                if value is not None:
                    if field.metadata.get("type") == "Association":
                        # This is a relationship to another object
                        if hasattr(value, "identifier"):
                            detail["associations"][field.name] = str(value.identifier)
                        else:
                            detail["associations"][field.name] = str(value)
                    else:
                        # This is a simple attribute
                        detail["attributes"][field.name] = str(value)

        return detail

    def get_cim_object(self, feeder_id: str, uuid: str):
        if feeder_id not in self.FEEDERS:
            raise KeyError(feeder_id)
        obj = self.resolve_object(feeder_id, uuid)
        if obj is None:
            return {"error": f"Object {uuid} not found"}  # 404
        return {"uuid": uuid, "object": self._object_to_detail(obj)}

    def new_bus_location(
        self,
        network: FeederModel,
        node: cim.ConnectivityNode,
        xPosition: float,
        yPosition: float,
    ):
        for terminal in node.Terminals:
            equipment = terminal.ConductingEquipment
            location = equipment.Location
            if location is None:
                name = f"${equipment.name}_location"
                location = network.cim.Location(name=name)
                equipment.Location = location
                location.PowerSystemResources.append(equipment)
                network.add_to_graph(location)

            point = network.cim.PositionPoint()
            point.sequenceNumber = terminal.sequenceNumber
            point.xPosition = xPosition
            point.yPosition = yPosition
            point.Location = location
            location.PositionPoints.append(point)
            network.add_to_graph(point)

    def export_cim_coords(
        self, feeder_id: str, new_coords_obj: list, output_path: str
    ) -> None:
        for obj in new_coords_obj:
            # cim18 mRIDs aren't UUIDs, so look up through the id index
            c_node = self.resolve_object(feeder_id, obj["mRID"])
            if c_node is None:
                raise KeyError(f"Connectivity node {obj['mRID']} not found")
            self.new_bus_location(
                network=self.FEEDERS[feeder_id],
                node=c_node,
                xPosition=obj["x"],
                yPosition=obj["y"],
            )

        # New Location/PositionPoint objects must be resolvable too.
        self._mrid_indexes.pop(feeder_id, None)
        cim_utils.get_all_data(self.FEEDERS[feeder_id])
        cim_utils.write_xml(self.FEEDERS[feeder_id], output_path)

    def find_shared_coordinates(self, cim_obj) -> dict:
        candidates = []
        for terminal in cim_obj.Terminals:
            equipment = terminal.ConductingEquipment
            if equipment is None or equipment.Location is None:
                continue

            points = [
                point
                for point in equipment.Location.PositionPoints
                if point.xPosition is not None and point.yPosition is not None
            ]
            if not points:
                continue

            points.sort(key=lambda p: p.sequenceNumber if p.sequenceNumber is not None else 0)
            point = points[0] if terminal.sequenceNumber == 1 else points[-1]

            try:
                candidates.append((float(point.xPosition), float(point.yPosition)))
            except (TypeError, ValueError):
                continue

        if not candidates:
            return {"x": None, "y": None}

        # Prefer the point where the most equipment endpoints agree; if none
        # repeat, fall back to the first terminal's endpoint.
        x, y = max(candidates, key=candidates.count)
        return {"x": x, "y": y}

    def _add_attributes(self, cim_obj, new_obj):
        for field in fields(cim_obj):
            if field.name == "identifier":
                continue

            if field.metadata.get("type") == "Attribute":  # association, aggregateof, and ofaggregate
                attribute = getattr(cim_obj, field.name)
                if field.name in DENSE_FIELDS and attribute is not None:
                    if isinstance(attribute, list):
                        new_obj["attributes"][field.name] = len(attribute)
                    else:
                        new_obj["attributes"][field.name] = str(attribute.name)
                elif attribute is not None:
                    new_obj["attributes"][field.name] = str(attribute)

    def get_mermaid(self, feeder_id: str, uuid: str) -> str:
        obj = self.resolve_object(feeder_id, uuid)
        if obj is None:
            return json.dumps({"uuid": uuid, "error": f"Object {uuid} not found"})

        try:
            mermaid_diagram = cim_utils.get_mermaid(obj)
            return json.dumps({"uuid": uuid, "mermaid": mermaid_diagram})
        except (ImportError, AttributeError):
            # Fallback: create simple mermaid diagram
            mermaid = f"graph TD\n    {uuid}[{obj.__class__.__name__}]\n"
            return json.dumps({"uuid": uuid, "mermaid": mermaid})

    def delete_cim_object(self, feeder_id: str, uuid: str) -> bool:
        feeder = self.FEEDERS[feeder_id]  # KeyError (500) for an unknown feeder
        obj = self.resolve_object(feeder_id, uuid)
        if obj is None:
            return False

        feeder.delete(obj)
        # Otherwise the cached index keeps the deleted object resolvable.
        self._mrid_indexes.pop(feeder_id, None)
        return True
