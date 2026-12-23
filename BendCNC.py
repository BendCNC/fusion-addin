#  BendCNCExport — Fusion 360 Add-in
#  Exports sheet metal bend data as .bend JSON for BendCNC,
#  to disk and/or directly to the press brake by hostname (OpenSSH scp + remote SHA-256 verification).
#
#  Installation:
#    1. Copy this folder to: %APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\
#    2. In Fusion 360: Tools → Add-Ins → BendCNCExport → Run
#    3. A "BendCNC Export" button appears in UTILITIES ? BendCNC
#
#  Usage:
#    1. Open a sheet metal part in Fusion 360
#    2. Click UTILITIES → BendCNC → BendCNC Export
#    3. In the dialog pick body, material and
#       destination (save, send to press, or both). Press settings persist in
#       %APPDATA%\BendCNCExport\settings.json.
#    4. Load the file in the BendCNC app's CAD Import tab.

import adsk.core
import adsk.fusion
import copy
import json
import os
import math
from bisect import bisect_left, bisect_right
import re
import hashlib
import time
import traceback
import zlib
from datetime import datetime, timezone

# Globals
_app = None
_ui = None
_handlers = []

COMMAND_ID = "BendCNCExport"
COMMAND_NAME = "BendCNC Export"
COMMAND_DESC = "Export sheet metal bend data for BendCNC"
COMMAND_RESOURCE_FOLDER = "resources_v2"
PANEL_ID = "BendCNCUtilitiesPanel"
PANEL_NAME = "BendCNC"
WORKSPACE_ID = "FusionSolidEnvironment"
TOOLS_TAB_ID = "ToolsTab"
SCRIPTS_PANEL_ID = "SolidScriptsAddinsPanel"
TOPOLOGY_SCHEMA_VERSION = "5.0"
ADDIN_VERSION = "1.3.5"
# Geometry-contract version validated by the Qt/Java importers; keep at 1.1.0
# until the importers accept a new value.
GENERATOR_CONTRACT_VERSION = "1.1.0"
GENERATOR_ID = "com.bendcnc.export"
GENERATOR_REVISION = "2026-08-06-compound-operation-relations-v5"


def _generator_metadata():
    """Return immutable provenance embedded in every generated .bend."""
    return {
        "id": GENERATOR_ID,
        "name": COMMAND_ID,
        "version": GENERATOR_CONTRACT_VERSION,
        "addinVersion": ADDIN_VERSION,
        "revision": GENERATOR_REVISION,
        "topologySchemaVersion": TOPOLOGY_SCHEMA_VERSION,
    }

# --------------------------------------------------------------------------- #
#  Material database
# --------------------------------------------------------------------------- #

def load_materials_db():
    """Load the material properties lookup table."""
    db_path = os.path.join(os.path.dirname(__file__), "materials_db.json")
    try:
        with open(db_path, "r") as f:
            return json.load(f)
    except Exception:
        return {"materials": {}, "_fuzzy_aliases": {}}


def lookup_material(material_name, db):
    """Find material properties by name, with fuzzy alias matching."""
    materials = db.get("materials", {})
    aliases = db.get("_fuzzy_aliases", {})

    # Direct match
    if material_name in materials:
        return materials[material_name]

    # Alias match
    if material_name in aliases:
        canonical = aliases[material_name]
        if canonical in materials:
            return materials[canonical]

    # Fuzzy substring match
    name_lower = material_name.lower()
    for key, props in materials.items():
        if key.lower() in name_lower or name_lower in key.lower():
            return props

    # Try aliases fuzzy
    for alias, canonical in aliases.items():
        if alias.lower() in name_lower or name_lower in alias.lower():
            if canonical in materials:
                return materials[canonical]

    return None


# --------------------------------------------------------------------------- #
#  Core export logic
# --------------------------------------------------------------------------- #

def cm_to_inches(cm):
    """Fusion 360 API returns all distances in centimeters."""
    return cm / 2.54


# Keep old name as alias for compatibility
def meters_to_inches(cm):
    """NOTE: Despite the name, Fusion 360 API returns cm, not meters."""
    return cm_to_inches(cm)


def radians_to_degrees(rad):
    return abs(rad) * 180.0 / math.pi


def _strip_extension(filename):
    try:
        return os.path.splitext(filename)[0]
    except Exception:
        return filename


def _normalize_name_key(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _is_generic_body_name(name):
    return bool(re.fullmatch(r"body\d*", (name or "").strip(), re.IGNORECASE))


def _build_export_display_name(design, sm_component, sm_body):
    design_name = "Unknown"
    try:
        if _app and _app.activeDocument and _app.activeDocument.name:
            design_name = _strip_extension(_app.activeDocument.name)
    except Exception:
        pass

    if design_name == "Unknown":
        try:
            design_name = sm_component.name or design.rootComponent.name
        except Exception:
            pass

    body_name = ""
    component_name = ""
    try:
        body_name = (sm_body.name or "").strip()
    except Exception:
        pass
    try:
        component_name = (sm_component.name or "").strip()
    except Exception:
        pass

    suffix = ""
    if body_name and not _is_generic_body_name(body_name):
        suffix = body_name
    elif component_name:
        suffix = component_name
    elif body_name:
        suffix = body_name

    if suffix and _normalize_name_key(suffix) != _normalize_name_key(design_name):
        return f"{design_name} - {suffix}"
    return design_name


def _native_entity(entity):
    try:
        native = getattr(entity, "nativeObject", None)
        if native is not None:
            return native
    except Exception:
        pass
    return entity


def _entity_token(entity):
    try:
        token = getattr(entity, "entityToken", None)
        if token:
            return token
    except Exception:
        pass
    return None


def _component_key(component):
    native = _native_entity(component)
    token = _entity_token(native) or _entity_token(component)
    if token:
        return f"comp:{token}"
    try:
        return f"comp:{native.name}"
    except Exception:
        return "comp:<unknown>"


def _body_key(body):
    native = _native_entity(body)
    token = _entity_token(native) or _entity_token(body)
    if token:
        return f"body:{token}"
    try:
        parent = getattr(native, "parentComponent", None)
    except Exception:
        parent = None
    try:
        return f"body:{_component_key(parent)}:{native.name}"
    except Exception:
        return "body:<unknown>"


def _entity_body(entity):
    if entity is None:
        return None
    try:
        if hasattr(entity, "isSheetMetal") and hasattr(entity, "faces"):
            return entity
    except Exception:
        pass
    try:
        body = getattr(entity, "body", None)
        if body is not None:
            return body
    except Exception:
        pass
    return None


def _entity_component(entity):
    if entity is None:
        return None
    try:
        component = getattr(entity, "component", None)
        if component is not None:
            return component
    except Exception:
        pass
    try:
        parent_component = getattr(entity, "parentComponent", None)
        if parent_component is not None:
            return parent_component
    except Exception:
        pass
    try:
        if hasattr(entity, "bRepBodies") and hasattr(entity, "occurrences"):
            return entity
    except Exception:
        pass
    return None


def _candidate_label(component_name, body_name, occurrence_name=None):
    left = (occurrence_name or component_name or "").strip()
    right = (body_name or "").strip()
    if left and right:
        return f"{left} : {right}"
    return left or right or "Unnamed sheet metal body"


def _collect_sheet_metal_candidates(design):
    root = design.rootComponent
    deduped = {}

    def add_candidate(body, component, label):
        if body is None or component is None:
            return
        try:
            if not body.isSheetMetal:
                return
        except Exception:
            return
        key = _body_key(body)
        if key in deduped:
            return
        deduped[key] = (body, component, label)

    for occ in _collection_items(root.allOccurrences):
        comp = occ.component
        occ_name = ""
        try:
            occ_name = (occ.fullPathName or "").strip()
        except Exception:
            occ_name = ""
        for body in _collection_items(comp.bRepBodies):
            add_candidate(body, comp, _candidate_label(comp.name, body.name, occ_name))

    for body in _collection_items(root.bRepBodies):
        add_candidate(body, root, _candidate_label(root.name, body.name))

    return list(deduped.values())


def _sheet_metal_bodies_in_component(component):
    bodies = []
    if component is None:
        return bodies
    seen = set()
    for body in _collection_items(getattr(component, "bRepBodies", None)):
        try:
            if not body.isSheetMetal:
                continue
        except Exception:
            continue
        key = _body_key(body)
        if key in seen:
            continue
        seen.add(key)
        bodies.append(body)
    return bodies


def _match_selection_to_candidates(entity, sm_candidates):
    if entity is None or not sm_candidates:
        return []

    selected_body = _entity_body(entity)
    if selected_body is not None:
        selected_body_key = _body_key(selected_body)
        matches = [candidate for candidate in sm_candidates if _body_key(candidate[0]) == selected_body_key]
        if matches:
            return matches

    selected_component = _entity_component(entity)
    if selected_component is not None:
        selected_component_key = _component_key(selected_component)
        matches = [candidate for candidate in sm_candidates if _component_key(candidate[1]) == selected_component_key]
        if matches:
            return matches

    return []


def _resolve_selected_sheet_metal_candidates(sm_candidates):
    if _ui is None or not sm_candidates:
        return []
    try:
        selections = _ui.activeSelections
    except Exception:
        return []

    matched = []
    seen = set()
    for selection in _collection_items(selections):
        try:
            entity = selection.entity
        except Exception:
            entity = None
        for candidate in _match_selection_to_candidates(entity, sm_candidates):
            key = _body_key(candidate[0])
            if key in seen:
                continue
            seen.add(key)
            matched.append(candidate)
    return matched


def _get_collection_count(collection):
    try:
        return collection.count
    except Exception:
        return 0


def _collection_items(collection):
    try:
        for i in range(collection.count):
            yield collection.item(i)
    except Exception:
        return


def _rule_values(rule):
    try:
        thickness_cm = rule.thickness.value
    except Exception:
        thickness_cm = None

    try:
        bend_radius_cm = rule.bendRadius.value
    except Exception:
        bend_radius_cm = None

    return thickness_cm, bend_radius_cm


def _rule_k_factor(rule):
    try:
        if rule is None:
            return None
        value = getattr(rule, "kFactor", None)
        return _coerce_numeric_value(value)
    except Exception:
        return None


def _body_sheet_metal_rule(design, sm_component, single_body):
    """The sheet metal rule the selected body uses (feature, timeline, then active rule)."""
    try:
        for feat in _collection_items(sm_component.features.sheetMetalFeatures):
            if getattr(feat, "sheetMetalRule", None):
                return feat.sheetMetalRule
    except Exception:
        pass
    try:
        for i in range(design.timeline.count):
            entity = design.timeline.item(i).entity
            try:
                if entity.parentComponent != sm_component:
                    continue
            except Exception:
                pass
            if getattr(entity, "sheetMetalRule", None):
                return entity.sheetMetalRule
    except Exception:
        pass
    if single_body:
        try:
            return design.activeSheetMetalRule
        except Exception:
            pass
    return None


def _rule_record(rule):
    if rule is None:
        return None
    thickness_cm, radius_cm = _rule_values(rule)
    rec = {"name": getattr(rule, "name", "") or "",
           "thickness_in": round(cm_to_inches(thickness_cm), 4) if thickness_cm else None,
           "radius_in": round(cm_to_inches(radius_cm), 4) if radius_cm else None,
           "kFactor": _rule_k_factor(rule)}
    return rec


def rule_mismatch_warnings(bend_data):
    """One warning per difference between the sheet metal rule (which made the flat
    pattern) and the designed folded body. A different rule gives a different size."""
    mat = (bend_data or {}).get("material") or {}
    rule = mat.get("sheetMetalRule") or {}
    name = f" '{rule['name']}'" if rule.get("name") else ""
    lines = []
    t = mat.get("thickness_in")
    rt = rule.get("thickness_in")
    if t and rt and abs(rt - t) > 0.01 * t:
        lines.append(f"WARNING: sheet metal rule{name} thickness {rt:.4f} in differs from the body "
                     f"thickness {t:.4f} in; the flat pattern and final size will differ from the design.")
    pairs = {}
    for b in (bend_data or {}).get("bends") or []:
        flat_r = b.get("flatPatternRadius_in") or rule.get("radius_in")
        body_r = b.get("radius_in") if b.get("radiusSource") == "foldedCylinder" else None
        if flat_r and body_r and abs(flat_r - body_r) > max(0.002, 0.05 * flat_r):
            pairs.setdefault((round(flat_r, 4), round(body_r, 4)), []).append("B%s" % b.get("id"))
    for (flat_r, body_r), ids in sorted(pairs.items()):
        lines.append(f"WARNING: bend radius differs: the flat pattern / rule{name} uses {flat_r:.4f} in, "
                     f"the designed body has {body_r:.4f} in ({', '.join(ids)}). The bends keep their "
                     f"shape, but flange sizes will differ from the design.")
    k, rk = mat.get("kFactor"), rule.get("kFactor")
    if k and rk and abs(k - rk) > 0.005:
        lines.append(f"WARNING: K-factor {k:.3f} used differs from the sheet metal rule{name} ({rk:.3f}).")
    return lines


def _extract_rule_from_component_features(sm_component):
    try:
        for feat in _collection_items(sm_component.features.sheetMetalFeatures):
            if hasattr(feat, "sheetMetalRule"):
                rule = feat.sheetMetalRule
                if rule:
                    thickness_cm, bend_radius_cm = _rule_values(rule)
                    if thickness_cm is not None:
                        return thickness_cm, bend_radius_cm, "component.sheetMetalFeatures"
    except Exception:
        pass

    try:
        flange_feats = sm_component.features.flangeFeatures
        if flange_feats and flange_feats.count > 0:
            first_flange = flange_feats.item(0)
            if hasattr(first_flange, "thickness"):
                thickness_cm = first_flange.thickness.value
                bend_radius_cm = None
                try:
                    if hasattr(first_flange, "sheetMetalRule") and first_flange.sheetMetalRule:
                        _, bend_radius_cm = _rule_values(first_flange.sheetMetalRule)
                except Exception:
                    pass
                return thickness_cm, bend_radius_cm, "component.flangeFeatures"
    except Exception:
        pass

    return None, None, None


def _extract_rule_from_timeline(design, sm_component):
    try:
        for i in range(design.timeline.count):
            entity = design.timeline.item(i).entity
            entity_component = None
            try:
                entity_component = entity.parentComponent
            except Exception:
                pass
            if entity_component != sm_component:
                continue

            if hasattr(entity, "sheetMetalRule"):
                rule = entity.sheetMetalRule
                if rule:
                    thickness_cm, bend_radius_cm = _rule_values(rule)
                    if thickness_cm is not None:
                        return thickness_cm, bend_radius_cm, f"timeline[{i}].sheetMetalRule"

            if hasattr(entity, "thickness"):
                try:
                    thickness_cm = entity.thickness.value
                    bend_radius_cm = None
                    try:
                        if hasattr(entity, "sheetMetalRule") and entity.sheetMetalRule:
                            _, bend_radius_cm = _rule_values(entity.sheetMetalRule)
                    except Exception:
                        pass
                    return thickness_cm, bend_radius_cm, f"timeline[{i}].thickness"
                except Exception:
                    pass
    except Exception:
        pass

    return None, None, None


def _flat_pattern_thickness(sm_component, sm_body):
    """Measure the native flat skins only when Fusion identifies their folded body."""
    try:
        flat = sm_component.flatPattern
        if not flat or flat.healthState != adsk.fusion.FeatureHealthStates.HealthyFeatureHealthState:
            return None
        if _native_entity(flat.foldedBody) != _native_entity(sm_body):
            return None
        top, bottom = flat.topFace, flat.bottomFace
        if top == bottom or top.body != flat.flatBody or bottom.body != flat.flatBody:
            return None
        a = adsk.core.Plane.cast(top.geometry)
        b = adsk.core.Plane.cast(bottom.geometry)
        if not a or not b or abs(a.normal.dotProduct(b.normal)) < 1.0 - 1e-8:
            return None
        gap = abs(a.normal.dotProduct(a.origin.vectorTo(b.origin)))
        distance = _app.measureManager.measureMinimumDistance(top, bottom).value
        if math.isfinite(gap) and math.isfinite(distance) and distance > 0 and abs(distance - gap) <= 1e-4:
            return distance
    except Exception:
        # A missing or stale development leaves the folded-body check available.
        pass
    return None


def _measure_sheet_thickness(sm_body):
    try:
        # Fusion properties cross the native API boundary. Resolve each planar
        # face once, then test the same pairs in their original order.
        planes = []
        faces = sm_body.faces
        for index in range(_get_collection_count(faces)):
            face = faces.item(index)
            geometry = face.geometry
            if geometry.objectType != adsk.core.Plane.classType():
                continue
            plane = adsk.core.Plane.cast(geometry)
            normal = plane.normal
            try:
                area = face.area
            except Exception:
                area = None
            # A trimmed face can use the opposite orientation to its underlying plane.
            sign = -1 if face.isParamReversed else 1
            planes.append((face, plane, (sign * normal.x, sign * normal.y, sign * normal.z), area))

        candidate_distances = []
        origins = {}
        solid = getattr(sm_body, "isSolid", False)
        for i, (face_a, plane_a, (nx, ny, nz), area_a) in enumerate(planes):
            for j in range(i + 1, len(planes)):
                face_b, plane_b, (bx, by, bz), area_b = planes[j]
                dot = nx * bx + ny * by + nz * bz
                if abs(dot + 1.0) >= 0.01:
                    continue
                if area_a and area_b and min(area_a, area_b) / max(area_a, area_b) < 0.20:
                    continue
                if i not in origins:
                    origin = plane_a.origin
                    origins[i] = (origin.x, origin.y, origin.z)
                if j not in origins:
                    origin = plane_b.origin
                    origins[j] = (origin.x, origin.y, origin.z)
                ox, oy, oz = origins[i]
                px, py, pz = origins[j]
                signed_gap = (px - ox) * nx + (py - oy) * ny + (pz - oz) * nz
                if solid and signed_gap >= 0:
                    # These outward-facing skins enclose an air gap.
                    continue
                gap = abs(signed_gap)
                if not 0.01 < gap <= 2.54:
                    continue
                try:
                    result = _app.measureManager.measureMinimumDistance(face_a, face_b)
                    dist = result.value
                    if 0.01 < dist <= 2.54 and abs(dist - gap) < 1e-4:
                        candidate_distances.append((dist, min(area_a or 0.0, area_b or 0.0)))
                except Exception:
                    pass
        if candidate_distances:
            dominant_dist, count = _dominant_thickness(candidate_distances)
            return dominant_dist, f"face-pair measurement ({count} matches)"
    except Exception:
        pass
    return None, None


def _dominant_thickness(candidates):
    """(distance_cm, paired_area) samples -> (thickness, samples). The sheet
    thickness is the gap carrying the most skin area, not the most frequent gap:
    many small walls (tabs, slots, reliefs) can share another spacing."""
    histogram = {}
    for dist, area in candidates:
        histogram.setdefault(round(dist, 4), []).append((dist, area))
    _, samples = max(histogram.items(),
                     key=lambda item: (sum(a for _, a in item[1]), len(item[1]), -item[0]))
    return sum(d for d, _ in samples) / len(samples), len(samples)


def _infer_thickness_from_cylinders(sm_body):
    try:
        cylinders = []
        for face in sm_body.faces:
            geom = face.geometry
            if geom.objectType == adsk.core.Cylinder.classType():
                cylinder = adsk.core.Cylinder.cast(geom)
                axis, origin = cylinder.axis, cylinder.origin
                x, y, z = axis.x, axis.y, axis.z
                length = math.sqrt(x ** 2 + y ** 2 + z ** 2)
                if length > 1e-6:
                    cylinders.append((x, y, z, length, origin.x, origin.y, origin.z, cylinder.radius))

        if len(cylinders) < 2:
            return None, None

        candidate_diffs = []
        for i, (ax, ay, az, len_a, ox, oy, oz, radius) in enumerate(cylinders):
            axis_nx, axis_ny, axis_nz = ax / len_a, ay / len_a, az / len_a

            for j in range(i + 1, len(cylinders)):
                bx, by, bz, len_b, px, py, pz, other_radius = cylinders[j]
                dot = (ax * bx + ay * by + az * bz) / (len_a * len_b)
                if abs(abs(dot) - 1.0) > 0.01:
                    continue

                dx, dy, dz = px - ox, py - oy, pz - oz
                cross_x = dy * axis_nz - dz * axis_ny
                cross_y = dz * axis_nx - dx * axis_nz
                cross_z = dx * axis_ny - dy * axis_nx
                axis_distance = math.sqrt(cross_x ** 2 + cross_y ** 2 + cross_z ** 2)
                if axis_distance > 0.01:
                    continue

                diff = abs(other_radius - radius)
                if 0.01 < diff <= 2.54:
                    candidate_diffs.append(diff)

        if not candidate_diffs:
            return None, None

        histogram = {}
        for diff in candidate_diffs:
            bucket = round(diff, 4)
            histogram.setdefault(bucket, []).append(diff)

        dominant_bucket, dominant_samples = max(
            histogram.items(),
            key=lambda item: (len(item[1]), -item[0])
        )
        if len(dominant_samples) < 2 and len(candidate_diffs) > 3:
            return None, None

        dominant_diff = sum(dominant_samples) / len(dominant_samples)
        return dominant_diff, f"coaxial-cylinder delta ({len(dominant_samples)} matches)"
    except Exception:
        pass

    return None, None


def _flat_pattern_line_offsets(flat_body, start_pt, end_pt, bounds=None):
    try:
        bb = bounds if bounds is not None else flat_body.boundingBox
        mid_x = (start_pt.x + end_pt.x) / 2.0
        mid_y = (start_pt.y + end_pt.y) / 2.0
        dx = abs(end_pt.x - start_pt.x)
        dy = abs(end_pt.y - start_pt.y)

        if dx >= dy:
            neg_cm = abs(mid_y - bb.minPoint.y)
            pos_cm = abs(bb.maxPoint.y - mid_y)
            axis = "X"
        else:
            neg_cm = abs(mid_x - bb.minPoint.x)
            pos_cm = abs(bb.maxPoint.x - mid_x)
            axis = "Y"

        neg_in = cm_to_inches(neg_cm)
        pos_in = cm_to_inches(pos_cm)
        closest_side = "NEG" if neg_in <= pos_in else "POS"
        return {
            "axis": axis,
            "edge_offset_neg_in": neg_in,
            "edge_offset_pos_in": pos_in,
            "distanceFromEdge_in": min(neg_in, pos_in),
            "closest_side": closest_side
        }
    except Exception:
        return {
            "axis": None,
            "edge_offset_neg_in": 0.0,
            "edge_offset_pos_in": 0.0,
            "distanceFromEdge_in": 0.0,
            "closest_side": "NEG"
        }


def _get_flat_pattern_body(flat_pattern):
    try:
        flat_body = flat_pattern.flatBody
        if flat_body:
            return flat_body, "flatBody"
    except Exception:
        pass

    try:
        flat_body = flat_pattern.body
        if flat_body:
            return flat_body, "body"
    except Exception:
        pass

    try:
        bodies = flat_pattern.bRepBodies
        if bodies and bodies.count > 0:
            return bodies.item(0), "bRepBodies[0]"
    except Exception:
        pass

    return None, "none"


def _get_flat_pattern_profile_face(flat_pattern):
    try:
        top_face = flat_pattern.topFace
        if top_face:
            return top_face, "topFace"
    except Exception:
        pass

    try:
        bottom_face = flat_pattern.bottomFace
        if bottom_face:
            return bottom_face, "bottomFace"
    except Exception:
        pass

    try:
        flat_body, source = _get_flat_pattern_body(flat_pattern)
        if not flat_body:
            return None, source
        candidate_faces = []
        for face in flat_body.faces:
            try:
                area = getattr(face, "area", 0.0)
                if area > 0.0:
                    candidate_faces.append(face)
            except Exception:
                continue
        if not candidate_faces:
            return None, source
        return max(candidate_faces, key=lambda face: getattr(face, "area", 0.0)), source + ".largestFace"
    except Exception:
        return None, "none"


def _profile_point_distance(point_a, point_b):
    return math.hypot(
        float(point_a.get("x_in", 0.0)) - float(point_b.get("x_in", 0.0)),
        float(point_a.get("y_in", 0.0)) - float(point_b.get("y_in", 0.0))
    )


def _orient_sampled_loop_sequences(edge_sequences, continuity_tolerance=1e-4):
    sequences = [
        [dict(point) for point in raw_sequence or []]
        for raw_sequence in edge_sequences or []
        if raw_sequence
    ]
    if not sequences:
        return [], {
            "reversedSequenceCount": 0,
            "discontinuityCount": 0,
            "maximumContinuityGap_in": 0.0,
            "closureGap_in": 0.0,
        }

    def oriented_sequence(index, reversed_flag):
        sequence = [dict(point) for point in sequences[index]]
        if reversed_flag:
            sequence.reverse()
        return sequence

    def extend_score(score, gap, reversed_flag, orientation_key):
        return (
            score[0] + (1 if gap > continuity_tolerance else 0),
            max(score[1], gap),
            score[2] + gap,
            score[3] + (1 if reversed_flag else 0),
            score[4] + orientation_key,
        )

    # A loop is cyclic, so the arbitrary first coedge cannot be trusted as an
    # orientation anchor. Solve both possible first orientations and retain the
    # deterministic minimum-gap cycle. This remains O(n): each coedge has only
    # two states, and every transition depends solely on the previous endpoint.
    completed = []
    for first_reversed in (False, True):
        first = oriented_sequence(0, first_reversed)
        states = {
            first_reversed: {
                "score": (0, 0.0, 0.0, 1 if first_reversed else 0,
                          "1" if first_reversed else "0"),
                "orientations": [first_reversed],
                "last": first[-1],
                "first": first[0],
            }
        }
        for sequence_index in range(1, len(sequences)):
            next_states = {}
            for reversed_flag in (False, True):
                candidate_sequence = oriented_sequence(sequence_index, reversed_flag)
                best = None
                for state in states.values():
                    gap = _profile_point_distance(state["last"], candidate_sequence[0])
                    score = extend_score(
                        state["score"], gap, reversed_flag,
                        "1" if reversed_flag else "0")
                    candidate = {
                        "score": score,
                        "orientations": state["orientations"] + [reversed_flag],
                        "last": candidate_sequence[-1],
                        "first": state["first"],
                    }
                    if best is None or candidate["score"] < best["score"]:
                        best = candidate
                next_states[reversed_flag] = best
            states = next_states
        for state in states.values():
            closure_gap = _profile_point_distance(state["last"], state["first"])
            final_score = (
                state["score"][0] + (1 if closure_gap > continuity_tolerance else 0),
                max(state["score"][1], closure_gap),
                state["score"][2] + closure_gap,
                state["score"][3],
                state["score"][4],
            )
            completed.append((final_score, closure_gap, state["orientations"]))

    best_score, closure_gap, orientations = min(completed, key=lambda item: item[0])
    oriented = []
    for sequence_index, reversed_flag in enumerate(orientations):
        sequence = oriented_sequence(sequence_index, reversed_flag)
        if oriented and _profile_point_distance(oriented[-1], sequence[0]) <= continuity_tolerance:
            sequence = sequence[1:]
        oriented.extend(sequence)

    return oriented, {
        "reversedSequenceCount": sum(1 for reversed_flag in orientations if reversed_flag),
        "discontinuityCount": best_score[0],
        "maximumContinuityGap_in": round(best_score[1], 6),
        "closureGap_in": round(closure_gap, 6)
    }


_last_flat_profile = None


def _flat_profile_key(face, source):
    # A proxy may move in an assembly without changing its native body revision.
    try:
        if face.assemblyContext is not None:
            return None
        body = face.body
        revision = body.revisionId
        token = face.entityToken
        return (source, revision, token, body) if revision and token else None
    except Exception:
        return None


def _extract_flat_pattern_profile(flat_pattern):
    global _last_flat_profile
    try:
        t0 = time.time()
        target_face, face_source = _get_flat_pattern_profile_face(flat_pattern)
        timing_step("fp: face lookup", time.time() - t0)
        if not target_face:
            return None
        key = _flat_profile_key(target_face, face_source)
        if key is not None and _last_flat_profile is not None and key == _last_flat_profile[0]:
            with _timed("fp: reuse unchanged face profile"):
                return copy.deepcopy(_last_flat_profile[1])
        face_geometry = target_face.geometry
        if face_geometry.objectType != adsk.core.Plane.classType():
            return None
        source_face_token = ""
        try:
            source_face_token = str(target_face.entityToken or "")
        except Exception:
            pass
        loops_out = []
        all_points = []

        profile_warnings = []
        loop_integrity = []
        t_sample = t_orient = 0.0
        n_edges = 0
        fully_sampled = True
        sampling = _flat_sampling_context(target_face)
        for loop_index, loop in enumerate(target_face.loops):
            edge_sequences = []
            t1 = time.time()
            try:
                for co_edge in loop.coEdges:
                    n_edges += 1
                    edge_points = _sample_loop_edge_points(target_face, co_edge, sampling)
                    if not edge_points:
                        fully_sampled = False
                        continue
                    edge_sequences.append(edge_points)
            except Exception:
                fully_sampled = False
                continue
            t2 = time.time()
            t_sample += t2 - t1
            pts, integrity = _orient_sampled_loop_sequences(edge_sequences, 1e-4)
            t_orient += time.time() - t2
            if len(pts) < 3:
                fully_sampled = False
                continue
            if integrity["closureGap_in"] <= 1e-4:
                if pts[0] != pts[-1]:
                    pts.append(dict(pts[0]))
            else:
                profile_warnings.append(f"loop-{loop_index}-closure-gap:{integrity['closureGap_in']:.6f}")
                pts.append(dict(pts[0]))
            if integrity["discontinuityCount"] > 0:
                profile_warnings.append(f"loop-{loop_index}-edge-discontinuities:{integrity['discontinuityCount']}")
            integrity["loopIndex"] = loop_index
            integrity["declaredOuter"] = bool(getattr(loop, "isOuter", False))
            integrity["vertexCount"] = len(pts) - 1
            loop_integrity.append(integrity)
            loops_out.append({
                "outer": bool(getattr(loop, "isOuter", False)),
                "points": pts
            })
            all_points.extend(pts[:-1])

        timing_step(f"fp: edge sampling ({n_edges} edges)", t_sample)
        timing_step("fp: loop orientation", t_orient)
        if not loops_out or not all_points:
            return None

        xs = [pt["x_in"] for pt in all_points]
        ys = [pt["y_in"] for pt in all_points]
        profile = {
            "sourceFace": face_source,
            "sourceFaceEntityToken": source_face_token,
            "sourceFaceArea_cm2": round(float(getattr(target_face, "area", 0.0) or 0.0), 6),
            "surfaceType": "plane",
            "loops": loops_out,
            "loopIntegrity": loop_integrity,
            "warnings": profile_warnings,
            "bounds": {
                "min_x_in": round(min(xs), 4),
                "max_x_in": round(max(xs), 4),
                "min_y_in": round(min(ys), 4),
                "max_y_in": round(max(ys), 4)
            }
        }
        if key is not None and fully_sampled and not profile_warnings:
            _last_flat_profile = (key, copy.deepcopy(profile))
        return profile
    except Exception:
        return None


def _debug_flat_pattern_profile(flat_pattern):
    debug = {}
    try:
        target_face, face_source = _get_flat_pattern_profile_face(flat_pattern)
        debug["profile_face_source"] = face_source
        if not target_face:
            debug["status"] = "no_profile_face"
            return debug
        debug["target_face_area_cm2"] = round(getattr(target_face, "area", 0.0), 4)

        loop_count = 0
        edge_count = 0
        sampled_point_count = 0
        curve_eval_success = 0
        curve_eval_fail = 0
        surface_eval_success = 0
        surface_eval_fail = 0
        edge_debug = []
        for loop in target_face.loops:
            loop_count += 1
            try:
                for co_edge in loop.coEdges:
                    edge_count += 1
                    points, info = _sample_loop_edge_points_debug(target_face, co_edge)
                    sampled_point_count += len(points)
                    if info.get("curve_eval_ok"):
                        curve_eval_success += 1
                    else:
                        curve_eval_fail += 1
                    if info.get("surface_eval_ok"):
                        surface_eval_success += 1
                    else:
                        surface_eval_fail += 1
                    if len(edge_debug) < 12:
                        edge_debug.append(info)
            except Exception:
                continue
        debug["loop_count"] = loop_count
        debug["edge_count"] = edge_count
        debug["sampled_point_count"] = sampled_point_count
        debug["curve_eval_success"] = curve_eval_success
        debug["curve_eval_fail"] = curve_eval_fail
        debug["surface_eval_success"] = surface_eval_success
        debug["surface_eval_fail"] = surface_eval_fail
        debug["edge_debug"] = edge_debug
        debug["status"] = "ok" if sampled_point_count > 0 else "no_sampled_points"
        return debug
    except Exception as exc:
        debug["status"] = "exception"
        debug["error"] = str(exc)
        return debug


def _parse_parameter_extents(result):
    if not isinstance(result, (tuple, list)):
        return False, None, None
    if len(result) >= 3:
        return bool(result[0]), result[1], result[2]
    if len(result) == 2 and isinstance(result[1], (list, tuple)) and len(result[1]) >= 2:
        return bool(result[0]), result[1][0], result[1][1]
    return False, None, None


def _parse_bool_value_result(result):
    if not isinstance(result, (tuple, list)) or len(result) < 2:
        return False, None
    return bool(result[0]), result[1]


def _coerce_numeric_value(value):
    try:
        if value is None:
            return None
        if hasattr(value, "value"):
            value = value.value
        return float(value)
    except Exception:
        return None


def _coerce_bool_value(value):
    try:
        if value is None:
            return None
        if hasattr(value, "value"):
            value = value.value
        return bool(value)
    except Exception:
        return None


def _sample_loop_edge_points(face, co_edge, sampling=None):
    points = _sample_coedge_points(face, co_edge, sampling)
    if points:
        return points
    return _sample_loop_edge_points_fallback(co_edge)


def _sample_loop_edge_points_debug(face, co_edge):
    info = {
        "curve_type": "unknown",
        "curve_eval_ok": False,
        "surface_eval_ok": False,
        "point_count": 0
    }
    try:
        edge = getattr(co_edge, "edge", None)
        geom = getattr(edge, "geometry", None) if edge else None
        if geom:
            try:
                info["curve_type"] = geom.objectType
            except Exception:
                pass

        points, coedge_info = _sample_coedge_points_debug(face, co_edge)
        info.update(coedge_info)
        if points:
            info["point_count"] = len(points)
            return points, info

        fallback_points = _sample_loop_edge_points_fallback(co_edge)
        info["fallback_point_count"] = len(fallback_points)
        if fallback_points:
            info["point_count"] = len(fallback_points)
            return fallback_points, info
        return [], info
    except Exception as exc:
        info["error"] = str(exc)
        return [], info


def _sample_coedge_points_impl(face, co_edge, debug=False, sampling=None):
    info = {
        "curve_eval_ok": False,
        "surface_eval_ok": False,
        "extents_ok": False,
        "sample_count": 0,
        "point2d_hits": 0,
        "point3d_hits": 0
    }
    try:
        curve_eval = getattr(co_edge, "evaluator", None)
        surface_eval = sampling[0] if sampling is not None else getattr(face, "evaluator", None)
        if not curve_eval or not surface_eval:
            if debug:
                info["missing_evaluator"] = True
                return [], info
            return []

        try:
            edge = co_edge.edge
            geom = edge.geometry
            gtype = geom.objectType
        except Exception:
            geom = gtype = None
        try:
            is_line = gtype == adsk.core.Line3D.classType()
        except Exception:
            is_line = False
        if is_line and not debug:
            vertices = _flat_line_vertices(face, co_edge, edge, sampling)
            if vertices is not None:
                return vertices
            points = _line_coedge_endpoints(curve_eval, surface_eval)
            if points is not None:
                return _orient_distinct_coedge_points(points, co_edge)

        ok, start_param, end_param = _parse_parameter_extents(curve_eval.getParameterExtents())
        if not ok or start_param is None or end_param is None:
            if debug:
                info["extents_raw"] = str(curve_eval.getParameterExtents())
                return [], info
            return []
        info["extents_ok"] = True
        info["curve_eval_ok"] = True

        sample_count = 18
        total_len = None
        try:
            ok_len, total_len = _parse_bool_value_result(curve_eval.getLengthAtParameter(start_param, end_param))
            if ok_len and total_len and total_len > 0.0:
                sample_count = max(2, min(96, int(math.ceil(total_len / 0.08)) + 1))
        except Exception:
            sample_count = 18
            total_len = None
        # The 2D parameter-space length can be tiny on small curves (holes became
        # triangles, arcs straight): floor curved edges by their 3D sweep instead.
        try:
            if gtype == adsk.core.Circle3D.classType():
                sample_count = max(sample_count, 33)
            elif gtype == adsk.core.Arc3D.classType():
                arc = adsk.core.Arc3D.cast(geom)
                sweep = abs(arc.endAngle - arc.startAngle)
                sample_count = max(sample_count, int(math.ceil(sweep / (math.pi / 16.0))) + 1, 5)
            elif is_line:
                sample_count = 2
            elif gtype is not None:
                sample_count = max(sample_count, 18)
        except Exception:
            pass
        info["sample_count"] = sample_count

        params, batch = None, None
        if total_len and sample_count > 2 and not debug:
            params, batch = _validated_coedge_samples(co_edge, curve_eval, surface_eval,
                                                       start_param, end_param, total_len, sample_count)
        if params is None:
            params = _coedge_sample_parameters(curve_eval, curve_eval, start_param, end_param,
                                               total_len, sample_count)
        if batch is None:
            batch = _batch_coedge_points(curve_eval, surface_eval, params)
        points = []
        if batch is not None:
            info["point2d_hits"] = info["point3d_hits"] = len(batch)
            info["surface_eval_ok"] = bool(batch)
            points = [{"x_in": round(cm_to_inches(p.x), 4), "y_in": round(cm_to_inches(p.y), 4)}
                      for p in batch]
        for param in (params if batch is None else []):
            ok_point2d, point2d = _parse_bool_value_result(curve_eval.getPointAtParameter(param))
            if not ok_point2d or not point2d:
                continue
            info["point2d_hits"] += 1
            ok_point3d, point = _parse_bool_value_result(surface_eval.getPointAtParameter(point2d))
            if not ok_point3d or not point:
                continue
            info["point3d_hits"] += 1
            info["surface_eval_ok"] = True
            points.append({
                "x_in": round(cm_to_inches(point.x), 4),
                "y_in": round(cm_to_inches(point.y), 4)
            })

        if not points:
            if debug:
                info["point_count"] = 0
                return [], info
            return []

        deduped = _orient_distinct_coedge_points(points, co_edge)
        if debug:
            info["point_count"] = len(deduped)
            return deduped, info
        return deduped
    except Exception as exc:
        if debug:
            info["error"] = str(exc)
            return [], info
        return []


def _coedge_sample_parameters(length_eval, curve_eval, start_param, end_param, total_len, sample_count):
    params = []
    for idx in range(sample_count):
        if idx == 0:
            param = start_param
        elif idx == sample_count - 1:
            param = end_param
        else:
            try:
                if total_len and total_len > 0.0:
                    distance = total_len * (idx / float(sample_count - 1))
                    try:
                        ok_param, param = _parse_bool_value_result(length_eval.getParameterAtLength(start_param, distance))
                    except Exception:
                        ok_param, param = False, None
                    if not ok_param and length_eval is not curve_eval:
                        ok_param, param = _parse_bool_value_result(curve_eval.getParameterAtLength(start_param, distance))
                    if not ok_param:
                        param = start_param + (end_param - start_param) * (idx / float(sample_count - 1))
                else:
                    param = start_param + (end_param - start_param) * (idx / float(sample_count - 1))
            except Exception:
                param = start_param + (end_param - start_param) * (idx / float(sample_count - 1))
        params.append(param)
    return params


def _validated_coedge_samples(co_edge, native, surface, start, end, length, count):
    """Validate the transient inverse and read the exact native samples in the same batch."""
    try:
        curve = adsk.core.NurbsCurve2D.cast(co_edge.geometry)
        if curve is None:
            return None, None
        transient = curve.evaluator
        ok, low, high = transient.getParameterExtents()
        if not ok or low != start or high != end:
            return None, None
        ok, curve_length = transient.getLengthAtParameter(start, end)
        if not ok or not math.isclose(curve_length, length, rel_tol=1e-12, abs_tol=1e-12):
            return None, None
        if co_edge.isParamReversed:
            # Fusion may return an already oriented trim even when this flag is
            # set. Check its inverse in the native direction before using it.
            distance = length * 0.375
            ok_a, a = native.getParameterAtLength(start, distance)
            ok_b, b = transient.getParameterAtLength(start, distance)
            if not (ok_a and ok_b and math.isclose(a, b, rel_tol=0.0,
                                                   abs_tol=abs(end - start) * 1e-12)):
                return None, None
        probes = [start, start + (end - start) * 0.25, start + (end - start) * 0.75, end]
        ok, expected = transient.getPointsAtParameters(probes)
        if not ok or len(expected) != len(probes):
            return None, None
        params = _coedge_sample_parameters(transient, native, start, end, length, count)
        try:
            ok, uv = native.getPointsAtParameters(probes + params)
        except Exception:
            ok, uv = False, []
        if ok and len(uv) == len(probes) + len(params):
            actual, samples = uv[:len(probes)], uv[len(probes):]
        else:
            # Some evaluators reject the longer batch. Retain the original
            # split calls and scalar point fallback on those faces.
            ok, actual = native.getPointsAtParameters(probes)
            samples = None
        if not (ok and len(actual) == len(probes) and
                all(p.distanceTo(q) <= 1e-11 for p, q in zip(actual, expected))):
            return None, None
        # Every returned point comes from the native trim and the native face.
        if samples is not None:
            try:
                ok, points = surface.getPointsAtParameters(samples)
                if ok and points and len(points) == len(params):
                    return params, list(points)
            except Exception:
                pass
        return params, None
    except Exception:
        return None, None


def _flat_line_vertex_limit(face, plane_verified=False):
    if face.assemblyContext is not None or (not plane_verified and face.geometry.objectType != adsk.core.Plane.classType()):
        return None
    # A non-tolerant vertex and its incident trim must round identically.
    limit = 4.0 * cm_to_inches(_app.pointTolerance) * 10000.0
    return limit if math.isfinite(limit) and limit > 0.0 else None


def _flat_sampling_context(face):
    """Reuse native properties during this single read of an already checked planar face."""
    try:
        surface = face.evaluator
        if surface:
            return surface, _flat_line_vertex_limit(face, plane_verified=True)
    except Exception:
        pass
    return None  # A failed read still has the ordinary per-edge retries.


def _flat_line_vertices(face, co_edge, edge=None, sampling=None):
    """Read exact planar straight-edge vertices if their UV endpoints must round identically."""
    try:
        if edge is None:
            edge = co_edge.edge
        start, end = edge.startVertex, edge.endVertex
        if edge.isTolerant or start.isTolerant or end.isTolerant:
            return None
        limit = sampling[1] if sampling is not None else _flat_line_vertex_limit(face)
        if limit is None:
            return None
        result = []
        for vertex in (start, end):
            point = vertex.geometry
            x, y = cm_to_inches(point.x), cm_to_inches(point.y)
            for coordinate in (x, y):
                scaled = coordinate * 10000.0
                if abs((scaled - math.floor(scaled)) - 0.5) <= limit + math.ulp(scaled):
                    return None
            result.append({"x_in": round(x, 4), "y_in": round(y, 4)})
        # The original trim deduplicates before orienting to the edge. Preserve
        # which endpoint survives when a line collapses at the export precision.
        if (abs(result[0]["x_in"] - result[1]["x_in"]) <= 1e-4
                and abs(result[0]["y_in"] - result[1]["y_in"]) <= 1e-4):
            return None
        return result
    except (AttributeError, RuntimeError, ValueError, TypeError, OverflowError):
        return None


def _line_coedge_endpoints(curve_eval, surface_eval):
    """Evaluate the same two trim endpoints in the face's UV coordinates."""
    try:
        ok, start, end = curve_eval.getEndPoints()
        if not ok or start is None or end is None:
            return None
        ok, points = _parse_bool_value_result(surface_eval.getPointsAtParameters([start, end]))
        if not ok or not points or len(points) != 2:
            return None
        result = []
        for point in points:
            x, y = point.x, point.y
            if not (math.isfinite(x) and math.isfinite(y)):
                return None
            result.append({"x_in": round(cm_to_inches(x), 4), "y_in": round(cm_to_inches(y), 4)})
        return result
    except Exception:
        return None


def _orient_distinct_coedge_points(points, co_edge):
    deduped = []
    for pt in points:
        if deduped:
            prev = deduped[-1]
            if abs(prev["x_in"] - pt["x_in"]) <= 1e-4 and abs(prev["y_in"] - pt["y_in"]) <= 1e-4:
                continue
        deduped.append(pt)
    if getattr(co_edge, "isOpposedToEdge", False):
        deduped.reverse()
    return deduped


def _batch_coedge_points(curve_eval, surface_eval, params):
    """Two batched Fusion calls instead of two per sample; None -> per-sample path."""
    try:
        ok2d, points2d = _parse_bool_value_result(curve_eval.getPointsAtParameters(params))
        if not ok2d or not points2d or len(points2d) != len(params):
            return None
        ok3d, points3d = _parse_bool_value_result(surface_eval.getPointsAtParameters(points2d))
        if not ok3d or not points3d or len(points3d) != len(params):
            return None
        return list(points3d)
    except Exception:
        return None


def _sample_coedge_points(face, co_edge, sampling=None):
    return _sample_coedge_points_impl(face, co_edge, debug=False, sampling=sampling)


def _sample_coedge_points_debug(face, co_edge):
    return _sample_coedge_points_impl(face, co_edge, debug=True)


def _sample_loop_edge_points_fallback(co_edge):
    try:
        edge = co_edge.edge
        if not edge:
            return []
        evaluator = edge.evaluator
        if not evaluator:
            return []

        ok, start_param, end_param = _parse_parameter_extents(evaluator.getParameterExtents())
        if not ok or start_param is None or end_param is None:
            return []

        geom = edge.geometry
        sample_count = 2
        try:
            if geom.objectType == adsk.core.Arc3D.classType():
                sweep = abs(end_param - start_param)
                sample_count = max(10, int(math.ceil(sweep / (math.pi / 16.0))) + 1)
            elif geom.objectType == adsk.core.Circle3D.classType():
                sample_count = 33
            elif geom.objectType == adsk.core.Line3D.classType():
                sample_count = 2
            else:
                sample_count = 12
        except Exception:
            sample_count = 12

        points = []
        for idx in range(sample_count):
            t = 0.0 if sample_count <= 1 else idx / float(sample_count - 1)
            param = start_param + (end_param - start_param) * t
            ok_point, point = _parse_bool_value_result(evaluator.getPointAtParameter(param))
            if not ok_point or not point:
                continue
            points.append({
                "x_in": round(cm_to_inches(point.x), 4),
                "y_in": round(cm_to_inches(point.y), 4)
            })

        if not points:
            return []

        if getattr(co_edge, "isOpposedToEdge", False):
            points.reverse()

        deduped = []
        for pt in points:
            if not deduped:
                deduped.append(pt)
                continue
            prev = deduped[-1]
            if abs(prev["x_in"] - pt["x_in"]) <= 1e-4 and abs(prev["y_in"] - pt["y_in"]) <= 1e-4:
                continue
            deduped.append(pt)
        return deduped
    except Exception:
        return []


def _collect_preview2d_spans_at_y(preview2d, y_in):
    if not preview2d:
        return []

    intersections = []
    for loop in preview2d.get("loops", []):
        if not loop.get("outer", True):
            continue
        points = loop.get("points", [])
        if len(points) < 2:
            continue

        for idx in range(len(points) - 1):
            p1 = points[idx]
            p2 = points[idx + 1]
            x1 = float(p1.get("x_in", 0.0))
            y1 = float(p1.get("y_in", 0.0))
            x2 = float(p2.get("x_in", 0.0))
            y2 = float(p2.get("y_in", 0.0))

            if abs(y2 - y1) <= 1e-9:
                continue

            ymin = min(y1, y2)
            ymax = max(y1, y2)
            # Half-open interval avoids double-counting shared vertices.
            if y_in < ymin or y_in >= ymax:
                continue

            t = (y_in - y1) / (y2 - y1)
            intersections.append(x1 + (x2 - x1) * t)

    intersections.sort()
    spans = []
    for idx in range(0, len(intersections) - 1, 2):
        start_x = intersections[idx]
        end_x = intersections[idx + 1]
        if end_x - start_x <= 1e-4:
            continue
        spans.append({
            "start_x_in": round(start_x, 4),
            "end_x_in": round(end_x, 4),
            "width_in": round(end_x - start_x, 4)
        })
    return spans


def _collect_preview2d_spans_at_x(preview2d, x_in):
    if not preview2d:
        return []

    intersections = []
    for loop in preview2d.get("loops", []):
        if not loop.get("outer", True):
            continue
        points = loop.get("points", [])
        if len(points) < 2:
            continue

        for idx in range(len(points) - 1):
            p1 = points[idx]
            p2 = points[idx + 1]
            x1 = float(p1.get("x_in", 0.0))
            y1 = float(p1.get("y_in", 0.0))
            x2 = float(p2.get("x_in", 0.0))
            y2 = float(p2.get("y_in", 0.0))

            if abs(x2 - x1) <= 1e-9:
                continue

            xmin = min(x1, x2)
            xmax = max(x1, x2)
            if x_in < xmin or x_in >= xmax:
                continue

            t = (x_in - x1) / (x2 - x1)
            intersections.append(y1 + (y2 - y1) * t)

    intersections.sort()
    spans = []
    for idx in range(0, len(intersections) - 1, 2):
        start_y = intersections[idx]
        end_y = intersections[idx + 1]
        if end_y - start_y <= 1e-4:
            continue
        spans.append({
            "start_y_in": round(start_y, 4),
            "end_y_in": round(end_y, 4),
            "width_in": round(end_y - start_y, 4)
        })
    return spans


def _loop_area(points):
    if not points or len(points) < 3:
        return 0.0
    area = 0.0
    for idx in range(len(points)):
        a = points[idx]
        b = points[(idx + 1) % len(points)]
        area += float(a.get("x_in", 0.0)) * float(b.get("y_in", 0.0))
        area -= float(b.get("x_in", 0.0)) * float(a.get("y_in", 0.0))
    return area / 2.0


def _dedupe_loop_points(points):
    if not points:
        return []
    deduped = []
    for point in points:
        if not deduped:
            deduped.append({
                "x_in": round(float(point.get("x_in", 0.0)), 4),
                "y_in": round(float(point.get("y_in", 0.0)), 4)
            })
            continue
        prev = deduped[-1]
        if abs(prev["x_in"] - float(point.get("x_in", 0.0))) <= 1e-4 and \
                abs(prev["y_in"] - float(point.get("y_in", 0.0))) <= 1e-4:
            continue
        deduped.append({
            "x_in": round(float(point.get("x_in", 0.0)), 4),
            "y_in": round(float(point.get("y_in", 0.0)), 4)
        })
    if len(deduped) > 1:
        first = deduped[0]
        last = deduped[-1]
        if abs(first["x_in"] - last["x_in"]) <= 1e-4 and abs(first["y_in"] - last["y_in"]) <= 1e-4:
            deduped.pop()
    return deduped


def _interpolate_clip_point(a, b, t):
    return {
        "x_in": round(float(a.get("x_in", 0.0)) + (float(b.get("x_in", 0.0)) - float(a.get("x_in", 0.0))) * t, 4),
        "y_in": round(float(a.get("y_in", 0.0)) + (float(b.get("y_in", 0.0)) - float(a.get("y_in", 0.0))) * t, 4)
    }


def _make_point(x_in, y_in):
    return {
        "x_in": round(float(x_in), 4),
        "y_in": round(float(y_in), 4)
    }


def _midpoint_point(a, b):
    return _make_point(
        (float(a.get("x_in", 0.0)) + float(b.get("x_in", 0.0))) / 2.0,
        (float(a.get("y_in", 0.0)) + float(b.get("y_in", 0.0))) / 2.0
    )


def _vector_length(dx, dy):
    return math.hypot(float(dx), float(dy))


def _normalize_xy(dx, dy):
    length = _vector_length(dx, dy)
    if length <= 1e-9:
        return None
    return (float(dx) / length, float(dy) / length)


def _dot_xy(ax, ay, bx, by):
    return float(ax) * float(bx) + float(ay) * float(by)


def _point_to_panel_local(point, origin, u_dir, v_dir):
    try:
        if point is None or origin is None or u_dir is None or v_dir is None:
            return None
        dx = float(point.get("x_in", 0.0)) - float(origin.get("x_in", 0.0))
        dy = float(point.get("y_in", 0.0)) - float(origin.get("y_in", 0.0))
        det = float(u_dir[0]) * float(v_dir[1]) - float(u_dir[1]) * float(v_dir[0])
        if abs(det) <= 1e-9:
            return None
        local_u = (dx * float(v_dir[1]) - dy * float(v_dir[0])) / det
        local_v = (float(u_dir[0]) * dy - float(u_dir[1]) * dx) / det
        return {
            "x_in": round(local_u, 4),
            "y_in": round(local_v, 4),
            "u_in": round(local_u, 4),
            "v_in": round(local_v, 4)
        }
    except Exception:
        return None


def _panel_local_loop(points, origin, u_dir, v_dir):
    if not points:
        return []
    local_points = []
    for point in points:
        local = _point_to_panel_local(point, origin, u_dir, v_dir)
        if local is not None:
            local_points.append(local)
    return _dedupe_loop_points(local_points)


def _panel_local_edge_chain(local_loop, mount_depth=0.0, free_depth=None):
    if not local_loop or len(local_loop) < 3:
        return []
    if free_depth is None:
        free_depth = max(float(point.get("y_in", 0.0)) for point in local_loop)
    depth_span = abs(float(free_depth) - float(mount_depth))
    edge_tolerance = max(0.02, depth_span * 0.04)
    chain = []
    for idx in range(len(local_loop)):
        start = local_loop[idx]
        end = local_loop[(idx + 1) % len(local_loop)]
        du = float(end.get("x_in", 0.0)) - float(start.get("x_in", 0.0))
        dv = float(end.get("y_in", 0.0)) - float(start.get("y_in", 0.0))
        length = math.hypot(du, dv)
        if length <= 1e-4:
            continue
        mid_v = (float(start.get("y_in", 0.0)) + float(end.get("y_in", 0.0))) / 2.0
        parallel_mount = abs(du) >= abs(dv) * 2.0
        if parallel_mount and abs(mid_v - float(mount_depth)) <= edge_tolerance:
            role = "mount"
        elif parallel_mount and abs(mid_v - float(free_depth)) <= edge_tolerance:
            role = "free"
        else:
            role = "side-or-contour"
        chain.append({
            "index": idx,
            "role": role,
            "length_in": round(length, 4),
            "start": dict(start),
            "end": dict(end)
        })
    return chain


def _vertex_id(axis, orth_in, primary_in):
    return f"V:{axis}:{float(orth_in):.4f}:{float(primary_in):.4f}"


def _branch_endpoint_point(axis, orth_in, primary_in):
    if axis == "X":
        return _make_point(primary_in, orth_in)
    return _make_point(orth_in, primary_in)


def _align_edge_direction(start_point, end_point, tangent):
    if tangent is None:
        return start_point, end_point
    edge_dir = _normalize_xy(
        float(end_point.get("x_in", 0.0)) - float(start_point.get("x_in", 0.0)),
        float(end_point.get("y_in", 0.0)) - float(start_point.get("y_in", 0.0))
    )
    if edge_dir is None:
        return start_point, end_point
    if _dot_xy(edge_dir[0], edge_dir[1], tangent[0], tangent[1]) < 0.0:
        return end_point, start_point
    return start_point, end_point


def _resolve_branch_free_edge(branch_item):
    outer_loop = branch_item.get("previewOuterLoop") or []
    if len(outer_loop) < 3:
        return None

    axis = branch_item.get("axis")
    orth_in = float(branch_item.get("orth_in", 0.0))
    start_primary = float(branch_item.get("start_primary_in", 0.0))
    end_primary = float(branch_item.get("end_primary_in", 0.0))
    if start_primary > end_primary:
        start_primary, end_primary = end_primary, start_primary

    mount_start = _branch_endpoint_point(axis, orth_in, start_primary)
    mount_end = _branch_endpoint_point(axis, orth_in, end_primary)
    tangent = _normalize_xy(
        float(mount_end.get("x_in", 0.0)) - float(mount_start.get("x_in", 0.0)),
        float(mount_end.get("y_in", 0.0)) - float(mount_start.get("y_in", 0.0))
    )
    if tangent is None:
        return None

    mount_mid = _midpoint_point(mount_start, mount_end)
    normal = (-tangent[1], tangent[0])

    extreme_signed = None
    max_abs_signed = -1.0
    projected = []
    for point in outer_loop:
        dx = float(point.get("x_in", 0.0)) - float(mount_mid.get("x_in", 0.0))
        dy = float(point.get("y_in", 0.0)) - float(mount_mid.get("y_in", 0.0))
        signed = _dot_xy(dx, dy, normal[0], normal[1])
        tangential = _dot_xy(dx, dy, tangent[0], tangent[1])
        projected.append((point, signed, tangential))
        if abs(signed) > max_abs_signed:
            max_abs_signed = abs(signed)
            extreme_signed = signed

    if extreme_signed is None or max_abs_signed <= 1e-4:
        return None

    tolerance = max(0.02, max_abs_signed * 0.02)
    free_points = [
        (point, tangential) for point, signed, tangential in projected
        if abs(signed - extreme_signed) <= tolerance
    ]
    if len(free_points) >= 2:
        start_point = min(free_points, key=lambda item: item[1])[0]
        end_point = max(free_points, key=lambda item: item[1])[0]
        start_point, end_point = _align_edge_direction(start_point, end_point, tangent)
        return start_point, end_point

    best_edge = None
    best_score = None
    for idx in range(len(outer_loop)):
        a = outer_loop[idx]
        b = outer_loop[(idx + 1) % len(outer_loop)]
        edge_dir = _normalize_xy(
            float(b.get("x_in", 0.0)) - float(a.get("x_in", 0.0)),
            float(b.get("y_in", 0.0)) - float(a.get("y_in", 0.0))
        )
        if edge_dir is None:
            continue
        parallelity = abs(_dot_xy(edge_dir[0], edge_dir[1], tangent[0], tangent[1]))
        if parallelity < 0.90:
            continue
        mid = _midpoint_point(a, b)
        distance = math.hypot(
            float(mid.get("x_in", 0.0)) - float(mount_mid.get("x_in", 0.0)),
            float(mid.get("y_in", 0.0)) - float(mount_mid.get("y_in", 0.0))
        )
        length = math.hypot(
            float(b.get("x_in", 0.0)) - float(a.get("x_in", 0.0)),
            float(b.get("y_in", 0.0)) - float(a.get("y_in", 0.0))
        )
        # Bug 9 fix: prioritise parallelism → length → distance.
        # The old order (distance, parallelity, length) favoured the
        # farthest edge regardless of geometric quality.
        score = (parallelity, length, distance)
        if best_score is None or score > best_score:
            best_score = score
            best_edge = (a, b)

    if best_edge is None:
        return None
    start_point, end_point = _align_edge_direction(best_edge[0], best_edge[1], tangent)
    return start_point, end_point


def _annotate_branch_mount_and_free_edges(branch_item, item):
    axis = branch_item.get("axis", item.get("axis"))
    orth_in = float(branch_item.get("orth_in", item.get("orth_in", 0.0)))
    start_primary = float(branch_item.get("start_primary_in", 0.0))
    end_primary = float(branch_item.get("end_primary_in", 0.0))
    if start_primary > end_primary:
        start_primary, end_primary = end_primary, start_primary

    mount_start = _branch_endpoint_point(axis, orth_in, start_primary)
    mount_end = _branch_endpoint_point(axis, orth_in, end_primary)
    mount_mid = _midpoint_point(mount_start, mount_end)
    mount_length = _vector_length(
        float(mount_end.get("x_in", 0.0)) - float(mount_start.get("x_in", 0.0)),
        float(mount_end.get("y_in", 0.0)) - float(mount_start.get("y_in", 0.0))
    )
    primary_dir = _normalize_xy(
        float(mount_end.get("x_in", 0.0)) - float(mount_start.get("x_in", 0.0)),
        float(mount_end.get("y_in", 0.0)) - float(mount_start.get("y_in", 0.0))
    )

    branch_item["mountEdgeStartVertexId"] = _vertex_id(axis, orth_in, start_primary)
    branch_item["mountEdgeEndVertexId"] = _vertex_id(axis, orth_in, end_primary)
    branch_item["mountEdge"] = [mount_start, mount_end]
    branch_item["mountEdgeMid_x_in"] = round(float(mount_mid.get("x_in", 0.0)), 4)
    branch_item["mountEdgeMid_y_in"] = round(float(mount_mid.get("y_in", 0.0)), 4)
    branch_item["mountEdgeLength_in"] = round(mount_length, 4)
    branch_item["panelOriginVertexId"] = branch_item["mountEdgeStartVertexId"]
    branch_item["panelOrigin_x_in"] = round(float(mount_start.get("x_in", 0.0)), 4)
    branch_item["panelOrigin_y_in"] = round(float(mount_start.get("y_in", 0.0)), 4)
    if primary_dir is not None:
        branch_item["panelPrimaryDir_x"] = round(primary_dir[0], 6)
        branch_item["panelPrimaryDir_y"] = round(primary_dir[1], 6)
        branch_item["panelFrameU_x"] = round(primary_dir[0], 6)
        branch_item["panelFrameU_y"] = round(primary_dir[1], 6)

    free_edge = _resolve_branch_free_edge(branch_item)
    if not free_edge:
        return

    free_start, free_end = free_edge
    free_mid = _midpoint_point(free_start, free_end)
    free_length = _vector_length(
        float(free_end.get("x_in", 0.0)) - float(free_start.get("x_in", 0.0)),
        float(free_end.get("y_in", 0.0)) - float(free_start.get("y_in", 0.0))
    )
    outward_dir = _normalize_xy(
        float(free_mid.get("x_in", 0.0)) - float(mount_mid.get("x_in", 0.0)),
        float(free_mid.get("y_in", 0.0)) - float(mount_mid.get("y_in", 0.0))
    )
    branch_item["freeEdgeStartVertexId"] = _vertex_id(
        axis,
        float(free_start.get("x_in", 0.0) if axis == "Y" else free_start.get("y_in", 0.0)),
        float(free_start.get("y_in", 0.0) if axis == "Y" else free_start.get("x_in", 0.0))
    )
    branch_item["freeEdgeEndVertexId"] = _vertex_id(
        axis,
        float(free_end.get("x_in", 0.0) if axis == "Y" else free_end.get("y_in", 0.0)),
        float(free_end.get("y_in", 0.0) if axis == "Y" else free_end.get("x_in", 0.0))
    )
    branch_item["freeEdge"] = [_make_point(free_start.get("x_in", 0.0), free_start.get("y_in", 0.0)),
                               _make_point(free_end.get("x_in", 0.0), free_end.get("y_in", 0.0))]
    branch_item["freeEdgeMid_x_in"] = round(float(free_mid.get("x_in", 0.0)), 4)
    branch_item["freeEdgeMid_y_in"] = round(float(free_mid.get("y_in", 0.0)), 4)
    branch_item["freeEdgeLength_in"] = round(free_length, 4)
    branch_item["panelDepth_in"] = round(math.hypot(
        float(free_mid.get("x_in", 0.0)) - float(mount_mid.get("x_in", 0.0)),
        float(free_mid.get("y_in", 0.0)) - float(mount_mid.get("y_in", 0.0))
    ), 4)
    if outward_dir is not None:
        branch_item["panelOutwardDir_x"] = round(outward_dir[0], 6)
        branch_item["panelOutwardDir_y"] = round(outward_dir[1], 6)
        branch_item["panelFrameV_x"] = round(outward_dir[0], 6)
        branch_item["panelFrameV_y"] = round(outward_dir[1], 6)
    handedness = "UNKNOWN"
    if primary_dir is not None and outward_dir is not None:
        cross = primary_dir[0] * outward_dir[1] - primary_dir[1] * outward_dir[0]
        handedness = "CCW" if cross >= 0.0 else "CW"
    branch_item["panelHandedness"] = handedness
    if primary_dir is not None and outward_dir is not None:
        local_outer_loop = _panel_local_loop(branch_item.get("previewOuterLoop") or [], mount_start, primary_dir, outward_dir)
        if len(local_outer_loop) >= 3:
            branch_item["panelLocalOuterLoop"] = local_outer_loop
            branch_item["panelLocalOuterLoopSource"] = branch_item.get("previewOuterLoopSource", "preview-clip")
            branch_item["panelLocalOuterLoopVertexCount"] = len(local_outer_loop)
            branch_item["outerEdgeChain"] = _panel_local_edge_chain(local_outer_loop, 0.0, branch_item.get("panelDepth_in"))


def _clip_point_at_x(a, b, x_in):
    ax = float(a.get("x_in", 0.0))
    bx = float(b.get("x_in", 0.0))
    delta = bx - ax
    if abs(delta) <= 1e-9:
        return {"x_in": round(x_in, 4), "y_in": round(float(a.get("y_in", 0.0)), 4)}
    t = (x_in - ax) / delta
    t = max(0.0, min(1.0, t))
    return _interpolate_clip_point(a, b, t)


def _clip_point_at_y(a, b, y_in):
    ay = float(a.get("y_in", 0.0))
    by = float(b.get("y_in", 0.0))
    delta = by - ay
    if abs(delta) <= 1e-9:
        return {"x_in": round(float(a.get("x_in", 0.0)), 4), "y_in": round(y_in, 4)}
    t = (y_in - ay) / delta
    t = max(0.0, min(1.0, t))
    return _interpolate_clip_point(a, b, t)


def _clip_polygon(points, inside, intersection):
    if not points:
        return []
    output = []
    previous = points[-1]
    previous_inside = inside(previous)
    for current in points:
        current_inside = inside(current)
        if current_inside:
            if not previous_inside:
                output.append(intersection(previous, current))
            output.append(current)
        elif previous_inside:
            output.append(intersection(previous, current))
        previous = current
        previous_inside = current_inside
    return _dedupe_loop_points(output)


def _clip_polygon_to_rect(points, min_x, max_x, min_y, max_y):
    clipped = _clip_polygon(points, lambda p: float(p.get("x_in", 0.0)) >= min_x - 1e-6,
                            lambda a, b: _clip_point_at_x(a, b, min_x))
    clipped = _clip_polygon(clipped, lambda p: float(p.get("x_in", 0.0)) <= max_x + 1e-6,
                            lambda a, b: _clip_point_at_x(a, b, max_x))
    clipped = _clip_polygon(clipped, lambda p: float(p.get("y_in", 0.0)) >= min_y - 1e-6,
                            lambda a, b: _clip_point_at_y(a, b, min_y))
    clipped = _clip_polygon(clipped, lambda p: float(p.get("y_in", 0.0)) <= max_y + 1e-6,
                            lambda a, b: _clip_point_at_y(a, b, max_y))
    return _dedupe_loop_points(clipped)


def _resolve_branch_primary_contour_window(preview2d, item, branch):
    if not preview2d:
        return None, None

    axis = item.get("axis")
    closest_side = item.get("closest_side", "NEG")
    bounds = preview2d.get("bounds") or {}
    orth_in = float(branch.get("orth_in", item.get("orth_in", 0.0)))
    start_primary = float(branch.get("start_primary_in", 0.0))
    end_primary = float(branch.get("end_primary_in", 0.0))
    if start_primary > end_primary:
        start_primary, end_primary = end_primary, start_primary
    mid_primary = float(branch.get("mid_primary_in", (start_primary + end_primary) / 2.0))

    if axis == "X":
        side_min = float(bounds.get("min_y_in", orth_in)) if closest_side == "NEG" else orth_in
        side_max = orth_in if closest_side == "NEG" else float(bounds.get("max_y_in", orth_in))
    else:
        side_min = float(bounds.get("min_x_in", orth_in)) if closest_side == "NEG" else orth_in
        side_max = orth_in if closest_side == "NEG" else float(bounds.get("max_x_in", orth_in))

    if side_max - side_min <= 1e-4:
        return None, None

    samples = []
    for idx in range(1, 8):
        t = idx / 8.0
        samples.append(side_min + (side_max - side_min) * t)

    resolved_min = None
    resolved_max = None
    for sample in samples:
        spans = _collect_preview2d_spans_at_y(preview2d, sample) if axis == "X" else _collect_preview2d_spans_at_x(preview2d, sample)
        if not spans:
            continue
        chosen = None
        best_distance = None
        for span in spans:
            span_start = float(span.get("start_x_in", span.get("start_y_in", 0.0)))
            span_end = float(span.get("end_x_in", span.get("end_y_in", 0.0)))
            if span_start - 1e-4 <= mid_primary <= span_end + 1e-4:
                chosen = (span_start, span_end)
                break
            center = (span_start + span_end) / 2.0
            distance = abs(center - mid_primary)
            if best_distance is None or distance < best_distance:
                best_distance = distance
                chosen = (span_start, span_end)
        if chosen is None:
            continue
        span_start, span_end = chosen
        resolved_min = span_start if resolved_min is None else min(resolved_min, span_start)
        resolved_max = span_end if resolved_max is None else max(resolved_max, span_end)

    if resolved_min is None or resolved_max is None or resolved_max - resolved_min <= 1e-4:
        return None, None
    return round(resolved_min, 4), round(resolved_max, 4)


def _clip_branch_preview_geometry(preview2d, item, branch):
    if not preview2d:
        return None
    bounds = preview2d.get("bounds") or {}
    min_x = float(bounds.get("min_x_in", 0.0))
    max_x = float(bounds.get("max_x_in", 0.0))
    min_y = float(bounds.get("min_y_in", 0.0))
    max_y = float(bounds.get("max_y_in", 0.0))
    axis = item.get("axis")
    closest_side = item.get("closest_side", "NEG")
    orth_in = float(branch.get("orth_in", item.get("orth_in", 0.0)))
    start_primary = float(branch.get("start_primary_in", 0.0))
    end_primary = float(branch.get("end_primary_in", 0.0))
    if start_primary > end_primary:
        start_primary, end_primary = end_primary, start_primary

    contour_primary_min, contour_primary_max = _resolve_branch_primary_contour_window(preview2d, item, branch)
    if contour_primary_min is not None and contour_primary_max is not None:
        start_primary = min(start_primary, contour_primary_min)
        end_primary = max(end_primary, contour_primary_max)

    if axis == "X":
        clip_min_x = start_primary
        clip_max_x = end_primary
        if closest_side == "NEG":
            clip_min_y = min_y
            clip_max_y = orth_in
        else:
            clip_min_y = orth_in
            clip_max_y = max_y
    else:
        clip_min_y = start_primary
        clip_max_y = end_primary
        if closest_side == "NEG":
            clip_min_x = min_x
            clip_max_x = orth_in
        else:
            clip_min_x = orth_in
            clip_max_x = max_x

    if clip_max_x - clip_min_x <= 1e-4 or clip_max_y - clip_min_y <= 1e-4:
        return None

    outer_loops = []
    hole_loops = []
    for loop in preview2d.get("loops", []):
        points = _dedupe_loop_points(loop.get("points", []))
        if len(points) < 3:
            continue
        clipped = _clip_polygon_to_rect(points, clip_min_x, clip_max_x, clip_min_y, clip_max_y)
        if len(clipped) < 3 or abs(_loop_area(clipped)) <= 1e-4:
            continue
        if loop.get("outer", True):
            outer_loops.append(clipped)
        else:
            hole_loops.append(clipped)

    if not outer_loops:
        return None

    outer_loop = max(outer_loops, key=lambda loop: abs(_loop_area(loop)))
    valid_holes = []
    outer_bounds = {
        "min_x_in": min(pt["x_in"] for pt in outer_loop),
        "max_x_in": max(pt["x_in"] for pt in outer_loop),
        "min_y_in": min(pt["y_in"] for pt in outer_loop),
        "max_y_in": max(pt["y_in"] for pt in outer_loop)
    }
    for hole_loop in hole_loops:
        if len(hole_loop) < 3:
            continue
        hole_bounds = {
            "min_x_in": min(pt["x_in"] for pt in hole_loop),
            "max_x_in": max(pt["x_in"] for pt in hole_loop),
            "min_y_in": min(pt["y_in"] for pt in hole_loop),
            "max_y_in": max(pt["y_in"] for pt in hole_loop)
        }
        if hole_bounds["min_x_in"] < outer_bounds["min_x_in"] - 1e-4 or \
                hole_bounds["max_x_in"] > outer_bounds["max_x_in"] + 1e-4 or \
                hole_bounds["min_y_in"] < outer_bounds["min_y_in"] - 1e-4 or \
                hole_bounds["max_y_in"] > outer_bounds["max_y_in"] + 1e-4:
            continue
        valid_holes.append(hole_loop)

    return {
        "previewOuterLoopSource": "preview-clip",
        "previewOuterLoopSourceDetail": "global-preview2d-rectangular-clip",
        "outerLoop": outer_loop,
        "holeLoops": valid_holes,
        "previewOuterLoopVertexCount": len(outer_loop),
        "previewHoleLoopCount": len(valid_holes),
        "primaryContourMin_in": round(start_primary, 4),
        "primaryContourMax_in": round(end_primary, 4),
        "clipBounds": {
            "min_x_in": round(clip_min_x, 4),
            "max_x_in": round(clip_max_x, 4),
            "min_y_in": round(clip_min_y, 4),
            "max_y_in": round(clip_max_y, 4)
        }
    }


def _build_flange_branch_payload(line_info, intervals):
    axis = line_info.get("axis")
    orth_in = round(line_info.get("orth_in", 0.0), 4)
    branches = []
    for idx, (start_in, end_in) in enumerate(intervals, start=1):
        start_in = round(start_in, 4)
        end_in = round(end_in, 4)
        branch = {
            "branchIndex": idx,
            "start_primary_in": start_in,
            "end_primary_in": end_in,
            "mid_primary_in": round((start_in + end_in) / 2.0, 4),
            "length_in": round(max(0.0, end_in - start_in), 4),
            "orth_in": orth_in,
            "axis": axis
        }
        if axis == "X":
            branch["start_x_in"] = start_in
            branch["end_x_in"] = end_in
            branch["mid_x_in"] = round((start_in + end_in) / 2.0, 4)
            branch["start_y_in"] = orth_in
            branch["end_y_in"] = orth_in
            branch["mid_y_in"] = orth_in
        else:
            branch["start_x_in"] = orth_in
            branch["end_x_in"] = orth_in
            branch["mid_x_in"] = orth_in
            branch["start_y_in"] = start_in
            branch["end_y_in"] = end_in
            branch["mid_y_in"] = round((start_in + end_in) / 2.0, 4)
        branches.append(branch)
    return branches


def _annotate_flange_branches_with_preview_sections(item, preview2d):
    branches = item.get("flangeBranches") or []
    if not branches:
        return

    axis = item.get("axis")
    closest_side = item.get("closest_side", "NEG")
    orth_in = float(item.get("orth_in", item.get("mid_x_in", 0.0) if axis == "Y" else item.get("mid_y_in", 0.0)))
    annotated = []
    for branch in branches:
        branch_item = dict(branch)
        if axis == "Y":
            sample_y = float(branch_item.get("mid_y_in", 0.0))
            spans = _collect_preview2d_spans_at_y(preview2d, sample_y)
            branch_item["contourSpans"] = spans
            active_span = next((span for span in spans
                                if span["start_x_in"] - 1e-4 <= orth_in <= span["end_x_in"] + 1e-4), None)
            if active_span:
                branch_item["contourSpanStartX_in"] = round(active_span["start_x_in"], 4)
                branch_item["contourSpanEndX_in"] = round(active_span["end_x_in"], 4)
                if closest_side == "NEG":
                    branch_item["outboardLegFlat_in"] = round(max(0.0, orth_in - active_span["start_x_in"]), 4)
                else:
                    branch_item["outboardLegFlat_in"] = round(max(0.0, active_span["end_x_in"] - orth_in), 4)
        else:
            sample_x = float(branch_item.get("mid_x_in", 0.0))
            spans = _collect_preview2d_spans_at_x(preview2d, sample_x)
            branch_item["contourSpans"] = spans
            active_span = next((span for span in spans
                                if span["start_y_in"] - 1e-4 <= orth_in <= span["end_y_in"] + 1e-4), None)
            if active_span:
                branch_item["contourSpanStartY_in"] = round(active_span["start_y_in"], 4)
                branch_item["contourSpanEndY_in"] = round(active_span["end_y_in"], 4)
                if closest_side == "NEG":
                    branch_item["outboardLegFlat_in"] = round(max(0.0, orth_in - active_span["start_y_in"]), 4)
                else:
                    branch_item["outboardLegFlat_in"] = round(max(0.0, active_span["end_y_in"] - orth_in), 4)
        branch_item["branchInstanceId"] = branch_item.get("hiddenBranchId")
        branch_geometry = _clip_branch_preview_geometry(preview2d, item, branch_item)
        if branch_geometry:
            branch_item["previewOuterLoop"] = branch_geometry.get("outerLoop", [])
            branch_item["previewHoleLoops"] = branch_geometry.get("holeLoops", [])
            branch_item["previewOuterLoopSource"] = branch_geometry.get("previewOuterLoopSource", "preview-clip")
            branch_item["previewOuterLoopSourceDetail"] = branch_geometry.get("previewOuterLoopSourceDetail", "global-preview2d-rectangular-clip")
            branch_item["previewOuterLoopVertexCount"] = branch_geometry.get("previewOuterLoopVertexCount", len(branch_item["previewOuterLoop"]))
            branch_item["previewHoleLoopCount"] = branch_geometry.get("previewHoleLoopCount", len(branch_item["previewHoleLoops"]))
            branch_item["previewClipBounds"] = branch_geometry.get("clipBounds", {})
            if "primaryContourMin_in" in branch_geometry:
                branch_item["primaryContourMin_in"] = branch_geometry.get("primaryContourMin_in")
            if "primaryContourMax_in" in branch_geometry:
                branch_item["primaryContourMax_in"] = branch_geometry.get("primaryContourMax_in")
        _annotate_branch_mount_and_free_edges(branch_item, item)
        annotated.append(branch_item)

    item["flangeBranches"] = annotated


def _annotate_bends_with_preview_sections(bends, preview2d):
    if not bends or not preview2d:
        return bends

    annotated = []
    for bend in bends:
        item = dict(bend)
        item["bendLineInstanceId"] = f"BENDLINE:{item.get('id', 0)}"
        axis = item.get("axis", "Y")
        orth_in = float(item.get("mid_x_in", 0.0) if axis == "Y" else item.get("mid_y_in", 0.0))
        start_primary = float(item.get("start_y_in", 0.0) if axis == "Y" else item.get("start_x_in", 0.0))
        end_primary = float(item.get("end_y_in", 0.0) if axis == "Y" else item.get("end_x_in", 0.0))
        item["hingeStartVertexId"] = f"V:{axis}:{orth_in:.4f}:{start_primary:.4f}"
        item["hingeEndVertexId"] = f"V:{axis}:{orth_in:.4f}:{end_primary:.4f}"
        item["hingeMid_x_in"] = round((float(item.get("start_x_in", 0.0)) + float(item.get("end_x_in", 0.0))) / 2.0, 4)
        item["hingeMid_y_in"] = round((float(item.get("start_y_in", 0.0)) + float(item.get("end_y_in", 0.0))) / 2.0, 4)
        item["hingeDir_x"] = 0.0 if axis == "Y" else 1.0
        item["hingeDir_y"] = 1.0 if axis == "Y" else 0.0
        if item.get("parentHiddenBranchId"):
            item["parentBranchInstanceId"] = item.get("parentHiddenBranchId")
        mid_y_in = float(item.get("mid_y_in", (item.get("start_y_in", 0.0) + item.get("end_y_in", 0.0)) / 2.0))
        mid_x_in = float(item.get("mid_x_in", (item.get("start_x_in", 0.0) + item.get("end_x_in", 0.0)) / 2.0))
        # Bug 8 fix: dispatch span collection by axis.
        # For Y-axis bends (bend line runs along Y), sample spans at the bend's
        # Y midpoint — producing X-axis spans (start_x_in / end_x_in).
        # For X-axis bends (bend line runs along X), sample at the bend's
        # X midpoint — producing Y-axis spans (start_y_in / end_y_in).
        if axis == "X":
            spans = _collect_preview2d_spans_at_x(preview2d, mid_x_in)
            item["contourSectionX_in"] = round(mid_x_in, 4)
        else:
            spans = _collect_preview2d_spans_at_y(preview2d, mid_y_in)
            item["contourSectionY_in"] = round(mid_y_in, 4)
        item["contourSpans"] = spans
        _annotate_flange_branches_with_preview_sections(item, preview2d)

        if not spans:
            annotated.append(item)
            continue

        active_index = None
        best_distance = None
        if axis == "X":
            # X-axis bend: spans are Y-axis intervals; match against orth coord (mid_y_in)
            for idx, span in enumerate(spans):
                start_coord = span["start_y_in"]
                end_coord = span["end_y_in"]
                if start_coord - 1e-4 <= mid_y_in <= end_coord + 1e-4:
                    active_index = idx
                    break
                center_coord = (start_coord + end_coord) / 2.0
                distance = abs(center_coord - mid_y_in)
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    active_index = idx
        else:
            # Y-axis bend: spans are X-axis intervals; match against orth coord (mid_x_in)
            for idx, span in enumerate(spans):
                start_coord = span["start_x_in"]
                end_coord = span["end_x_in"]
                if start_coord - 1e-4 <= mid_x_in <= end_coord + 1e-4:
                    active_index = idx
                    break
                center_coord = (start_coord + end_coord) / 2.0
                distance = abs(center_coord - mid_x_in)
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    active_index = idx

        if active_index is None:
            annotated.append(item)
            continue

        span = spans[active_index]
        item["contourSpanIndex"] = int(active_index)
        if axis == "X":
            item["contourSpanStartY_in"] = round(span["start_y_in"], 4)
            item["contourSpanEndY_in"] = round(span["end_y_in"], 4)
            item["contourLeftLegFlat_in"] = round(max(0.0, mid_y_in - span["start_y_in"]), 4)
            item["contourRightLegFlat_in"] = round(max(0.0, span["end_y_in"] - mid_y_in), 4)
        else:
            item["contourSpanStartX_in"] = round(span["start_x_in"], 4)
            item["contourSpanEndX_in"] = round(span["end_x_in"], 4)
            item["contourLeftLegFlat_in"] = round(max(0.0, mid_x_in - span["start_x_in"]), 4)
            item["contourRightLegFlat_in"] = round(max(0.0, span["end_x_in"] - mid_x_in), 4)
        annotated.append(item)

    return annotated


def _copy_preview_points(points):
    copied = []
    for point in points or []:
        try:
            copied.append(_make_point(point.get("x_in", 0.0), point.get("y_in", 0.0)))
        except Exception:
            continue
    return copied


def _preview_loop_records(preview_loops):
    records = []
    for source_index, loop in enumerate(preview_loops or []):
        points = _dedupe_loop_points(_copy_preview_points((loop or {}).get("points") or []))
        if len(points) < 3:
            continue
        signed_area = _loop_area(points)
        records.append({
            "sourceIndex": source_index,
            "declaredOuter": (loop or {}).get("outer") is True,
            "points": points,
            "signedArea": signed_area,
            "absoluteArea": abs(signed_area)
        })
    return records


def _classify_preview_material_loops(preview_loops):
    records = _preview_loop_records(preview_loops)
    declared_outers = [record for record in records if record["declaredOuter"]]
    warnings = []
    classification = "declared-outer"

    if declared_outers:
        root = max(declared_outers, key=lambda record: record["absoluteArea"])
        if len(declared_outers) > 1:
            warnings.append(f"multiple-declared-outer-loops:{len(declared_outers)}")
            classification = "largest-declared-outer"
    elif records:
        root = max(records, key=lambda record: record["absoluteArea"])
        warnings.append(f"missing-declared-outer-loop:fallback-source-index:{root['sourceIndex']}")
        classification = "largest-area-fallback"
    else:
        return None, [], warnings, "rectangle-fallback", records

    holes = [record for record in records if record is not root]
    return root, holes, warnings, classification, records


def _preview_loop_repeated_vertex_count(points):
    seen = set()
    repeated = 0
    for point in _dedupe_loop_points(points or []):
        key = (round(float(point.get("x_in", 0.0)), 4), round(float(point.get("y_in", 0.0)), 4))
        if key in seen:
            repeated += 1
        else:
            seen.add(key)
    return repeated


def _rectangle_loop(width_in, length_in):
    width = max(0.001, float(width_in or 1.0))
    length = max(0.001, float(length_in or 1.0))
    return [
        _make_point(0.0, 0.0),
        _make_point(width, 0.0),
        _make_point(width, length),
        _make_point(0.0, length)
    ]


def _graph_point_from_bend(bend, prefix):
    return _make_point(bend.get(f"{prefix}_x_in", 0.0), bend.get(f"{prefix}_y_in", 0.0))


def _resolve_graph_panel_id(branch, bend_id, branch_index):
    return (branch.get("branchInstanceId") or branch.get("hiddenBranchId") or
            f"BEND:{bend_id}:FLANGE:{branch_index}")


def _graph_identity_values(*items):
    values = []
    seen = set()
    for item in items:
        if not item:
            continue
        value = str(item).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        values.append(value)
    return values


def _graph_branch_identities(branch):
    return _graph_identity_values(
        branch.get("branchInstanceId"),
        branch.get("hiddenBranchId"),
        branch.get("flangeId")
    )


def _graph_parent_candidates(bend, branch):
    return _graph_identity_values(
        branch.get("parentBranchInstanceId"),
        branch.get("parentHiddenBranchId"),
        branch.get("parentFlangeId"),
        bend.get("parentBranchInstanceId"),
        bend.get("parentHiddenBranchId"),
        bend.get("parentFlangeId")
    )


def _unique_graph_panel_id(panel_id, panel_ids):
    candidate = str(panel_id or "").strip() or "PANEL"
    if candidate not in panel_ids:
        return candidate
    suffix = 2
    while f"{candidate}#{suffix}" in panel_ids:
        suffix += 1
    return f"{candidate}#{suffix}"


def _graph_panel_depth(panel_id, parent_by_panel):
    depth = 0
    seen = set()
    parent_id = parent_by_panel.get(panel_id)
    while parent_id and parent_id != "ROOT" and parent_id not in seen:
        seen.add(parent_id)
        depth += 1
        parent_id = parent_by_panel.get(parent_id)
    return depth


def _round4(value):
    return round(float(value), 4)


def _canonical_complementary_angle_degrees(bend_angle_degrees):
    return _round4(abs(180.0 - abs(float(bend_angle_degrees or 0.0))))


def _canonical_bend_allowance(inside_radius_in, thickness_in, k_factor, bend_angle_degrees):
    angle_radians = math.radians(abs(float(bend_angle_degrees or 0.0)))
    return _round4((float(inside_radius_in) + float(k_factor) * float(thickness_in)) * angle_radians)


def _canonical_outside_setback(inside_radius_in, thickness_in, bend_angle_degrees):
    absolute_angle = abs(float(bend_angle_degrees or 0.0))
    if absolute_angle <= 0.0:
        return 0.0
    return _round4(math.tan(math.radians(absolute_angle / 2.0)) * (float(inside_radius_in) + float(thickness_in)))


def _canonical_bend_deduction(inside_radius_in, thickness_in, k_factor, bend_angle_degrees):
    outside_setback = _canonical_outside_setback(inside_radius_in, thickness_in, bend_angle_degrees)
    bend_allowance = _canonical_bend_allowance(inside_radius_in, thickness_in, k_factor, bend_angle_degrees)
    return _round4(2.0 * outside_setback - bend_allowance)


_V5_TOPOLOGY_TOLERANCE_IN = 1.0e-4


def _v5_xy(point):
    return float(point.get("x_in", 0.0)), float(point.get("y_in", 0.0))


def _v5_point_key(point):
    x, y = _v5_xy(point)
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    return int(round(x / tolerance)), int(round(y / tolerance))


def _v5_point_from_key(key):
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    return _make_point(key[0] * tolerance, key[1] * tolerance)


def _v5_cross(ax, ay, bx, by):
    return ax * by - ay * bx


def _v5_point_on_segment(point, start, end):
    px, py = _v5_xy(point)
    ax, ay = _v5_xy(start)
    bx, by = _v5_xy(end)
    dx = bx - ax
    dy = by - ay
    length = math.hypot(dx, dy)
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    if length <= tolerance:
        return math.hypot(px - ax, py - ay) <= tolerance
    # Perpendicular distance <= tolerance; max(1, length) let short arc chords
    # (corner reliefs) claim points up to tolerance/length away.
    if abs(_v5_cross(dx, dy, px - ax, py - ay)) > tolerance * length:
        return False
    projection = (px - ax) * dx + (py - ay) * dy
    return -tolerance * length <= projection <= length * length + tolerance * length


def _v5_segment_intersection_parameters(left, right):
    # Parametric r x s test; parallel check is angle-relative (quillon gate).
    ax, ay = _v5_xy(left["start"])
    bx, by = _v5_xy(left["end"])
    cx, cy = _v5_xy(right["start"])
    dx, dy = _v5_xy(right["end"])
    rx, ry = bx - ax, by - ay
    sx, sy = dx - cx, dy - cy
    denominator = _v5_cross(rx, ry, sx, sy)
    qpx, qpy = cx - ax, cy - ay
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    left_len = math.hypot(rx, ry)
    right_len = math.hypot(sx, sy)
    scale = max(1.0, left_len, right_len)
    # Parallel test on the sine of the angle: tessellated arcs give ~0.005 in segments whose
    # raw cross product falls below an absolute tolerance even when perpendicular.
    if abs(denominator) > tolerance * max(left_len * right_len, tolerance):
        left_t = _v5_cross(qpx, qpy, sx, sy) / denominator
        right_t = _v5_cross(qpx, qpy, rx, ry) / denominator
        if -tolerance <= left_t <= 1.0 + tolerance and -tolerance <= right_t <= 1.0 + tolerance:
            return [(max(0.0, min(1.0, left_t)), max(0.0, min(1.0, right_t)))]
        return []
    if abs(_v5_cross(qpx, qpy, rx, ry)) > tolerance * max(left_len, tolerance):
        return []

    result = []
    left_length_sq = rx * rx + ry * ry
    right_length_sq = sx * sx + sy * sy
    if left_length_sq <= tolerance * tolerance or right_length_sq <= tolerance * tolerance:
        return result
    endpoint_pairs = [
        (left["start"], 0.0, right, right_length_sq, sx, sy, cx, cy, True),
        (left["end"], 1.0, right, right_length_sq, sx, sy, cx, cy, True),
        (right["start"], 0.0, left, left_length_sq, rx, ry, ax, ay, False),
        (right["end"], 1.0, left, left_length_sq, rx, ry, ax, ay, False),
    ]
    for point, own_t, other, other_length_sq, ox, oy, origin_x, origin_y, from_left in endpoint_pairs:
        if not _v5_point_on_segment(point, other["start"], other["end"]):
            continue
        px, py = _v5_xy(point)
        other_t = ((px - origin_x) * ox + (py - origin_y) * oy) / other_length_sq
        pair = (own_t, other_t) if from_left else (other_t, own_t)
        pair = (max(0.0, min(1.0, pair[0])), max(0.0, min(1.0, pair[1])))
        if not any(abs(pair[0] - existing[0]) <= tolerance and abs(pair[1] - existing[1]) <= tolerance for existing in result):
            result.append(pair)
    return result


def _v5_segment_margin(length):
    """Cover the exact contact predicates when selecting pairs of segments.

    A nonparallel intersection can extend either end by tolerance * length.
    For endpoint contacts, _v5_point_on_segment allows one tolerance along
    and one across the segment, so two tolerances cover either world axis.
    Segments shorter than the tolerance use a radius of one tolerance.
    """
    return _V5_TOPOLOGY_TOLERANCE_IN * (length + 2.0)


def _v5_segment_box(start, end):
    ax, ay = _v5_xy(start)
    bx, by = _v5_xy(end)
    margin = _v5_segment_margin(math.hypot(bx - ax, by - ay))
    return (min(ax, bx) - margin, min(ay, by) - margin, max(ax, bx) + margin, max(ay, by) + margin)


def _v5_box_pairs(boxes):
    """Index pairs (i < j) whose boxes overlap (sort-and-sweep on x)."""
    order = sorted(range(len(boxes)), key=lambda index: boxes[index][0])
    pairs = []
    for position, left in enumerate(order):
        lbox = boxes[left]
        for next_position in range(position + 1, len(order)):
            right = order[next_position]
            rbox = boxes[right]
            if rbox[0] > lbox[2]:
                break
            if rbox[1] <= lbox[3] and lbox[1] <= rbox[3]:
                pairs.append((left, right) if left < right else (right, left))
    pairs.sort()
    return pairs


def _v5_cross_box_pairs(left_boxes, right_boxes):
    """Pairs (i, j) with left_boxes[i] overlapping right_boxes[j], in (i, j) order."""
    items = sorted([(box[0], 0, index) for index, box in enumerate(left_boxes)] +
                   [(box[0], 1, index) for index, box in enumerate(right_boxes)])
    pairs = []
    for position, (_, side, index) in enumerate(items):
        box = (left_boxes if side == 0 else right_boxes)[index]
        for next_position in range(position + 1, len(items)):
            _, other_side, other_index = items[next_position]
            other = (left_boxes if other_side == 0 else right_boxes)[other_index]
            if other[0] > box[2]:
                break
            if other_side == side or other[1] > box[3] or box[1] > other[3]:
                continue
            pairs.append((index, other_index) if side == 0 else (other_index, index))
    pairs.sort()
    return pairs


def _v5_loop_edge_boxes(points):
    return [_v5_segment_box(points[index], points[(index + 1) % len(points)]) for index in range(len(points))]


# Canonical loops and hole bounds are immutable within one graph build.
_V5_LOOP_CACHE = None


def _v5_loop_data(points):
    cache = _V5_LOOP_CACHE
    if cache is not None:
        entry = cache.get(id(points))
        if entry is not None and entry[0] is points and entry[1] == len(points):
            return entry[2]
    xs = []
    ys = []
    for point in points:
        x, y = _v5_xy(point)
        xs.append(x)
        ys.append(y)
    edge_boxes = _v5_loop_edge_boxes(points)
    reach = max(1.0e-6, max(_v5_segment_margin(math.hypot(xs[(i + 1) % len(xs)] - xs[i], ys[(i + 1) % len(ys)] - ys[i]))
                            for i in range(len(xs))))
    bbox = (min(xs) - reach, min(ys) - reach, max(xs) + reach, max(ys) + reach)
    rows = None
    scale = 0
    if (cache is not None and len(points) >= 32 and bbox[3] > bbox[1]
            and all(math.isfinite(value) for value in ys) and math.isfinite(bbox[3] - bbox[1])):
        count = min(128, math.isqrt(len(points)))
        scale = count / (bbox[3] - bbox[1])
        ranges = [(max(0, min(count - 1, int((box[1] - bbox[1]) * scale))),
                   max(0, min(count - 1, int((box[3] - bbox[1]) * scale)))) for box in edge_boxes]
        if sum(last - first + 1 for first, last in ranges) <= 8 * len(points):
            rows = [[] for _ in range(count)]
            for index, (first, last) in enumerate(ranges):
                for row in range(first, last + 1):
                    rows[row].append(index)
    data = (xs, ys, edge_boxes, bbox, rows, scale)
    if cache is not None:
        cache[id(points)] = (points, len(points), data)
    return data


def _v5_point_in_loop(point, points, include_boundary=True):
    if not points or len(points) < 3:
        return False
    xs, ys, edge_boxes, bbox, rows, scale = _v5_loop_data(points)
    x, y = _v5_xy(point)
    # Outside the grown box no edge can contain the point and the ray crossings
    # are even, so both the boundary test and the parity test return False.
    if x < bbox[0] or x > bbox[2] or y < bbox[1] or y > bbox[3]:
        return False
    count = len(points)
    # A crossing ray and a possible boundary contact both require the edge's
    # tolerance-expanded Y interval to include this row. Keep original edge order.
    edges = rows[min(len(rows) - 1, int((y - bbox[1]) * scale))] if rows and math.isfinite(y) else range(count)
    if include_boundary:
        for index in edges:
            box = edge_boxes[index]
            if x < box[0] or x > box[2] or y < box[1] or y > box[3]:
                continue
            if _v5_point_on_segment(point, points[index], points[(index + 1) % count]):
                return True
    inside = False
    for index in edges:
        ay = ys[index]
        by = ys[(index + 1) % count]
        if (ay > y) == (by > y):
            continue
        ax = xs[index]
        bx = xs[(index + 1) % count]
        if ax + (y - ay) * (bx - ax) / (by - ay) > x:
            inside = not inside
    return inside


def _v5_point_in_material(point, outer_loop, hole_loops, include_boundary=True):
    if not _v5_point_in_loop(point, outer_loop, include_boundary):
        return False
    holes = hole_loops
    cache = _V5_LOOP_CACHE
    if cache is not None and len(hole_loops) >= 8:
        key = ("holeBounds", id(hole_loops))
        entry = cache.get(key)
        if entry is None:
            # Use the same expanded boxes as the individual point-in-loop test.
            bounds = [(hole, *_v5_loop_data(hole)[3]) for hole in hole_loops if len(hole) >= 3]
            cache[key] = (hole_loops, bounds)
        else:
            bounds = entry[1]
        x, y = _v5_xy(point)
        holes = (hole for hole, xmin, ymin, xmax, ymax in bounds
                 if xmin <= x <= xmax and ymin <= y <= ymax)
    for hole in holes:
        if not _v5_point_in_loop(point, hole, False):
            continue
        # A vertex snapped onto a hole edge is still material boundary.
        if include_boundary and any(
                _v5_point_on_segment(point, hole[index], hole[(index + 1) % len(hole)])
                for index in range(len(hole))):
            continue
        return False
    return True


def _v5_loop_centroid(points):
    signed_area = _loop_area(points)
    if abs(signed_area) <= 1.0e-12:
        return _make_point(
            sum(_v5_xy(point)[0] for point in points) / max(1, len(points)),
            sum(_v5_xy(point)[1] for point in points) / max(1, len(points)))
    cx = 0.0
    cy = 0.0
    for index in range(len(points)):
        ax, ay = _v5_xy(points[index])
        bx, by = _v5_xy(points[(index + 1) % len(points)])
        cross = ax * by - bx * ay
        cx += (ax + bx) * cross
        cy += (ay + by) * cross
    return _make_point(cx / (6.0 * signed_area), cy / (6.0 * signed_area))


def _v5_face_sample(points, outer_loop, hole_loops):
    centroid = _v5_loop_centroid(points)
    if _v5_point_in_material(centroid, outer_loop, hole_loops, False) and _v5_point_in_loop(centroid, points, False):
        return centroid
    for index in range(len(points)):
        ax, ay = _v5_xy(points[index])
        bx, by = _v5_xy(points[(index + 1) % len(points)])
        length = math.hypot(bx - ax, by - ay)
        if length <= _V5_TOPOLOGY_TOLERANCE_IN:
            continue
        nx = -(by - ay) / length
        ny = (bx - ax) / length
        for inset in (0.0002, 0.001, 0.005, 0.02):
            sample = _make_point((ax + bx) / 2.0 + nx * inset, (ay + by) / 2.0 + ny * inset)
            if _v5_point_in_material(sample, outer_loop, hole_loops, False) and _v5_point_in_loop(sample, points, False):
                return sample
    return None


def _v5_canonical_loop(points):
    cleaned = _dedupe_loop_points(points)
    if len(cleaned) < 3:
        return []
    if _loop_area(cleaned) < 0.0:
        cleaned = list(reversed(cleaned))
    keys = [_v5_point_key(point) for point in cleaned]
    start = min(range(len(keys)), key=lambda index: keys[index:] + keys[:index])
    return cleaned[start:] + cleaned[:start]


def _v5_loop_signature(points):
    return ";".join(f"{key[0]},{key[1]}" for key in map(_v5_point_key, _v5_canonical_loop(points)))


def _v5_bend_segment(bend):
    start = _make_point(
        bend.get("hinge_start_x_in", bend.get("start_x_in", 0.0)),
        bend.get("hinge_start_y_in", bend.get("start_y_in", 0.0)))
    end = _make_point(
        bend.get("hinge_end_x_in", bend.get("end_x_in", 0.0)),
        bend.get("hinge_end_y_in", bend.get("end_y_in", 0.0)))
    if _v5_point_key(start) == _v5_point_key(end):
        return None
    return {"start": start, "end": end, "sourceBendIds": {str(bend.get("id", ""))}, "boundaryKinds": set()}


def _v5_bend_segments(bend):
    """Return every physical flat-pattern span represented by a bend.

    A Fusion bend line can be split into multiple edge records, for example by
    a hole or another topological boundary.  The old exporter collapsed those
    records to the first edge and consequently lost the real hinge endpoints.
    Keep the explicit span list when present; only use the legacy single span
    fields for hand-authored/older payloads.
    """
    raw_segments = bend.get("hingeSegments")
    if raw_segments is None:
        segment = _v5_bend_segment(bend)
        return [segment] if segment is not None else []
    if not isinstance(raw_segments, list) or not raw_segments:
        return []

    result = []
    for raw_segment in raw_segments:
        if isinstance(raw_segment, dict):
            start = raw_segment.get("start")
            end = raw_segment.get("end")
        elif isinstance(raw_segment, (list, tuple)) and len(raw_segment) == 2:
            start, end = raw_segment
        else:
            return []
        if not isinstance(start, dict) or not isinstance(end, dict):
            return []
        start = _make_point(start.get("x_in", 0.0), start.get("y_in", 0.0))
        end = _make_point(end.get("x_in", 0.0), end.get("y_in", 0.0))
        if _v5_point_key(start) == _v5_point_key(end):
            return []
        result.append({
            "start": start,
            "end": end,
            "sourceBendIds": {str(bend.get("id", ""))},
            "boundaryKinds": set()
        })
    return result


def _v5_validate_hinge_segments(bend, segments):
    """Validate physical spans against the bend's declared straight hinge.

    A list of spans is useful only when it is a lossless subdivision of one
    straight hinge.  Do not let a malformed or diagonal span get projected
    onto an unrelated envelope; that would create a plausible but incorrect
    panel graph.
    """
    source = _v5_bend_segment(bend)
    if source is None or not segments:
        raise ValueError(f"invalid-hinge-segments:{bend.get('id', '')}")
    ax, ay = _v5_xy(source["start"])
    bx, by = _v5_xy(source["end"])
    dx, dy = bx - ax, by - ay
    length = math.hypot(dx, dy)
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    if length <= tolerance:
        raise ValueError(f"degenerate-declared-hinge:{bend.get('id', '')}")
    ux, uy = dx / length, dy / length
    intervals = []
    for segment in segments:
        start = segment.get("start")
        end = segment.get("end")
        if not isinstance(start, dict) or not isinstance(end, dict):
            raise ValueError(f"invalid-hinge-segment:{bend.get('id', '')}")
        sx, sy = _v5_xy(start)
        ex, ey = _v5_xy(end)
        segment_length = math.hypot(ex - sx, ey - sy)
        if not all(math.isfinite(value) for value in (sx, sy, ex, ey)) or segment_length <= tolerance:
            raise ValueError(f"degenerate-hinge-segment:{bend.get('id', '')}")
        for point in (start, end):
            px, py = _v5_xy(point)
            cross = _v5_cross(ux, uy, px - ax, py - ay)
            if abs(cross) > tolerance:
                raise ValueError(f"non-collinear-hinge-segment:{bend.get('id', '')}")
            parameter = (px - ax) * ux + (py - ay) * uy
            if parameter < -tolerance or parameter > length + tolerance:
                raise ValueError(f"hinge-segment-outside-declared-hinge:{bend.get('id', '')}")
        start_parameter = (sx - ax) * ux + (sy - ay) * uy
        end_parameter = (ex - ax) * ux + (ey - ay) * uy
        intervals.append((min(start_parameter, end_parameter), max(start_parameter, end_parameter)))
    intervals.sort(key=lambda item: (item[0], item[1]))
    if intervals[0][0] > tolerance:
        raise ValueError(f"incomplete-hinge-segment-coverage:{bend.get('id', '')}:start")
    previous_end = 0.0
    for start_parameter, end_parameter in intervals:
        if start_parameter < previous_end - tolerance:
            raise ValueError(f"overlapping-hinge-segments:{bend.get('id', '')}")
        previous_end = max(previous_end, end_parameter)
    if previous_end < length - tolerance:
        raise ValueError(f"incomplete-hinge-segment-coverage:{bend.get('id', '')}:end")


def _v5_validate_bend_endpoint_adjacency(material_segments, bends_by_id, outer_loop, hole_loops):
    """Reject bend terminals that cannot split the material into two faces.

    A physical hinge may terminate at a material boundary or at another
    topological segment.  A terminal floating inside material is a dangling
    graph edge: allowing the face walker to consume it creates a degenerate
    loop and obscures the actual source defect.
    """
    incident_count = {}
    for segment in material_segments:
        incident_count[segment["startKey"]] = incident_count.get(segment["startKey"], 0) + 1
        incident_count[segment["endKey"]] = incident_count.get(segment["endKey"], 0) + 1
    boundaries = [outer_loop] + list(hole_loops)
    for bend_id, bend in bends_by_id.items():
        declared = _v5_bend_segment(bend)
        if declared is None:
            raise ValueError(f"invalid-hinge-segments:{bend_id}")
        for endpoint in (declared["start"], declared["end"]):
            on_boundary = any(
                _v5_point_on_segment(endpoint, boundary[index], boundary[(index + 1) % len(boundary)])
                for boundary in boundaries
                for index in range(len(boundary)))
            endpoint_key = _v5_point_key(endpoint)
            if not on_boundary and incident_count.get(endpoint_key, 0) < 2:
                raise ValueError(f"unresolved-bend-adjacency:{bend_id}")


def _v5_loop_self_intersects(points):
    if len(points) < 3:
        return True
    count = len(points)
    for left_index, right_index in _v5_box_pairs(_v5_loop_data(points)[2]):
        if right_index == (left_index + 1) % count or (right_index + 1) % count == left_index:
            continue
        left = {"start": points[left_index], "end": points[(left_index + 1) % count]}
        right = {"start": points[right_index], "end": points[(right_index + 1) % count]}
        if _v5_segment_intersection_parameters(left, right):
            return True
    return False


def _v5_loops_intersect(left_points, right_points):
    if not left_points or not right_points:
        return False
    left_count = len(left_points)
    right_count = len(right_points)
    for left_index, right_index in _v5_cross_box_pairs(
            _v5_loop_data(left_points)[2], _v5_loop_data(right_points)[2]):
        left = {"start": left_points[left_index], "end": left_points[(left_index + 1) % left_count]}
        right = {"start": right_points[right_index], "end": right_points[(right_index + 1) % right_count]}
        if _v5_segment_intersection_parameters(left, right):
            return True
    return False


def _v5_validate_material_loops(outer_loop, hole_loops):
    if len(outer_loop) < 3 or abs(_loop_area(outer_loop)) <= _V5_TOPOLOGY_TOLERANCE_IN ** 2:
        raise ValueError("invalid-material-outer-loop")
    if _v5_loop_self_intersects(outer_loop):
        raise ValueError("self-intersecting-material-outer-loop")
    previous_bounds = []
    samples = {}
    for hole_index, hole in enumerate(hole_loops):
        if len(hole) < 3 or abs(_loop_area(hole)) <= _V5_TOPOLOGY_TOLERANCE_IN ** 2:
            raise ValueError(f"invalid-material-hole:{hole_index}")
        if _v5_loop_self_intersects(hole):
            raise ValueError(f"self-intersecting-material-hole:{hole_index}")
        if _v5_loops_intersect(outer_loop, hole):
            raise ValueError(f"material-hole-touches-outer-boundary:{hole_index}")
        if not all(_v5_point_in_loop(point, outer_loop, False) for point in hole):
            raise ValueError(f"material-hole-outside-outer-boundary:{hole_index}")
        bounds = _v5_loop_data(hole)[3]
        for previous_index, other in enumerate(previous_bounds):
            # These bounds already include the full edge predicate tolerances.
            # Disjoint holes cannot intersect or contain each other's interior.
            if bounds[0] > other[2] or other[0] > bounds[2] or bounds[1] > other[3] or other[1] > bounds[3]:
                continue
            previous = hole_loops[previous_index]
            if _v5_loops_intersect(previous, hole):
                raise ValueError(f"material-holes-intersect:{previous_index}:{hole_index}")
            if previous_index not in samples:
                samples[previous_index] = _v5_face_sample(previous, previous, [])
            if hole_index not in samples:
                samples[hole_index] = _v5_face_sample(hole, hole, [])
            previous_sample, hole_sample = samples[previous_index], samples[hole_index]
            if (previous_sample and _v5_point_in_loop(previous_sample, hole, False)) or \
                    (hole_sample and _v5_point_in_loop(hole_sample, previous, False)):
                raise ValueError(f"nested-material-holes-unsupported:{previous_index}:{hole_index}")
        previous_bounds.append(bounds)


def _v5_validate_profile_authority(preview2d, loop_records):
    if str(preview2d.get("surfaceType", "")).lower() != "plane":
        raise ValueError("flat-pattern-profile-surface-not-planar")
    integrity = preview2d.get("loopIntegrity")
    if not isinstance(integrity, list) or len(integrity) != len(loop_records):
        raise ValueError("flat-pattern-loop-integrity-missing")
    by_index = {int(item.get("loopIndex", -1)): item for item in integrity if isinstance(item, dict)}
    for record in loop_records:
        item = by_index.get(int(record["sourceIndex"]))
        if item is None:
            raise ValueError(f"flat-pattern-loop-integrity-missing:{record['sourceIndex']}")
        try:
            discontinuity_count = int(item["discontinuityCount"])
            closure_gap = float(item["closureGap_in"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"flat-pattern-loop-integrity-invalid:{record['sourceIndex']}")
        if not math.isfinite(closure_gap):
            raise ValueError(f"flat-pattern-loop-integrity-invalid:{record['sourceIndex']}")
        if discontinuity_count != 0:
            raise ValueError(f"flat-pattern-loop-discontinuous:{record['sourceIndex']}")
        if closure_gap > _V5_TOPOLOGY_TOLERANCE_IN:
            raise ValueError(f"flat-pattern-loop-open:{record['sourceIndex']}")


def _v5_validate_bend_contract(bends):
    sequence_ids = set()
    for bend in bends:
        bend_id = str(bend.get("id", ""))
        if bend.get("isStraight") is not True:
            raise ValueError(f"non-straight-or-unverified-bend:{bend_id}")
        try:
            sequence = int(bend.get("sequenceHint", 0))
            angle = float(bend.get("angle_deg", 0.0))
        except (TypeError, ValueError):
            raise ValueError(f"invalid-bend-metadata:{bend_id}")
        if sequence <= 0 or sequence in sequence_ids:
            raise ValueError(f"duplicate-or-invalid-bend-sequence:{bend_id}:{sequence}")
        sequence_ids.add(sequence)
        if not 0.0 < angle <= 180.0:
            raise ValueError(f"invalid-bend-angle:{bend_id}:{angle}")
        if str(bend.get("direction", "")).upper() not in ("UP", "DOWN"):
            raise ValueError(f"invalid-bend-direction:{bend_id}")
        _v5_validate_hinge_segments(bend, _v5_bend_segments(bend))


def _v5_line_segment_intersection_parameter(line_start, line_end, segment_start, segment_end):
    ax, ay = _v5_xy(line_start)
    bx, by = _v5_xy(line_end)
    cx, cy = _v5_xy(segment_start)
    dx, dy = _v5_xy(segment_end)
    rx, ry = bx - ax, by - ay
    sx, sy = dx - cx, dy - cy
    denominator = _v5_cross(rx, ry, sx, sy)
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    scale = max(1.0, math.hypot(rx, ry), math.hypot(sx, sy))
    if abs(denominator) <= tolerance * scale:
        return None
    qpx, qpy = cx - ax, cy - ay
    line_parameter = _v5_cross(qpx, qpy, sx, sy) / denominator
    segment_parameter = _v5_cross(qpx, qpy, rx, ry) / denominator
    if -tolerance <= segment_parameter <= 1.0 + tolerance:
        return line_parameter
    return None


def _v5_boundary_intersections(start, end, outer_loop, hole_loops):
    candidates = []
    for boundary in [outer_loop] + list(hole_loops):
        for index in range(len(boundary)):
            parameter = _v5_line_segment_intersection_parameter(
                start, end, boundary[index], boundary[(index + 1) % len(boundary)])
            if parameter is not None:
                candidates.append(parameter)
    return candidates


def _v5_extend_bend_to_topology(bend, bends, outer_loop, hole_loops, boundary_intersections=None):
    """Extend tiny sampled endpoint gaps to the actual planar separators.

    Fusion's straight bend line and sampled spline/polyline boundary can miss
    each other by several thousandths of an inch. A dangling hinge becomes an
    out-and-back spur in the face walk and invalidates an otherwise exact
    material partition. Extend only beyond the two declared endpoints and only
    to the nearest intersection with a material boundary or another bend axis.
    """
    declared = _v5_bend_segment(bend)
    if declared is None:
        return bend, {
            "bendId": str(bend.get("id", "")), "extended": False,
            "startExtension_in": 0.0, "endExtension_in": 0.0}
    ax, ay = _v5_xy(declared["start"])
    bx, by = _v5_xy(declared["end"])
    dx, dy = bx - ax, by - ay
    length = math.hypot(dx, dy)
    if length <= _V5_TOPOLOGY_TOLERANCE_IN:
        return bend, {
            "bendId": str(bend.get("id", "")), "extended": False,
            "startExtension_in": 0.0, "endExtension_in": 0.0}

    if boundary_intersections is None:
        candidates = _v5_boundary_intersections(declared["start"], declared["end"], outer_loop, hole_loops)
    else:
        axis_key = json.dumps([ax, ay, bx, by])
        if axis_key not in boundary_intersections:
            boundary_intersections[axis_key] = _v5_boundary_intersections(
                declared["start"], declared["end"], outer_loop, hole_loops)
        candidates = list(boundary_intersections[axis_key])
    bend_id = str(bend.get("id", ""))
    for other in bends:
        if str(other.get("id", "")) == bend_id:
            continue
        other_segment = _v5_bend_segment(other)
        if other_segment is None:
            continue
        parameter = _v5_line_segment_intersection_parameter(
            declared["start"], declared["end"],
            other_segment["start"], other_segment["end"])
        if parameter is not None:
            candidates.append(parameter)

    start_parameter = min(candidates, key=lambda value: abs(value), default=0.0)
    end_parameter = min(candidates, key=lambda value: abs(value - 1.0), default=1.0)
    extension_limit = max(0.02, float(bend.get("radius_in", 0.0) or 0.0),
                          float((bend.get("thickness_in", 0.0) or 0.0)))
    if not (-extension_limit / length <= start_parameter <= 0.0):
        start_parameter = 0.0
    if not (1.0 <= end_parameter <= 1.0 + extension_limit / length):
        end_parameter = 1.0
    if start_parameter == 0.0 and end_parameter == 1.0:
        return bend, {
            "bendId": bend_id, "extended": False,
            "startExtension_in": 0.0, "endExtension_in": 0.0}

    extended = dict(bend)
    extended["hinge_start_x_in"] = ax + dx * start_parameter
    extended["hinge_start_y_in"] = ay + dy * start_parameter
    extended["hinge_end_x_in"] = ax + dx * end_parameter
    extended["hinge_end_y_in"] = ay + dy * end_parameter
    extended["hingeSegments"] = [[
        _make_point(extended["hinge_start_x_in"], extended["hinge_start_y_in"]),
        _make_point(extended["hinge_end_x_in"], extended["hinge_end_y_in"])
    ]]
    return extended, {
        "bendId": bend_id, "extended": True,
        "startExtension_in": round(max(0.0, -start_parameter * length), 6),
        "endExtension_in": round(max(0.0, (end_parameter - 1.0) * length), 6)}


def _v5_split_segments(segments):
    parameters = [{0.0, 1.0} for _ in segments]
    boxes = [_v5_segment_box(segment["start"], segment["end"]) for segment in segments]
    for left_index, right_index in _v5_box_pairs(boxes):
        for left_t, right_t in _v5_segment_intersection_parameters(segments[left_index], segments[right_index]):
            parameters[left_index].add(round(left_t, 10))
            parameters[right_index].add(round(right_t, 10))
    atomic_by_key = {}
    for index, segment in enumerate(segments):
        ax, ay = _v5_xy(segment["start"])
        bx, by = _v5_xy(segment["end"])
        values = sorted(parameters[index])
        for parameter_index in range(len(values) - 1):
            start_t = values[parameter_index]
            end_t = values[parameter_index + 1]
            if end_t - start_t <= 1.0e-9:
                continue
            start_key = _v5_point_key(_make_point(ax + (bx - ax) * start_t, ay + (by - ay) * start_t))
            end_key = _v5_point_key(_make_point(ax + (bx - ax) * end_t, ay + (by - ay) * end_t))
            if start_key == end_key:
                continue
            edge_key = tuple(sorted((start_key, end_key)))
            atomic = atomic_by_key.setdefault(edge_key, {
                "startKey": edge_key[0], "endKey": edge_key[1],
                "sourceBendIds": set(), "boundaryKinds": set()})
            atomic["sourceBendIds"].update(segment.get("sourceBendIds") or set())
            atomic["boundaryKinds"].update(segment.get("boundaryKinds") or set())
    return _v5_snap_dangling_keys(list(atomic_by_key.values()))


def _v5_outline_projections(loop, points_by_x, tol=2e-4):
    """Panel vertices that split an outline edge (hinge ends) are rounded to
    4 dp, so on a diagonal edge they sit slightly off it and the panels leave
    slivers vs. the material boundary. Map each onto its exact edge projection."""
    out = {}
    n = len(loop)
    for i, a in enumerate(loop):
        b = loop[(i + 1) % n]
        ax, ay, bx, by = a["x_in"], a["y_in"], b["x_in"], b["y_in"]
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        if length2 <= 0.0:
            continue
        # An interior projection within tol must lie inside the segment's
        # bounding box enlarged by tol on each axis. Keep the exact final test.
        left = bisect_left(points_by_x, (min(ax, bx) - tol,))
        right = bisect_right(points_by_x, (max(ax, bx) + tol, math.inf))
        low_y, high_y = min(ay, by) - tol, max(ay, by) + tol
        length = math.sqrt(length2)
        for j in range(left, right):
            px, py = points_by_x[j]
            if not low_y <= py <= high_y:
                continue
            t = ((px - ax) * dx + (py - ay) * dy) / length2
            if t <= 1e-9 or t >= 1 - 1e-9:
                continue
            # Exactly collinear splits leave no sliver; keep the outline as-is.
            if 1e-12 < abs(dx * (py - ay) - dy * (px - ax)) / length <= tol:
                out[(px, py)] = (ax + t * dx, ay + t * dy)
    return out


def _v5_snap_dangling_keys(atomics, reach=2):
    """A hinge ending within a grid unit or two of where it splits an outline edge
    rounds to a neighbouring key: the hinge dangles and the panel walk doubles back.
    Merge each degree-1 key into the nearest other key within ``reach`` units."""
    degree = {}
    for a in atomics:
        for key in (a["startKey"], a["endKey"]):
            degree[key] = degree.get(key, 0) + 1
    remap = {}
    for key, count in degree.items():
        if count != 1:
            continue
        best = None
        for other in degree:
            if other == key or other in remap:
                continue
            d = max(abs(other[0] - key[0]), abs(other[1] - key[1]))
            if d <= reach and (best is None or d < best[0]):
                best = (d, other)
        if best:
            target = best[1]
            nbrs = [a["endKey"] if a["startKey"] == target else a["startKey"]
                    for a in atomics if target in (a["startKey"], a["endKey"])]
            nbrs = [n for n in nbrs if n != key]
            # Keep whichever point lies on the line through the target's outline
            # neighbours, so the material boundary is not shifted (panel gap).
            if len(nbrs) == 2:
                (x1, y1), (x2, y2) = nbrs
                def off(p):
                    return abs((x2 - x1) * (p[1] - y1) - (y2 - y1) * (p[0] - x1))
                if off(key) < off(target):
                    remap[target] = key
                    continue
            remap[key] = target
    if not remap:
        return atomics
    merged = {}
    for a in atomics:
        s, e = remap.get(a["startKey"], a["startKey"]), remap.get(a["endKey"], a["endKey"])
        if s == e:
            continue
        edge_key = tuple(sorted((s, e)))
        m = merged.setdefault(edge_key, {"startKey": edge_key[0], "endKey": edge_key[1],
                                         "sourceBendIds": set(), "boundaryKinds": set()})
        m["sourceBendIds"].update(a["sourceBendIds"])
        m["boundaryKinds"].update(a["boundaryKinds"])
    return list(merged.values())


def _v5_extract_faces(segments, outer_loop, hole_loops):
    neighbors = {}
    for segment in segments:
        neighbors.setdefault(segment["startKey"], set()).add(segment["endKey"])
        neighbors.setdefault(segment["endKey"], set()).add(segment["startKey"])
    ordered = {
        key: sorted(values, key=lambda other: math.atan2(other[1] - key[1], other[0] - key[0]))
        for key, values in neighbors.items()
    }
    visited = set()
    directed_face = {}
    faces = []
    island_walks = []
    bend_edges = {(s["startKey"], s["endKey"]) for s in segments if s.get("sourceBendIds")}
    bend_edges |= {(b, a) for a, b in bend_edges}
    max_steps = max(8, len(segments) * 2 + 4)
    for start_key, values in ordered.items():
        for next_key in values:
            initial = (start_key, next_key)
            if initial in visited:
                continue
            walk = []
            current = initial
            closed = False
            for _ in range(max_steps):
                if current in visited and current != initial:
                    break
                visited.add(current)
                walk.append(current[0])
                candidates = ordered.get(current[1], [])
                if current[0] not in candidates:
                    break
                reverse_index = candidates.index(current[0])
                current = (current[1], candidates[(reverse_index - 1) % len(candidates)])
                if current == initial:
                    closed = True
                    break
            if not closed or len(walk) < 3:
                continue
            raw_points = [_v5_point_from_key(key) for key in walk]
            raw_area = _loop_area(raw_points)
            if raw_area < -_V5_TOPOLOGY_TOLERANCE_IN ** 2 and any(
                    (walk[i], walk[(i + 1) % len(walk)]) in bend_edges for i in range(len(walk))):
                island_walks.append(walk)
                continue
            if raw_area <= _V5_TOPOLOGY_TOLERANCE_IN ** 2:
                continue
            points = _v5_canonical_loop(raw_points)
            if len(points) < 3:
                continue
            sample = _v5_face_sample(points, outer_loop, hole_loops)
            if sample is None:
                continue
            face_index = len(faces)
            faces.append({"outerLoop": points, "holeLoops": [], "sample": sample, "signature": _v5_loop_signature(points)})
            for edge_index in range(len(walk)):
                directed_face[(walk[edge_index], walk[(edge_index + 1) % len(walk)])] = face_index
    # Inner boundary components joined to a panel only through a bend (e.g. a tab
    # cut out of the panel interior) form clockwise walks.  The material on their
    # left belongs to the enclosing panel, whose interior excludes the island.
    for walk in island_walks:
        container = None
        for edge_index in range(len(walk)):
            ax, ay = walk[edge_index]
            bx, by = walk[(edge_index + 1) % len(walk)]
            length = math.hypot(bx - ax, by - ay)
            if length <= 0:
                continue
            scale = _V5_TOPOLOGY_TOLERANCE_IN
            mx = (ax + bx) / 2.0 * scale - (by - ay) / length * 0.001
            my = (ay + by) / 2.0 * scale + (bx - ax) / length * 0.001
            probe = _make_point(mx, my)
            if not _v5_point_in_material(probe, outer_loop, hole_loops, False):
                continue
            owners = [index for index, face in enumerate(faces)
                      if _v5_point_in_loop(probe, face["outerLoop"], False)]
            if owners:
                container = min(owners, key=lambda index: abs(_loop_area(faces[index]["outerLoop"])))
                break
        if container is None:
            xs = [key[0] * _V5_TOPOLOGY_TOLERANCE_IN for key in walk]
            ys = [key[1] * _V5_TOPOLOGY_TOLERANCE_IN for key in walk]
            raise ValueError("island-panel-container-unresolved:n=%d bbox=%.4f,%.4f,%.4f,%.4f" % (
                len(walk), min(xs), min(ys), max(xs), max(ys)))
        island_loop = _v5_canonical_loop([_v5_point_from_key(key) for key in walk])
        faces[container].setdefault("islandLoops", []).append(island_loop)
        faces[container]["holeLoops"].append(island_loop)
        for edge_index in range(len(walk)):
            directed_face[(walk[edge_index], walk[(edge_index + 1) % len(walk)])] = container
    return faces, directed_face


def _v5_validate_face_partition(faces, outer_loop, hole_loops):
    """Prove that extracted positive cycles are a disjoint material partition."""
    tolerance = _V5_TOPOLOGY_TOLERANCE_IN
    for face_index, face in enumerate(faces):
        points = face.get("outerLoop") or []
        if len(points) < 3 or _v5_loop_self_intersects(points):
            raise ValueError(f"invalid-panel-loop:{face_index}")
        if not _v5_point_in_material(face.get("sample"), outer_loop, hole_loops, False):
            raise ValueError(f"panel-sample-outside-material:{face_index}")
        for point in points:
            if not _v5_point_in_material(point, outer_loop, hole_loops, True):
                raise ValueError(f"panel-vertex-outside-material:{face_index}")
        for edge_index in range(len(points)):
            midpoint = _midpoint_point(points[edge_index], points[(edge_index + 1) % len(points)])
            if not _v5_point_in_material(midpoint, outer_loop, hole_loops, True):
                raise ValueError(f"panel-edge-outside-material:{face_index}:{edge_index}")

    for left_index in range(len(faces)):
        left_points = faces[left_index]["outerLoop"]
        for right_index in range(left_index + 1, len(faces)):
            right_points = faces[right_index]["outerLoop"]
            if any(_v5_point_in_loop(faces[b]["sample"], island, False)
                   for a, b in ((left_index, right_index), (right_index, left_index))
                   for island in faces[a].get("islandLoops", [])):
                continue
            if _v5_point_in_loop(faces[left_index]["sample"], right_points, False) or \
                    _v5_point_in_loop(faces[right_index]["sample"], left_points, False):
                raise ValueError(f"overlapping-panel-interiors:{left_index}:{right_index}")
            left_box = _v5_loop_data(left_points)[3]
            right_box = _v5_loop_data(right_points)[3]
            if left_box[0] > right_box[2] or right_box[0] > left_box[2] or \
                    left_box[1] > right_box[3] or right_box[1] > left_box[3]:
                continue
            for left_edge_index, right_edge_index in _v5_cross_box_pairs(
                    _v5_loop_data(left_points)[2], _v5_loop_data(right_points)[2]):
                left_edge = {
                    "start": left_points[left_edge_index],
                    "end": left_points[(left_edge_index + 1) % len(left_points)]}
                right_edge = {
                    "start": right_points[right_edge_index],
                    "end": right_points[(right_edge_index + 1) % len(right_points)]}
                for left_t, right_t in _v5_segment_intersection_parameters(left_edge, right_edge):
                    if tolerance < left_t < 1.0 - tolerance and tolerance < right_t < 1.0 - tolerance:
                        raise ValueError(f"crossing-panel-boundaries:{left_index}:{right_index}")


def _v5_relation_hinge(segments, bend):
    source = _v5_bend_segment(bend)
    if source is None:
        return None
    ax, ay = _v5_xy(source["start"])
    bx, by = _v5_xy(source["end"])
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    endpoints = []
    seen = set()
    for segment in segments:
        for key in (segment["startKey"], segment["endKey"]):
            if key not in seen:
                seen.add(key)
                endpoints.append(_v5_point_from_key(key))
    projected = sorted((((point["x_in"] - ax) * dx + (point["y_in"] - ay) * dy) / length_sq, point) for point in endpoints)
    return (projected[0][1], projected[-1][1]) if projected else None


def _v5_ordered_hinge_segments(segments, hinge_start, hinge_end):
    hx = float(hinge_end["x_in"]) - float(hinge_start["x_in"])
    hy = float(hinge_end["y_in"]) - float(hinge_start["y_in"])
    length_sq = hx * hx + hy * hy
    if length_sq <= _V5_TOPOLOGY_TOLERANCE_IN ** 2:
        return []
    ordered = []
    for segment in segments:
        points = [_v5_point_from_key(segment["startKey"]), _v5_point_from_key(segment["endKey"])]
        parameters = [
            ((point["x_in"] - hinge_start["x_in"]) * hx +
             (point["y_in"] - hinge_start["y_in"]) * hy) / length_sq
            for point in points
        ]
        if parameters[1] < parameters[0]:
            points.reverse()
            parameters.reverse()
        ordered.append((parameters[0], parameters[1], points))
    ordered.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ordered]


def _v5_topology_core(source_segments, bends_by_id, outer_loop, hole_loops, preview2d):
    """Planar subdivision, validation, panel tree. Depends only on the hinge geometry,
    bend ids/sequence hints and the material loops, not on angle/radius/direction."""
    atomic_segments = _v5_split_segments(source_segments)
    material_segments = []
    for segment in atomic_segments:
        start = _v5_point_from_key(segment["startKey"])
        end = _v5_point_from_key(segment["endKey"])
        if segment["boundaryKinds"] or _v5_point_in_material(_midpoint_point(start, end), outer_loop, hole_loops, True):
            material_segments.append(segment)
    _v5_validate_bend_endpoint_adjacency(material_segments, bends_by_id, outer_loop, hole_loops)
    faces, directed_face = _v5_extract_faces(material_segments, outer_loop, hole_loops)
    if not faces:
        raise ValueError("planar-subdivision-produced-no-faces")
    _v5_validate_face_partition(faces, outer_loop, hole_loops)

    relations = {}
    unresolved = []
    for segment in material_segments:
        if not segment["sourceBendIds"]:
            continue
        if len(segment["sourceBendIds"]) != 1:
            raise ValueError("overlapping-bend-lines")
        bend_id = next(iter(segment["sourceBendIds"]))
        left_face = directed_face.get((segment["startKey"], segment["endKey"]))
        right_face = directed_face.get((segment["endKey"], segment["startKey"]))
        if left_face is None or right_face is None or left_face == right_face:
            unresolved.append(bend_id)
            continue
        pair = tuple(sorted((left_face, right_face)))
        relations.setdefault((bend_id, pair), {"sourceBendId": bend_id, "faces": pair, "segments": []})["segments"].append(segment)
    if unresolved:
        raise ValueError("unresolved-bend-adjacency:" + ",".join(sorted(set(unresolved))))
    if bends_by_id and not relations:
        raise ValueError("no-bend-adjacencies")
    relations_by_bend = {}
    for relation in relations.values():
        relations_by_bend.setdefault(relation["sourceBendId"], []).append(relation)
    for bend_id in bends_by_id:
        relation_count = len(relations_by_bend.get(bend_id, []))
        if relation_count < 1:
            raise ValueError(f"bend-relation-count-not-one:{bend_id}:{relation_count}")

    # A hole crossed by a bend (e.g. a slot or cutout spanning the bend) splits the
    # hinge into several spans.  The planar arrangement already routes both panels'
    # outer loops around that hole, so it belongs to no single panel.
    crossed_holes = set()
    for hole_index, hole in enumerate(hole_loops):
        hole_edges = [{"start": hole[index], "end": hole[(index + 1) % len(hole)]} for index in range(len(hole))]
        for bend_id, bend in bends_by_id.items():
            source = _v5_bend_segment(bend)
            if any(1.0e-6 < bend_t < 1.0 - 1.0e-6
                   for edge in hole_edges
                   for bend_t, _ in _v5_segment_intersection_parameters(source, edge)):
                crossed_holes.add(hole_index)
                break
    for hole_index, hole in enumerate(hole_loops):
        if hole_index in crossed_holes:
            continue
        hole_sample = _v5_face_sample(hole, hole, [])
        if hole_sample is None:
            raise ValueError("hole-interior-sample-unresolved")
        containing = [index for index, face in enumerate(faces)
                      if _v5_point_in_loop(hole_sample, face["outerLoop"], False)
                      and not any(_v5_point_in_loop(hole_sample, island, False)
                                  for island in face.get("islandLoops", []))]
        if not containing and any(_v5_point_in_loop(hole_sample, island, False)
                                  for face in faces for island in face.get("islandLoops", [])):
            continue  # relief slot already excluded by the enclosing island cutout
        if len(containing) != 1:
            raise ValueError("hole-panel-ownership-ambiguous")
        faces[containing[0]]["holeLoops"].append(hole)

    stable_id = {}
    for index, face in enumerate(faces):
        digest = hashlib.sha1(face["signature"].encode("utf-8")).hexdigest()[:12].upper()
        stable_id[index] = f"FACE:{digest}"
    face_areas = {
        index: abs(_loop_area(face["outerLoop"]))
            - sum(abs(_loop_area(hole)) for hole in face["holeLoops"])
        for index, face in enumerate(faces)
    }
    root_face = max(face_areas, key=face_areas.get)
    largest_area = face_areas[root_face]
    tied_roots = [index for index, face_area in face_areas.items()
                  if abs(face_area - largest_area) <= max(_V5_TOPOLOGY_TOLERANCE_IN ** 2, largest_area * 1.0e-9)]
    root_selection_method = "largest-material-panel-unique-area-inference"
    root_selection_authority = "inferred-from-planar-partition;not-a-selected-cad-face"
    requested_root_signature = str(preview2d.get("rootPanelLoopSignature", "") or "")
    if requested_root_signature:
        matching_roots = [index for index, face in enumerate(faces)
                          if face["signature"] == requested_root_signature]
        if len(matching_roots) != 1:
            raise ValueError("declared-root-panel-signature-unresolved")
        root_face = matching_roots[0]
        root_selection_method = "declared-root-panel-loop-signature"
        root_selection_authority = "declared-export-root-panel"
    elif len(tied_roots) > 1:
        raise ValueError("ambiguous-root-panel-selection")
    stable_id[root_face] = "ROOT"

    adjacency = {index: [] for index in range(len(faces))}
    for relation in relations.values():
        left, right = relation["faces"]
        adjacency[left].append((right, relation))
        adjacency[right].append((left, relation))
    visited = {root_face}
    queue = [root_face]
    parent_relation = {}
    cycle_relations = []
    while queue:
        parent = queue.pop(0)
        candidates = sorted(adjacency[parent], key=lambda item: (int(bends_by_id[item[1]["sourceBendId"]].get("sequenceHint", bends_by_id[item[1]["sourceBendId"]].get("id", 0))), stable_id[item[0]]))
        for child, relation in candidates:
            if child in visited:
                if parent_relation.get(parent, {}).get("parent") != child and parent_relation.get(child, {}).get("parent") != parent:
                    cycle_relations.append(relation["sourceBendId"])
                continue
            visited.add(child)
            parent_relation[child] = {"parent": parent, "relation": relation}
            queue.append(child)
    if len(visited) != len(faces):
        raise ValueError(f"disconnected-panel-graph:{len(visited)}/{len(faces)}")
    if cycle_relations:
        raise ValueError("cyclic-panel-adjacency:" + ",".join(sorted(set(cycle_relations))))

    return {"atomic_segment_count": len(material_segments), "faces": faces,
            "relations_by_bend": relations_by_bend, "stable_id": stable_id,
            "parent_relation": parent_relation,
            "root_selection_method": root_selection_method,
            "root_selection_authority": root_selection_authority}


# The export rebuilds the graph after every bend angle/radius/direction update.
# Those values never reach the planar subdivision, so the expensive topology is
# memoized by its exact inputs (a few recent entries) and deep-copied on reuse.
_V5_TOPOLOGY_CACHE = {}
_V5_TOPOLOGY_CACHE_LIMIT = 4


def _v5_cache_lookup(key, compute):
    entry = _V5_TOPOLOGY_CACHE.get(key)
    if entry is None:
        try:
            entry = ("ok", compute())
        except ValueError as error:
            entry = ("error", str(error))
        if len(_V5_TOPOLOGY_CACHE) >= _V5_TOPOLOGY_CACHE_LIMIT:
            _V5_TOPOLOGY_CACHE.pop(next(iter(_V5_TOPOLOGY_CACHE)))
        _V5_TOPOLOGY_CACHE[key] = entry
    if entry[0] == "error":
        raise ValueError(entry[1])
    return copy.deepcopy(entry[1])


def _v5_loops_key(outer_loop, hole_loops):
    return json.dumps([outer_loop, hole_loops], sort_keys=True, default=str)


def _v5_cached_material_loop_validation(outer_loop, hole_loops, loops_key):
    _v5_cache_lookup(("loops", loops_key),
                     lambda: _v5_validate_material_loops(outer_loop, hole_loops))


def _v5_topology_with_boundary(bend_segments, bends_by_id, outer_loop, hole_loops, preview2d):
    source_segments = []
    boundaries = [("outer", outer_loop)] + [(f"hole:{index}", hole) for index, hole in enumerate(hole_loops)]
    for boundary_kind, points in boundaries:
        for index in range(len(points)):
            source_segments.append({
                "start": points[index], "end": points[(index + 1) % len(points)],
                "sourceBendIds": set(), "boundaryKinds": {boundary_kind}})
    source_segments.extend(bend_segments)
    return _v5_topology_core(source_segments, bends_by_id, outer_loop, hole_loops, preview2d)


def _v5_cached_topology(bend_segments, bends_by_id, outer_loop, hole_loops, preview2d, loops_key):
    segments_key = [[_v5_xy(segment["start"]), _v5_xy(segment["end"]),
                     sorted(segment.get("sourceBendIds") or ()), sorted(segment.get("boundaryKinds") or ())]
                    for segment in bend_segments]
    bends_key = []
    for bend_id, bend in bends_by_id.items():
        hinge = _v5_bend_segment(bend)
        bends_key.append([bend_id, str(bend.get("sequenceHint", bend.get("id", 0))),
                          None if hinge is None else [_v5_xy(hinge["start"]), _v5_xy(hinge["end"])]])
    key = ("topology", loops_key,
           json.dumps([segments_key, bends_key, str(preview2d.get("rootPanelLoopSignature", "") or "")]))
    # The material segments, including their orientation and order, are uniquely
    # determined by outer_loop and hole_loops already in this key.
    return _v5_cache_lookup(key, lambda: _v5_topology_with_boundary(
        bend_segments, bends_by_id, outer_loop, hole_loops, preview2d))


def clear_graph_cache():
    _V5_TOPOLOGY_CACHE.clear()


def _build_sheet_metal_graph_v5(export_payload, export_intersections=None):
    global _V5_LOOP_CACHE
    previous_cache = _V5_LOOP_CACHE
    _V5_LOOP_CACHE = {}
    try:
        return _build_sheet_metal_graph_v5_impl(export_payload, export_intersections)
    finally:
        _V5_LOOP_CACHE = previous_cache


def _build_sheet_metal_graph_v5_impl(export_payload, export_intersections=None):
    flat_pattern = export_payload.get("flatPattern") or {}
    preview2d = flat_pattern.get("preview2d") or {}
    preview_loops = preview2d.get("loops") or []
    root_record, hole_records, loop_warnings, loop_classification, loop_records = _classify_preview_material_loops(preview_loops)
    declared_outer_count = sum(1 for record in loop_records if record["declaredOuter"])
    if root_record is None or declared_outer_count != 1 or loop_classification != "declared-outer":
        raise ValueError(f"non-authoritative-material-boundary:{loop_classification}:{declared_outer_count}")
    if any(record["declaredOuter"] for record in loop_records if record is not root_record):
        raise ValueError("disconnected-material-islands-unsupported")
    _v5_validate_profile_authority(preview2d, loop_records)
    outer_loop = _v5_canonical_loop(root_record["points"])
    hole_loops = [_v5_canonical_loop(record["points"]) for record in hole_records]
    loops_key = _v5_loops_key(outer_loop, hole_loops)
    _v5_cached_material_loop_validation(outer_loop, hole_loops, loops_key)
    boundary_intersections = None
    if export_intersections is not None:
        # Valid only during this export, for the exact contour, tolerance and hinge line.
        # Radius and thickness limits are reapplied at every graph reconstruction.
        key = (_V5_TOPOLOGY_TOLERANCE_IN, loops_key)
        if export_intersections.get("key") != key:
            export_intersections.clear()
            export_intersections.update(key=key, by_axis={})
        boundary_intersections = export_intersections["by_axis"]

    source_bend_segments = []
    source_bends = export_payload.get("bends") or []
    _v5_validate_bend_contract(source_bends)
    topology_bends = []
    hinge_extensions = []
    for source_bend in source_bends:
        topology_bend, extension = _v5_extend_bend_to_topology(
            source_bend, source_bends, outer_loop, hole_loops, boundary_intersections)
        topology_bends.append(topology_bend)
        if extension["extended"]:
            hinge_extensions.append(extension)
    bends_by_id = {}
    for bend in topology_bends:
        bend_id = str(bend.get("id", ""))
        bend_segments = _v5_bend_segments(bend)
        if not bend_id or bend_id in bends_by_id or not bend_segments:
            raise ValueError(f"invalid-duplicate-or-degenerate-bend:{bend_id}")
        bends_by_id[bend_id] = bend
        source_bend_segments.extend(bend_segments)

    core = _v5_cached_topology(source_bend_segments, bends_by_id, outer_loop, hole_loops, preview2d, loops_key)
    atomic_segment_count = core["atomic_segment_count"]
    faces = core["faces"]
    relations_by_bend = core["relations_by_bend"]
    stable_id = core["stable_id"]
    parent_relation = core["parent_relation"]
    root_selection_method = core["root_selection_method"]
    root_selection_authority = core["root_selection_authority"]

    material = export_payload.get("material") or {}
    thickness_in = _round4(float(material.get("thickness_in", 0.036) or 0.036))
    k_factor = _round4(float(material.get("kFactor", 0.44) or 0.44))
    panels = []
    for face_index in sorted(range(len(faces)), key=lambda index: (stable_id[index] != "ROOT", stable_id[index])):
        parent_info = parent_relation.get(face_index)
        panels.append({
            "panelId": stable_id[face_index],
            "parentPanelId": stable_id[parent_info["parent"]] if parent_info else None,
            "ownerBendId": parent_info["relation"]["sourceBendId"] if parent_info else None,
            "provenance": "fusion-flat-pattern-planar-face",
            "geometryAuthority": "planar-subdivision",
            "origin": _make_point(0.0, 0.0),
            "u": {"x": 1.0, "y": 0.0}, "v": {"x": 0.0, "y": 1.0},
            "outerLoop": faces[face_index]["outerLoop"],
            "holeLoops": faces[face_index]["holeLoops"]})

    bend_edges = []
    operation_relation_counts = {
        bend_id: len(operation_relations)
        for bend_id, operation_relations in relations_by_bend.items()
    }
    operation_relation_keys = {
        bend_id: sorted(
            tuple(sorted((stable_id[item["faces"][0]], stable_id[item["faces"][1]])))
            for item in operation_relations
        )
        for bend_id, operation_relations in relations_by_bend.items()
    }
    for child_index, parent_info in sorted(parent_relation.items(), key=lambda item: stable_id[item[0]]):
        relation = parent_info["relation"]
        bend = bends_by_id[relation["sourceBendId"]]
        hinge = _v5_relation_hinge(relation["segments"], bend)
        if hinge is None:
            raise ValueError(f"unresolved-hinge:{relation['sourceBendId']}")
        hinge_start, hinge_end = hinge
        hx = hinge_end["x_in"] - hinge_start["x_in"]
        hy = hinge_end["y_in"] - hinge_start["y_in"]
        child_sample = faces[child_index]["sample"]
        child_side = _v5_cross(hx, hy, child_sample["x_in"] - hinge_start["x_in"], child_sample["y_in"] - hinge_start["y_in"])
        if abs(child_side) <= _V5_TOPOLOGY_TOLERANCE_IN:
            raise ValueError(f"ambiguous-child-side:{relation['sourceBendId']}:{stable_id[child_index]}")
        bend_angle = float(bend.get("angle_deg", 90.0) or 90.0)
        inside_radius_in = float(bend.get("radius_in", thickness_in) or thickness_in)
        bend_edges.append({
            "bendId": f"{relation['sourceBendId']}:{stable_id[child_index]}",
            "sourceBendId": relation["sourceBendId"],
            "operationRelationIndex": operation_relation_keys[relation["sourceBendId"]].index(
                tuple(sorted((stable_id[parent_info["parent"]], stable_id[child_index])))),
            "operationRelationCount": operation_relation_counts[relation["sourceBendId"]],
            "sequenceHint": int(bend.get("sequenceHint", bend.get("id", 0))),
            "parentPanelId": stable_id[parent_info["parent"]], "childPanelId": stable_id[child_index],
            "hingeStart": hinge_start, "hingeEnd": hinge_end,
            "hingeSegments": _v5_ordered_hinge_segments(relation["segments"], hinge_start, hinge_end),
            "childSideSign": 1 if child_side > 0.0 else -1,
            "bendAngleDegrees": _round4(bend_angle),
            "foldAngleDegrees": _canonical_complementary_angle_degrees(bend_angle),
            "complementaryAngleDegrees": _canonical_complementary_angle_degrees(bend_angle),
            "insideRadius_in": _round4(inside_radius_in), "thickness_in": thickness_in,
            "direction": bend.get("direction", "UP"),
            "flatPatternDirection": bend.get("flatPatternDirection", bend.get("direction", "UP")),
            # Right-handed sweep about hingeStart->hingeEnd: UP folds the child
            # toward +Z, so the sign also carries which side the child is on.
            "signedSweepDegrees": _canonical_complementary_angle_degrees(bend_angle)
                * (1 if str(bend.get("direction", "UP")).upper() != "DOWN" else -1)
                * (1 if child_side > 0.0 else -1),
            "kFactor": k_factor,
            # angle_deg is the included angle; allowance/setback use the sweep.
            "bendAllowance_in": _canonical_bend_allowance(
                inside_radius_in, thickness_in, k_factor, _canonical_complementary_angle_degrees(bend_angle)),
            "outsideSetback_in": _canonical_outside_setback(
                inside_radius_in, thickness_in, _canonical_complementary_angle_degrees(bend_angle)),
            "bendDeduction_in": _canonical_bend_deduction(
                inside_radius_in, thickness_in, k_factor, _canonical_complementary_angle_degrees(bend_angle)),
            "provenance": "fusion-bend-line-planar-adjacency"})

    expected_area = abs(_loop_area(outer_loop)) - sum(abs(_loop_area(hole)) for hole in hole_loops)
    partition_area = sum(abs(_loop_area(face["outerLoop"])) - sum(abs(_loop_area(hole)) for hole in face["holeLoops"]) for face in faces)
    area_error = abs(expected_area - partition_area)
    if area_error > max(0.001, expected_area * 0.0005):
        raise ValueError(f"partition-area-mismatch:{area_error:.6f}")
    face_points = sorted({(p["x_in"], p["y_in"]) for face in faces
                          for loop in [face["outerLoop"], *face["holeLoops"]] for p in loop})
    snap = {}
    for loop in [outer_loop, *hole_loops]:
        snap.update(_v5_outline_projections(loop, face_points))
    if snap:
        def fix(obj):
            if isinstance(obj, dict):
                key = (obj.get("x_in"), obj.get("y_in"))
                if key in snap:
                    obj["x_in"], obj["y_in"] = snap[key]
                for value in obj.values():
                    fix(value)
            elif isinstance(obj, list):
                for value in obj:
                    fix(value)
        fix(panels)
        fix(bend_edges)
    return {
        "schemaVersion": 5, "units": "in", "rootPanelId": "ROOT",
        # Every vertex is snapped to this grid; consumers derive geometric
        # tolerances (e.g. hinge collinearity) from it.
        "coordinateGrid_in": _V5_TOPOLOGY_TOLERANCE_IN,
        "provenance": "fusion-flat-pattern-planar-subdivision-v5",
        "geometryAuthority": "flat-pattern-planar-subdivision-v5",
        "materialBoundary": {"outerLoop": outer_loop, "holeLoops": hole_loops},
        "material": {"name": material.get("name", "Unknown"), "thickness_in": thickness_in, "kFactor": k_factor},
        "panels": panels, "bendEdges": bend_edges,
        "diagnostics": {
            "status": "qualified", "warnings": loop_warnings, "source": "Fusion 360 add-in",
            "confidence": "authoritative-within-exported-polyline-tolerance",
            "geometryAuthority": "flat-pattern-planar-subdivision-v5",
            "panelGeometryMethod": "material-boundary-and-bend-line-planar-subdivision",
            "profileSurfaceType": preview2d.get("surfaceType"),
            "profileSourceFace": preview2d.get("sourceFace", ""),
            "profileSourceFaceEntityToken": preview2d.get("sourceFaceEntityToken", ""),
            "profileLoopIntegrityValidated": True,
            "rootSelectionMethod": root_selection_method,
            "rootSelectionAuthority": root_selection_authority,
            "rootSelectionAmbiguous": False,
            "coordinatePrecision_in": _V5_TOPOLOGY_TOLERANCE_IN,
            "rootLoopClassification": loop_classification,
            "hingeEndpointExtensions": hinge_extensions,
            "sourceSegmentCount": len(outer_loop) + sum(map(len, hole_loops)) + len(source_bend_segments),
            "atomicSegmentCount": atomic_segment_count,
            "panelCount": len(panels), "bendEdgeCount": len(bend_edges),
            "expectedMaterialArea_in2": round(expected_area, 6),
            "partitionArea_in2": round(partition_area, 6), "partitionAreaError_in2": round(area_error, 8)}}


def _build_sheet_metal_graph(export_payload, export_intersections=None):
    try:
        return _build_sheet_metal_graph_v5(export_payload, export_intersections)
    except Exception as error:
        fallback = _build_sheet_metal_graph_v4(export_payload)
        diagnostics = fallback.setdefault("diagnostics", {})
        diagnostics["v5Status"] = "fallback"
        diagnostics["v5FailureReason"] = str(error)
        diagnostics.setdefault("warnings", []).append(f"v5-planar-subdivision-fallback:{error}")
        return fallback


def _schema_v5_export_failure_reason(export_payload):
    graph = export_payload.get("sheetMetalGraph") or {}
    diagnostics = graph.get("diagnostics") or {}
    try:
        schema_version = int(float(graph.get("schemaVersion", 0) or 0))
    except (TypeError, ValueError):
        schema_version = 0
    if schema_version < 5:
        return str(diagnostics.get("v5FailureReason", "unknown-v5-qualification-failure"))
    if diagnostics.get("status") != "qualified":
        return f"v5-diagnostics-not-qualified:{diagnostics.get('status', 'missing')}"
    material_boundary = graph.get("materialBoundary") or {}
    if not material_boundary.get("outerLoop"):
        return "v5-material-boundary-missing"
    if not graph.get("panels"):
        return "v5-panels-missing"
    if not isinstance(graph.get("bendEdges"), list):
        return "v5-bend-edges-missing"
    return ""


def _build_sheet_metal_graph_v4(export_payload):
    flat_pattern = export_payload.get("flatPattern") or {}
    preview2d = flat_pattern.get("preview2d") or {}
    preview_loops = preview2d.get("loops") or []
    warnings = []

    root_record, hole_records, loop_warnings, loop_classification, loop_records = _classify_preview_material_loops(preview_loops)
    warnings.extend(loop_warnings)
    if root_record is None:
        warnings.append("root-panel-rectangle-fallback")
        root_outer = _rectangle_loop(flat_pattern.get("width_in", 1.0), flat_pattern.get("length_in", 1.0))
        root_source_index = None
        root_area = abs(_loop_area(root_outer))
        root_holes = []
    else:
        root_outer = root_record["points"]
        root_source_index = root_record["sourceIndex"]
        root_area = root_record["absoluteArea"]
        root_holes = [record["points"] for record in hole_records]

    repeated_vertex_count = sum(_preview_loop_repeated_vertex_count(record["points"]) for record in loop_records)
    if repeated_vertex_count > 0:
        warnings.append(f"preview-repeated-vertices:{repeated_vertex_count}")

    material = export_payload.get("material") or {}
    thickness_in = round(float(material.get("thickness_in", 0.036) or 0.036), 4)
    k_factor = round(float(material.get("kFactor", 0.44) or 0.44), 4)
    graph = {
        "schemaVersion": 4,
        "units": "in",
        "provenance": "fusion-export-derived-preview-v4",
        "material": {
            "name": material.get("name", "Unknown"),
            "thickness_in": thickness_in,
            "kFactor": k_factor
        },
        "panels": [{
            "panelId": "ROOT",
            "provenance": "fusion-flat-pattern-root",
            "origin": _make_point(0.0, 0.0),
            "u": {"x": 1.0, "y": 0.0},
            "v": {"x": 0.0, "y": 1.0},
            "outerLoop": root_outer,
            "holeLoops": root_holes
        }],
        "bendEdges": [],
        "diagnostics": {
            "warnings": warnings,
            "source": "Fusion 360 add-in",
            "confidence": "derived-from-flat-pattern-preview",
            "geometryAuthority": "derived-preview-not-cad-panel-partition",
            "panelGeometryMethod": "global-preview2d-rectangular-clip",
            "rootLoopClassification": loop_classification,
            "rootLoopSourceIndex": root_source_index,
            "rootLoopArea_in2": round(root_area, 4),
            "previewLoopCount": len(loop_records),
            "declaredOuterLoopCount": sum(1 for record in loop_records if record["declaredOuter"]),
            "holeLoopCount": len(root_holes),
            "previewRepeatedVertexCount": repeated_vertex_count
        }
    }

    branch_to_panel_id = {}
    for bend in export_payload.get("bends") or []:
        bend_id = bend.get("id", len(branch_to_panel_id) + 1)
        for branch_index, branch in enumerate(bend.get("flangeBranches") or [], start=1):
            outer_loop = _copy_preview_points(branch.get("previewOuterLoop") or [])
            if len(outer_loop) < 3:
                continue
            panel_id = _resolve_graph_panel_id(branch, bend_id, branch_index)
            for identity in _graph_branch_identities(branch):
                branch_to_panel_id.setdefault(identity, panel_id)

    panel_ids = {"ROOT"}
    parent_by_panel = {}
    pending_edges = []
    duplicate_panel_ids = 0
    for bend in export_payload.get("bends") or []:
        bend_id = bend.get("id", len(pending_edges) + 1)
        for branch_index, branch in enumerate(bend.get("flangeBranches") or [], start=1):
            outer_loop = _copy_preview_points(branch.get("previewOuterLoop") or [])
            if len(outer_loop) < 3:
                warnings.append(f"skip-panel-missing-loop:B{bend_id}:F{branch_index}")
                continue
            requested_panel_id = _resolve_graph_panel_id(branch, bend_id, branch_index)
            panel_id = _unique_graph_panel_id(requested_panel_id, panel_ids)
            if panel_id != requested_panel_id:
                duplicate_panel_ids += 1
                warnings.append(f"duplicate-panel-id-renamed:{requested_panel_id}:{panel_id}")
            for identity in _graph_branch_identities(branch):
                branch_to_panel_id[identity] = panel_id
            parent_candidates = _graph_parent_candidates(bend, branch)
            parent_panel_id = "ROOT"
            for parent_candidate in parent_candidates:
                resolved_parent = branch_to_panel_id.get(parent_candidate)
                if resolved_parent and resolved_parent != panel_id:
                    parent_panel_id = resolved_parent
                    break
            if parent_panel_id == "ROOT" and parent_candidates:
                warnings.append(f"parent-panel-unresolved:{panel_id}:{','.join(parent_candidates)}")
            graph["panels"].append({
                "panelId": panel_id,
                "parentPanelId": parent_panel_id,
                "ownerBendId": str(bend_id),
                "ownerSequenceHint": bend.get("sequenceHint", bend_id),
                "provenance": "fusion-flange-branch-preview",
                "geometryAuthority": "derived-preview-clip",
                "geometryMethod": branch.get("previewOuterLoopSourceDetail", "global-preview2d-rectangular-clip"),
                "geometrySource": branch.get("previewOuterLoopSource", "preview-clip"),
                "origin": _make_point(branch.get("panelOrigin_x_in", 0.0), branch.get("panelOrigin_y_in", 0.0)),
                "u": {"x": round(float(branch.get("panelFrameU_x", 1.0) or 1.0), 6),
                      "y": round(float(branch.get("panelFrameU_y", 0.0) or 0.0), 6)},
                "v": {"x": round(float(branch.get("panelFrameV_x", 0.0) or 0.0), 6),
                      "y": round(float(branch.get("panelFrameV_y", 1.0) or 1.0), 6)},
                "outerLoop": outer_loop,
                "panelLocalOuterLoop": branch.get("panelLocalOuterLoop", []),
                "panelLocalOuterLoopSource": branch.get("panelLocalOuterLoopSource", ""),
                "panelLocalOuterLoopVertexCount": branch.get("panelLocalOuterLoopVertexCount", 0),
                "outerEdgeChain": branch.get("outerEdgeChain", []),
                "holeLoops": [_copy_preview_points(loop) for loop in branch.get("previewHoleLoops", []) or []],
                "mountEdge": branch.get("mountEdge", []),
                "freeEdge": branch.get("freeEdge", []),
                "mountEdgeStartVertexId": branch.get("mountEdgeStartVertexId", ""),
                "mountEdgeEndVertexId": branch.get("mountEdgeEndVertexId", ""),
                "freeEdgeStartVertexId": branch.get("freeEdgeStartVertexId", ""),
                "freeEdgeEndVertexId": branch.get("freeEdgeEndVertexId", ""),
                "branchFamily": branch.get("branchFamily", ""),
                "flangeId": branch.get("flangeId", ""),
                "branchInstanceId": branch.get("branchInstanceId", ""),
                "hiddenBranchId": branch.get("hiddenBranchId", ""),
                "parentBranchInstanceId": parent_candidates[0] if parent_candidates else "",
                "panelHandedness": branch.get("panelHandedness", "UNKNOWN")
            })
            panel_ids.add(panel_id)
            parent_by_panel[panel_id] = parent_panel_id
            pending_edges.append((panel_id, parent_panel_id, bend))

    for panel_id, parent_panel_id, bend in pending_edges:
        resolved_parent = parent_panel_id if parent_panel_id in panel_ids else "ROOT"
        if resolved_parent != parent_panel_id:
            warnings.append(f"parent-panel-fallback:{panel_id}:{parent_panel_id}")
        bend_angle = float(bend.get("angle_deg", 90.0) or 90.0)
        inside_radius_in = float(bend.get("radius_in", thickness_in) or thickness_in)
        # angle_deg is the included angle; allowance/setback use the sweep.
        sweep_angle = _canonical_complementary_angle_degrees(bend_angle)
        bend_allowance_in = _canonical_bend_allowance(inside_radius_in, thickness_in, k_factor, sweep_angle)
        outside_setback_in = _canonical_outside_setback(inside_radius_in, thickness_in, sweep_angle)
        bend_deduction_in = _canonical_bend_deduction(inside_radius_in, thickness_in, k_factor, sweep_angle)
        complementary_angle_deg = _canonical_complementary_angle_degrees(bend_angle)
        graph["bendEdges"].append({
            "bendId": f"{bend.get('id', len(graph['bendEdges']) + 1)}:{panel_id}",
            "sourceBendId": str(bend.get("id", "")),
            "parentPanelId": resolved_parent,
            "childPanelId": panel_id,
            "hingeStart": _graph_point_from_bend(bend, "start"),
            "hingeEnd": _graph_point_from_bend(bend, "end"),
            "bendAngleDegrees": _round4(bend_angle),
            "complementaryAngleDegrees": complementary_angle_deg,
            "insideRadius_in": _round4(inside_radius_in),
            "thickness_in": thickness_in,
            "direction": bend.get("direction", "UP"),
            "flatPatternDirection": bend.get("flatPatternDirection", bend.get("direction", "UP")),
            "kFactor": k_factor,
            "bendAllowance_in": bend_allowance_in,
            "outsideSetback_in": outside_setback_in,
            "bendDeduction_in": bend_deduction_in,
            "provenance": "fusion-bend-line-preview"
        })

    graph["diagnostics"]["panelCount"] = len(graph["panels"])
    graph["diagnostics"]["bendEdgeCount"] = len(graph["bendEdges"])
    graph["diagnostics"]["duplicatePanelIdsRenamed"] = duplicate_panel_ids
    graph["diagnostics"]["branchIdentityCount"] = len(branch_to_panel_id)
    graph["diagnostics"]["maxTreeDepth"] = max((_graph_panel_depth(panel.get("panelId"), parent_by_panel)
                                                 for panel in graph["panels"]), default=0)
    return graph


def _extract_flat_pattern_line_candidates(flat_pattern, flat_body=None, bounds=None):
    candidates = []

    try:
        bend_lines_body = flat_pattern.bendLinesBody
        if not bend_lines_body:
            return candidates

        if flat_body is None:
            flat_body, _ = _get_flat_pattern_body(flat_pattern)
        if not flat_body:
            return candidates

        # All offsets in this pass refer to the same flat body.
        if bounds is None:
            try:
                bounds = flat_body.boundingBox
            except Exception:
                pass
        for edge in bend_lines_body.edges:
            try:
                start_pt = edge.startVertex.geometry
                end_pt = edge.endVertex.geometry
                bend_length_cm = math.sqrt(
                    (end_pt.x - start_pt.x) ** 2 +
                    (end_pt.y - start_pt.y) ** 2 +
                    (end_pt.z - start_pt.z) ** 2
                )
                offsets = _flat_pattern_line_offsets(flat_body, start_pt, end_pt, bounds)
                line_info = {
                    "length_in": round(cm_to_inches(bend_length_cm), 4),
                    "isStraight": bool(edge.geometry.objectType == adsk.core.Line3D.classType()),
                    "curveType": str(edge.geometry.objectType),
                    "hinge_start_x_in": round(cm_to_inches(start_pt.x), 4),
                    "hinge_start_y_in": round(cm_to_inches(start_pt.y), 4),
                    "hinge_end_x_in": round(cm_to_inches(end_pt.x), 4),
                    "hinge_end_y_in": round(cm_to_inches(end_pt.y), 4),
                    "distanceFromEdge_in": round(offsets["distanceFromEdge_in"], 4),
                    "edge_offset_neg_in": round(offsets["edge_offset_neg_in"], 4),
                    "edge_offset_pos_in": round(offsets["edge_offset_pos_in"], 4),
                    "closest_side": offsets["closest_side"],
                    "axis": offsets["axis"] or ("X" if abs(end_pt.x - start_pt.x) >= abs(end_pt.y - start_pt.y) else "Y"),
                    "start_x_in": round(cm_to_inches(min(start_pt.x, end_pt.x)), 4),
                    "end_x_in": round(cm_to_inches(max(start_pt.x, end_pt.x)), 4),
                    "start_y_in": round(cm_to_inches(min(start_pt.y, end_pt.y)), 4),
                    "end_y_in": round(cm_to_inches(max(start_pt.y, end_pt.y)), 4),
                    "mid_x_in": round(cm_to_inches((start_pt.x + end_pt.x) / 2.0), 4),
                    "mid_y_in": round(cm_to_inches((start_pt.y + end_pt.y) / 2.0), 4),
                    "direction": None,
                    "angle_deg": None,
                    "radius_in": None
                }
                if line_info["axis"] == "X":
                    line_info["primary_start_in"] = line_info["start_x_in"]
                    line_info["primary_end_in"] = line_info["end_x_in"]
                    line_info["orth_in"] = line_info["mid_y_in"]
                else:
                    line_info["primary_start_in"] = line_info["start_y_in"]
                    line_info["primary_end_in"] = line_info["end_y_in"]
                    line_info["orth_in"] = line_info["mid_x_in"]

                try:
                    bend_info = _read_flat_pattern_bend_info(flat_pattern, edge)
                except Exception:
                    bend_info = None

                if bend_info is not None:
                    line_info["angle_deg"] = round(bend_info["angle_deg"], 2)
                    line_info["direction"] = bend_info["direction"]
                    if bend_info.get("radius_in") is not None:
                        line_info["radius_in"] = round(bend_info["radius_in"], 4)

                candidates.append(line_info)
            except Exception:
                continue
    except Exception:
        return []

    return _dedupe_flat_pattern_line_candidates(candidates)


def _read_flat_pattern_bend_info(flat_pattern, edge):
    bend_info = flat_pattern.getBendInfo(edge)
    if bend_info is None:
        return None

    # Python API commonly returns (success, is_up, angle_rad).
    if isinstance(bend_info, tuple):
        if len(bend_info) >= 3:
            success = bool(bend_info[0])
            if not success:
                return None
            return {
                "direction": "UP" if bend_info[1] else "DOWN",
                "angle_deg": radians_to_degrees(bend_info[2]),
                "radius_in": None
            }
        return None

    # Some builds expose an object-style API.
    info = {
        "direction": "UP",
        "angle_deg": 90.0,
        "radius_in": None
    }

    try:
        info["angle_deg"] = radians_to_degrees(bend_info.angle)
    except Exception:
        pass

    try:
        info["direction"] = "UP" if bend_info.isUpDirection else "DOWN"
    except Exception:
        pass

    try:
        info["radius_in"] = cm_to_inches(bend_info.bendRadius)
    except Exception:
        pass

    return info


_HINGE_MERGE_TOLERANCE_IN = 2.000000731e-4


def _candidate_hinge_points(candidate):
    start = _make_point(
        candidate.get("hinge_start_x_in", candidate.get("start_x_in", 0.0)),
        candidate.get("hinge_start_y_in", candidate.get("start_y_in", 0.0)))
    end = _make_point(
        candidate.get("hinge_end_x_in", candidate.get("end_x_in", 0.0)),
        candidate.get("hinge_end_y_in", candidate.get("end_y_in", 0.0)))
    return start, end


def _canonical_candidate_hinge_key(candidate):
    start, end = _candidate_hinge_points(candidate)
    start_key = (round(start["x_in"], 4), round(start["y_in"], 4))
    end_key = (round(end["x_in"], 4), round(end["y_in"], 4))
    return tuple(sorted((start_key, end_key)))


def _candidate_angle_key(candidate):
    try:
        value = candidate.get("angle_deg")
        return None if value is None else round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _candidate_radius_key(candidate):
    try:
        value = candidate.get("radius_in")
        return None if value is None else round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _candidates_share_hinge_line(left, right):
    if left.get("isStraight") is not True or right.get("isStraight") is not True:
        return False
    if left.get("direction") != right.get("direction"):
        return False
    if _candidate_angle_key(left) != _candidate_angle_key(right):
        return False
    if _candidate_radius_key(left) != _candidate_radius_key(right):
        return False

    left_start, left_end = _candidate_hinge_points(left)
    right_start, right_end = _candidate_hinge_points(right)
    dx = left_end["x_in"] - left_start["x_in"]
    dy = left_end["y_in"] - left_start["y_in"]
    length = math.hypot(dx, dy)
    if length <= _HINGE_MERGE_TOLERANCE_IN:
        return False
    ux = dx / length
    uy = dy / length
    for point in (right_start, right_end):
        px = point["x_in"] - left_start["x_in"]
        py = point["y_in"] - left_start["y_in"]
        if abs(_v5_cross(ux, uy, px, py)) > _HINGE_MERGE_TOLERANCE_IN:
            return False
    return True


def _candidate_hinge_segments(candidate):
    raw_segments = candidate.get("hingeSegments")
    if raw_segments is None:
        start, end = _candidate_hinge_points(candidate)
        return [[start, end]]
    result = []
    for raw_segment in raw_segments:
        if isinstance(raw_segment, dict):
            start = raw_segment.get("start")
            end = raw_segment.get("end")
        elif isinstance(raw_segment, (list, tuple)) and len(raw_segment) == 2:
            start, end = raw_segment
        else:
            return []
        if not isinstance(start, dict) or not isinstance(end, dict):
            return []
        result.append([
            _make_point(start.get("x_in", 0.0), start.get("y_in", 0.0)),
            _make_point(end.get("x_in", 0.0), end.get("y_in", 0.0))
        ])
    return result


def _invalidate_hinge_merge(representative, group, reason):
    representative["isStraight"] = False
    representative["hingeMergeQualified"] = False
    representative["hingeMergeFailureReason"] = reason
    representative["hingeSegments"] = [
        segment
        for item in group
        for segment in _candidate_hinge_segments(item)
    ]
    return representative


def _merge_collinear_hinge_candidates(group):
    representative = dict(group[0])
    if any(item.get("isStraight") is not True for item in group):
        return _invalidate_hinge_merge(representative, group, "non-straight-source-segment")

    all_segments = []
    for item in group:
        item_segments = _candidate_hinge_segments(item)
        if not item_segments:
            return _invalidate_hinge_merge(representative, group, "missing-source-hinge-segment")
        all_segments.extend(item_segments)

    reference_start, reference_end = all_segments[0]
    ref_dx = reference_end["x_in"] - reference_start["x_in"]
    ref_dy = reference_end["y_in"] - reference_start["y_in"]
    ref_length = math.hypot(ref_dx, ref_dy)
    tolerance = _HINGE_MERGE_TOLERANCE_IN
    if ref_length <= tolerance:
        return _invalidate_hinge_merge(representative, group, "degenerate-source-hinge-segment")
    ux = ref_dx / ref_length
    uy = ref_dy / ref_length
    if ux < -tolerance or (abs(ux) <= tolerance and uy < 0.0):
        ux = -ux
        uy = -uy

    projected = []
    for segment in all_segments:
        start, end = segment
        dx = end["x_in"] - start["x_in"]
        dy = end["y_in"] - start["y_in"]
        segment_length = math.hypot(dx, dy)
        if segment_length <= tolerance:
            return _invalidate_hinge_merge(representative, group, "degenerate-source-hinge-segment")
        if abs(_v5_cross(ux, uy, dx / segment_length, dy / segment_length)) > tolerance:
            return _invalidate_hinge_merge(representative, group, "non-parallel-source-hinge-segments")

        values = []
        for point in (start, end):
            px = point["x_in"] - reference_start["x_in"]
            py = point["y_in"] - reference_start["y_in"]
            if abs(_v5_cross(ux, uy, px, py)) > tolerance:
                return _invalidate_hinge_merge(representative, group, "non-collinear-source-hinge-segments")
            values.append(px * ux + py * uy)
        projected.append((min(values), max(values), start, end))

    projected.sort(key=lambda item: (item[0], item[1]))
    # Overlapping (or contained) spans on the same verified line with compatible
    # bend metadata are the same physical hinge reported twice by the flat
    # pattern; their union is the hinge. Disjoint spans stay separate.
    coalesced = []
    for item in projected:
        if coalesced and item[0] < coalesced[-1][1] - tolerance:
            last = coalesced[-1]
            coalesced[-1] = (last[0], max(last[1], item[1]), last[2], last[3])
        else:
            coalesced.append(item)
    projected = coalesced

    # Unrounded: rounding each projected point independently would move the
    # spans of a diagonal hinge off their common line (collinearity is exact).
    def on_line(value):
        return {"x_in": reference_start["x_in"] + ux * value, "y_in": reference_start["y_in"] + uy * value}

    envelope_start = on_line(projected[0][0])
    envelope_end = on_line(projected[-1][1])
    ordered_segments = [[on_line(start_value), on_line(end_value)]
                        for start_value, end_value, _, _ in projected]

    representative["hinge_start_x_in"] = envelope_start["x_in"]
    representative["hinge_start_y_in"] = envelope_start["y_in"]
    representative["hinge_end_x_in"] = envelope_end["x_in"]
    representative["hinge_end_y_in"] = envelope_end["y_in"]
    representative["hingeSegments"] = ordered_segments
    representative["hingeMergeQualified"] = True
    representative.pop("hingeMergeFailureReason", None)
    return representative


def _dedupe_flat_pattern_line_candidates(candidates):
    if len(candidates) <= 1:
        if candidates:
            candidate = dict(candidates[0])
            candidate["hingeSegments"] = _candidate_hinge_segments(candidate)
            candidate["hingeMergeQualified"] = candidate.get("isStraight") is True
            return [candidate]
        return candidates

    # Step 1: collapse duplicate center/extent representations of the same segment.
    duplicate_groups = {}
    for candidate in candidates:
        key = (
            candidate.get("direction"),
            _candidate_angle_key(candidate),
            _canonical_candidate_hinge_key(candidate)
        )
        duplicate_groups.setdefault(key, []).append(candidate)

    segment_reps = []
    for group in duplicate_groups.values():
        representative = dict(max(group, key=lambda item: item.get("length_in", 0.0)))
        representative["distanceFromEdge_in"] = round(
            sum(item.get("distanceFromEdge_in", 0.0) for item in group) / len(group),
            4
        )
        representative["edge_offset_neg_in"] = round(
            sum(item.get("edge_offset_neg_in", 0.0) for item in group) / len(group),
            4
        )
        representative["edge_offset_pos_in"] = round(
            sum(item.get("edge_offset_pos_in", 0.0) for item in group) / len(group),
            4
        )
        representative["orth_in"] = round(
            sum(item.get("orth_in", 0.0) for item in group) / len(group),
            4
        )
        representative["mid_x_in"] = round(
            sum(item.get("mid_x_in", 0.0) for item in group) / len(group),
            4
        )
        representative["mid_y_in"] = round(
            sum(item.get("mid_y_in", 0.0) for item in group) / len(group),
            4
        )
        representative["isStraight"] = all(item.get("isStraight") is True for item in group)
        representative["hingeSegments"] = _candidate_hinge_segments(representative)
        representative["hingeMergeQualified"] = representative["isStraight"]
        representative["flangeBranches"] = _build_flange_branch_payload(
            representative,
            [(representative.get("primary_start_in", 0.0), representative.get("primary_end_in", 0.0))]
        )
        segment_reps.append(representative)

    # Step 2: merge only source spans proven to lie on the same infinite
    # straight line and to carry compatible bend metadata.  This handles
    # arbitrary line orientations and avoids the old 0.01-inch axis bucket,
    # which could merge nearby but physically distinct bends.
    logical_groups = []
    for candidate in sorted(segment_reps, key=_canonical_candidate_hinge_key):
        matching_group = next(
            (group for group in logical_groups if _candidates_share_hinge_line(group[0], candidate)),
            None)
        if matching_group is None:
            logical_groups.append([candidate])
        else:
            matching_group.append(candidate)

    merged = []
    for group in logical_groups:
        if len(group) == 1:
            merged.append(group[0])
            continue

        representative = _merge_collinear_hinge_candidates(group)
        intervals = sorted(
            (item.get("primary_start_in", 0.0), item.get("primary_end_in", 0.0))
            for item in group
        )
        collapsed_intervals = []
        for start_in, end_in in intervals:
            if not collapsed_intervals:
                collapsed_intervals.append([start_in, end_in])
                continue
            prev_start, prev_end = collapsed_intervals[-1]
            if start_in <= prev_end + 0.02:
                collapsed_intervals[-1][1] = max(prev_end, end_in)
            else:
                collapsed_intervals.append([start_in, end_in])

        total_length = sum(
            math.hypot(
                float(segment[1].get("x_in", 0.0)) - float(segment[0].get("x_in", 0.0)),
                float(segment[1].get("y_in", 0.0)) - float(segment[0].get("y_in", 0.0)))
            for segment in representative.get("hingeSegments", [])
        )
        representative["length_in"] = round(total_length, 4)
        representative["primary_start_in"] = round(collapsed_intervals[0][0], 4)
        representative["primary_end_in"] = round(collapsed_intervals[-1][1], 4)
        positive_offsets = [
            item.get("distanceFromEdge_in", 0.0)
            for item in group
            if item.get("distanceFromEdge_in", 0.0) > 0.0
        ]
        if positive_offsets:
            representative["distanceFromEdge_in"] = round(sum(positive_offsets) / len(positive_offsets), 4)
        else:
            representative["distanceFromEdge_in"] = 0.0
        representative["edge_offset_neg_in"] = round(
            sum(item.get("edge_offset_neg_in", 0.0) for item in group) / len(group),
            4
        )
        representative["edge_offset_pos_in"] = round(
            sum(item.get("edge_offset_pos_in", 0.0) for item in group) / len(group),
            4
        )
        representative["closest_side"] = "NEG" if representative["edge_offset_neg_in"] <= representative["edge_offset_pos_in"] else "POS"
        representative["orth_in"] = round(
            sum(item.get("orth_in", 0.0) for item in group) / len(group),
            4
        )
        if representative.get("axis") == "X":
            representative["start_x_in"] = representative["primary_start_in"]
            representative["end_x_in"] = representative["primary_end_in"]
            representative["mid_x_in"] = round((representative["start_x_in"] + representative["end_x_in"]) / 2.0, 4)
            representative["mid_y_in"] = representative["orth_in"]
        else:
            representative["start_y_in"] = representative["primary_start_in"]
            representative["end_y_in"] = representative["primary_end_in"]
            representative["mid_y_in"] = round((representative["start_y_in"] + representative["end_y_in"]) / 2.0, 4)
            representative["mid_x_in"] = representative["orth_in"]
        representative["flangeBranches"] = _build_flange_branch_payload(representative, collapsed_intervals)
        merged.append(representative)

    return sorted(
        merged,
        key=lambda item: (
            item.get("axis", ""),
            item.get("orth_in", 0.0),
            item.get("primary_start_in", 0.0),
            item.get("length_in", 0.0)
        )
    )


def _line_overlap_in(left, right):
    return max(
        0.0,
        min(left.get("primary_end_in", 0.0), right.get("primary_end_in", 0.0)) -
        max(left.get("primary_start_in", 0.0), right.get("primary_start_in", 0.0))
    )


def _outside_setback_in(angle_deg, radius_in, thickness_in):
    try:
        angle_rad = math.radians(abs(angle_deg))
        if angle_rad <= 1e-6:
            return 0.0
        return math.tan(angle_rad / 2.0) * max(0.0, radius_in + thickness_in)
    except Exception:
        return 0.0


def _assign_flat_pattern_lineage(candidates, thickness_in):
    if not candidates:
        return []

    annotated = [dict(candidate) for candidate in candidates]
    for item in annotated:
        item["_parent_index"] = None
        item["_edge_distance_in"] = round(
            item.get("edge_offset_neg_in", 0.0) if item.get("closest_side") == "NEG"
            else item.get("edge_offset_pos_in", 0.0),
            4
        )
        item["referenceType"] = "EDGE"
        item["referenceDistance_in"] = round(item["_edge_distance_in"], 4)

    for idx, item in enumerate(annotated):
        best_parent_idx = None
        best_parent_score = None

        for parent_idx, parent in enumerate(annotated):
            if idx == parent_idx:
                continue
            if item.get("axis") != parent.get("axis"):
                continue
            if item.get("closest_side") != parent.get("closest_side"):
                continue

            parent_edge_distance = parent.get("_edge_distance_in", 0.0)
            child_edge_distance = item.get("_edge_distance_in", 0.0)
            if parent_edge_distance >= child_edge_distance - 0.01:
                continue

            overlap_in = _line_overlap_in(item, parent)
            min_required_overlap = max(0.5, min(item.get("length_in", 0.0), parent.get("length_in", 0.0)) * 0.35)
            if overlap_in < min_required_overlap:
                continue

            gap_in = child_edge_distance - parent_edge_distance
            score = (gap_in, -overlap_in, abs(item.get("length_in", 0.0) - parent.get("length_in", 0.0)))
            if best_parent_score is None or score < best_parent_score:
                best_parent_score = score
                best_parent_idx = parent_idx

        if best_parent_idx is not None:
            parent = annotated[best_parent_idx]
            item["_parent_index"] = best_parent_idx
            item["referenceType"] = "PREVIOUS_BEND"
            centerline_gap_in = max(0.0, item.get("_edge_distance_in", 0.0) - parent.get("_edge_distance_in", 0.0))
            parent_outside_setback_in = _outside_setback_in(
                parent.get("angle_deg", 90.0),
                parent.get("radius_in", 0.0) or 0.0,
                thickness_in
            )
            item["centerlineReferenceDistance_in"] = round(centerline_gap_in, 4)
            item["referenceDistance_in"] = round(
                centerline_gap_in + parent_outside_setback_in,
                4
            )
            item["parentOutsideSetback_in"] = round(parent_outside_setback_in, 4)

    depth_cache = {}

    def _depth(candidate_index):
        if candidate_index in depth_cache:
            return depth_cache[candidate_index]
        parent_index = annotated[candidate_index].get("_parent_index")
        if parent_index is None:
            depth_cache[candidate_index] = 0
        else:
            depth_cache[candidate_index] = _depth(parent_index) + 1
        return depth_cache[candidate_index]

    def _root_index(candidate_index):
        parent_index = annotated[candidate_index].get("_parent_index")
        while parent_index is not None:
            candidate_index = parent_index
            parent_index = annotated[candidate_index].get("_parent_index")
        return candidate_index

    direction_cache = {}

    def _process_direction(candidate_index):
        if candidate_index in direction_cache:
            return direction_cache[candidate_index]

        # Fusion's isUpDirection is already relative to the flat-pattern face;
        # the edge-distance lineage is only a dimensioning reference.
        direction_cache[candidate_index] = annotated[candidate_index].get("direction") or "UP"
        return direction_cache[candidate_index]

    ordered_indices = sorted(
        range(len(annotated)),
        key=lambda i: (
            _depth(i),
            annotated[_root_index(i)].get("axis", ""),
            annotated[_root_index(i)].get("closest_side", ""),
            annotated[_root_index(i)].get("_edge_distance_in", 0.0),
            annotated[i].get("referenceDistance_in", 0.0),
            -annotated[i].get("length_in", 0.0)
        )
    )

    old_to_new_id = {}
    for export_id, candidate_index in enumerate(ordered_indices, start=1):
        old_to_new_id[candidate_index] = export_id

    ordered = []
    for export_id, candidate_index in enumerate(ordered_indices, start=1):
        item = dict(annotated[candidate_index])
        item["id"] = export_id
        item["chainDepth"] = _depth(candidate_index)
        item["sequenceHint"] = export_id
        item["flatPatternDirection"] = item.get("direction") or "UP"
        item["direction"] = _process_direction(candidate_index)
        parent_index = item.get("_parent_index")
        item["parentBendId"] = old_to_new_id[parent_index] if parent_index is not None else None
        item["flangeBranches"] = [dict(branch) for branch in (item.get("flangeBranches", []) or [])]
        item.pop("_parent_index", None)
        item.pop("_edge_distance_in", None)
        ordered.append(item)

    ordered = _refine_flange_branches_by_vertices(ordered)
    for item in ordered:
        branches = []
        export_id = item.get("id", 0)
        for branch_index, branch in enumerate(item.get("flangeBranches", []) or [], start=1):
            branch_item = dict(branch)
            axis = branch_item.get("axis", item.get("axis"))
            orth_in = round(branch_item.get("orth_in", item.get("orth_in", 0.0)), 4)
            start_primary = round(branch_item.get("start_primary_in", 0.0), 4)
            end_primary = round(branch_item.get("end_primary_in", 0.0), 4)
            branch_item["branchIndex"] = branch_index
            branch_item["flangeId"] = f"F{branch_index}:B{export_id}"
            branch_item["hiddenBranchId"] = f"BEND:{export_id}:FLANGE:{branch_index}"
            branch_item["branchFamily"] = f"F{branch_index}"
            branch_item["ownerBendId"] = export_id
            branch_item["ownerSequenceHint"] = int(item.get("sequenceHint", export_id))
            branch_item["startVertexId"] = f"V:{axis}:{orth_in:.4f}:{start_primary:.4f}"
            branch_item["endVertexId"] = f"V:{axis}:{orth_in:.4f}:{end_primary:.4f}"
            branches.append(branch_item)
        item["flangeBranches"] = branches

    return _assign_flange_branch_lineage(ordered)


def _interval_overlap_in(start_a, end_a, start_b, end_b):
    return max(0.0, min(end_a, end_b) - max(start_a, start_b))


def _branch_key(value):
    if not value:
        return None
    match = re.search(r"F(\d+)", str(value))
    if not match:
        return None
    return f"F{match.group(1)}"


def _bend_intersection_primary_coord(item, other):
    if item.get("axis") == other.get("axis"):
        return None

    item_start = float(item.get("primary_start_in", 0.0))
    item_end = float(item.get("primary_end_in", 0.0))
    other_start = float(other.get("primary_start_in", 0.0))
    other_end = float(other.get("primary_end_in", 0.0))
    item_orth = float(item.get("orth_in", 0.0))
    other_orth = float(other.get("orth_in", 0.0))
    tolerance = 1e-4

    if item_start > item_end:
        item_start, item_end = item_end, item_start
    if other_start > other_end:
        other_start, other_end = other_end, other_start

    if other_start - tolerance <= item_orth <= other_end + tolerance and \
            item_start - tolerance <= other_orth <= item_end + tolerance:
        return round(other_orth, 4)
    return None


def _refine_flange_branches_by_vertices(ordered):
    if not ordered:
        return ordered

    refined = []
    for item in ordered:
        item_id = int(item.get("id") or 0)
        base_branches = item.get("flangeBranches") or _build_flange_branch_payload(
            item,
            [(float(item.get("primary_start_in", 0.0)), float(item.get("primary_end_in", 0.0)))]
        )
        split_branches = []
        for branch in base_branches:
            start_primary = float(branch.get("start_primary_in", 0.0))
            end_primary = float(branch.get("end_primary_in", 0.0))
            if start_primary > end_primary:
                start_primary, end_primary = end_primary, start_primary
            split_points = [start_primary, end_primary]

            for other in ordered:
                other_id = int(other.get("id") or 0)
                if other_id <= 0 or item_id <= 0:
                    continue
                if other_id >= item_id:
                    continue
                intersection_primary = _bend_intersection_primary_coord(item, other)
                if intersection_primary is None:
                    continue
                if intersection_primary <= start_primary + 0.02 or intersection_primary >= end_primary - 0.02:
                    continue
                split_points.append(intersection_primary)

            split_points = sorted(split_points)
            deduped_points = []
            for point in split_points:
                if not deduped_points or abs(point - deduped_points[-1]) > 1e-4:
                    deduped_points.append(point)

            for idx in range(len(deduped_points) - 1):
                seg_start = deduped_points[idx]
                seg_end = deduped_points[idx + 1]
                if seg_end - seg_start <= 0.05:
                    continue
                split_branches.extend(_build_flange_branch_payload(item, [(seg_start, seg_end)]))

        item_refined = dict(item)
        item_refined["flangeBranches"] = split_branches or base_branches
        refined.append(item_refined)

    return refined


def _assign_flange_branch_lineage(ordered):
    if not ordered:
        return ordered

    by_bend_id = {item.get("id"): item for item in ordered}
    for item in ordered:
        parent_bend_id = item.get("parentBendId")
        if not parent_bend_id:
            continue
        parent = by_bend_id.get(parent_bend_id)
        if not parent:
            continue
        parent_branches = parent.get("flangeBranches") or []
        if not parent_branches:
            continue

        child_start = float(item.get("primary_start_in", 0.0))
        child_end = float(item.get("primary_end_in", 0.0))
        best_branch = None
        best_score = None
        for branch in parent_branches:
            branch_start = float(branch.get("start_primary_in", 0.0))
            branch_end = float(branch.get("end_primary_in", 0.0))
            overlap = _interval_overlap_in(child_start, child_end, branch_start, branch_end)
            center_gap = abs(float(branch.get("mid_primary_in", 0.0)) - ((child_start + child_end) / 2.0))
            score = (-overlap, center_gap)
            if best_score is None or score < best_score:
                best_score = score
                best_branch = branch

        if best_branch is not None:
            item["parentFlangeId"] = best_branch.get("flangeId")
            item["parentHiddenBranchId"] = best_branch.get("hiddenBranchId")

    return _assign_cross_axis_flange_lineage(ordered)


def _assign_cross_axis_flange_lineage(ordered):
    if not ordered:
        return ordered

    def _orth_coord(item):
        if item.get("axis") == "Y":
            return float(item.get("mid_x_in", item.get("orth_in", 0.0)))
        return float(item.get("mid_y_in", item.get("orth_in", 0.0)))

    def _primary_bounds(item):
        start = float(item.get("primary_start_in", item.get("start_y_in", 0.0) if item.get("axis") == "Y" else item.get("start_x_in", 0.0)))
        end = float(item.get("primary_end_in", item.get("end_y_in", 0.0) if item.get("axis") == "Y" else item.get("end_x_in", 0.0)))
        if start > end:
            start, end = end, start
        return start, end

    interval_tolerance = 0.03
    endpoint_hit_tolerance = 0.15

    for item in ordered:
        if item.get("parentFlangeId") or item.get("parentHiddenBranchId"):
            continue

        item_axis = item.get("axis")
        item_orth = _orth_coord(item)
        item_start, item_end = _primary_bounds(item)
        item_length = max(0.0, item_end - item_start)
        if item_length <= 0.05:
            continue

        branch_scores = {}
        for candidate in ordered:
            candidate_id = int(candidate.get("id") or 0)
            item_id = int(item.get("id") or 0)
            if candidate_id <= 0 or item_id <= 0:
                continue
            if candidate_id >= item_id:
                continue
            if candidate.get("axis") == item_axis:
                continue

            candidate_orth = _orth_coord(candidate)
            for branch in candidate.get("flangeBranches") or []:
                branch_start = float(branch.get("start_primary_in", 0.0))
                branch_end = float(branch.get("end_primary_in", 0.0))
                if branch_start > branch_end:
                    branch_start, branch_end = branch_end, branch_start
                if item_orth < branch_start - interval_tolerance or item_orth > branch_end + interval_tolerance:
                    continue

                branch_key = _branch_key(branch.get("flangeId")) or _branch_key(branch.get("hiddenBranchId"))
                if not branch_key:
                    continue

                start_gap = abs(candidate_orth - item_start)
                end_gap = abs(candidate_orth - item_end)
                endpoint_gap = min(start_gap, end_gap)
                endpoint_hits = int(start_gap <= endpoint_hit_tolerance) + int(end_gap <= endpoint_hit_tolerance)
                if endpoint_hits <= 0 and endpoint_gap > max(0.25, item_length * 0.12):
                    continue

                stats = branch_scores.setdefault(branch_key, {
                    "hits": 0,
                    "distance": 0.0,
                    "best_repr": None
                })
                stats["hits"] += endpoint_hits
                stats["distance"] += endpoint_gap
                representative = (endpoint_gap, branch, candidate)
                if stats["best_repr"] is None or representative[0] < stats["best_repr"][0]:
                    stats["best_repr"] = representative

        if not branch_scores:
            continue

        best_branch_key = None
        best_score = None
        for branch_key, stats in branch_scores.items():
            representative_gap = stats["best_repr"][0] if stats["best_repr"] is not None else float("inf")
            score = (-stats["hits"], stats["distance"], representative_gap)
            if best_score is None or score < best_score:
                best_score = score
                best_branch_key = branch_key

        if best_branch_key is None:
            continue

        best_repr = branch_scores[best_branch_key]["best_repr"]
        if best_repr is None:
            continue
        best_branch = best_repr[1]
        item["parentFlangeId"] = best_branch.get("flangeId")
        item["parentHiddenBranchId"] = best_branch.get("hiddenBranchId")
        item["parentBranchInstanceId"] = best_branch.get("branchInstanceId") or best_branch.get("hiddenBranchId")

    return ordered


def _apply_feature_overrides_to_bends(bends, feature_overrides):
    if not bends or not feature_overrides:
        return bends

    remaining = list(feature_overrides)
    enriched = []
    for bend in sorted(bends, key=lambda item: item.get("id", 0)):
        merged = dict(bend)
        best_idx = None
        best_score = None
        for idx, candidate in enumerate(remaining):
            bend_length = bend.get("length_in", 0.0)
            cand_length = candidate.get("length_in", 0.0)
            length_delta = abs(cand_length - bend_length)
            angle_delta = abs((candidate.get("angle_deg") or 0.0) - (bend.get("angle_deg") or 0.0))
            score = (
                1 if length_delta > max(0.05, max(cand_length, bend_length) * 0.08) else 0,
                length_delta,
                angle_delta,
                candidate.get("id", 0)
            )
            if best_score is None or score < best_score:
                best_score = score
                best_idx = idx

        if best_idx is not None:
            feature = remaining.pop(best_idx)
            # Feature angles are only present when actually read (never defaulted), so they win
            # over the flat-pattern getBendInfo value, which can report 90 for every line.
            for key in ("angle_deg", "radius_in", "flangeHeight_in"):
                value = feature.get(key)
                if key == "angle_deg" and value not in (None, "", 0.0):
                    merged["angleSource"] = "featureParameter"
                if value not in (None, "", 0.0):
                    merged[key] = value
        enriched.append(merged)
    return enriched


def _enrich_bends_with_flat_pattern_data(bends, flat_pattern, feature_overrides=None, line_candidates=None):
    if not bends:
        return bends

    remaining = list(line_candidates or _extract_flat_pattern_line_candidates(flat_pattern))
    if not remaining:
        return _apply_feature_overrides_to_bends(bends, feature_overrides)

    enriched = []
    for bend in sorted(bends, key=lambda item: (-item.get("length_in", 0.0), item.get("id", 0))):
        merged = dict(bend)
        best_idx = None
        best_score = None

        for idx, candidate in enumerate(remaining):
            bend_length = bend.get("length_in", 0.0)
            cand_length = candidate.get("length_in", 0.0)
            length_delta = abs(cand_length - bend_length)
            tolerance = max(0.05, max(cand_length, bend_length) * 0.05)
            score = (
                1 if length_delta > tolerance else 0,
                length_delta,
                abs(candidate.get("distanceFromEdge_in", 0.0))
            )
            if best_score is None or score < best_score:
                best_score = score
                best_idx = idx

        if best_idx is not None:
            candidate = remaining.pop(best_idx)
            if merged.get("distanceFromEdge_in", 0.0) <= 0.0 and candidate.get("distanceFromEdge_in", 0.0) > 0.0:
                merged["distanceFromEdge_in"] = candidate["distanceFromEdge_in"]
            if merged.get("direction") in ("", None, "UP") and candidate.get("direction"):
                merged["direction"] = candidate["direction"]
            if merged.get("radius_in", 0.0) <= 0.0 and candidate.get("radius_in") is not None:
                merged["radius_in"] = candidate["radius_in"]
            if merged.get("angle_deg", 0.0) <= 0.0 and candidate.get("angle_deg") is not None:
                merged["angle_deg"] = candidate["angle_deg"]
            for key in (
                "axis",
                "closest_side",
                "start_x_in",
                "end_x_in",
                "start_y_in",
                "end_y_in",
                "mid_x_in",
                "mid_y_in"
            ):
                if key not in merged and key in candidate:
                    merged[key] = candidate[key]

        enriched.append(merged)

    enriched = sorted(enriched, key=lambda item: item.get("id", 0))
    return _apply_feature_overrides_to_bends(enriched, feature_overrides)


def _edge_matches_body(edge, sm_body):
    try:
        if hasattr(edge, "body") and edge.body == sm_body:
            return True
    except Exception:
        pass

    try:
        for face in edge.faces:
            try:
                if face.body == sm_body:
                    return True
            except Exception:
                pass
    except Exception:
        pass

    return False


def _bend_score(bends):
    if not bends:
        return (-1, -1, -1, -1, -1)

    valid_lengths = sum(1 for bend in bends if bend.get("length_in", 0.0) > 0.01)
    valid_angles = sum(1 for bend in bends if 1.0 <= (bend.get("angle_deg") or 0.0) <= 179.0)
    valid_radii = sum(1 for bend in bends if bend.get("radius_in", 0.0) > 0.0)
    valid_offsets = sum(1 for bend in bends if bend.get("distanceFromEdge_in", 0.0) > 0.0)
    return (valid_lengths, valid_angles, valid_radii, valid_offsets, len(bends))


def _candidate_by_method(candidates, target_method):
    for bends, method in candidates:
        if method == target_method:
            return bends, method
    return None, None


def _feature_angle_parameter_deg(feature):
    """Fusion does not expose the flange angle as a property; read the angular model
    parameter the feature created (e.g. expression '90 deg + 30 deg')."""
    try:
        design = adsk.fusion.Design.cast(_app.activeProduct)
        params = design.allParameters
        for i in range(params.count):
            param = params.item(i)
            try:
                owner = getattr(param, "createdBy", None)
                if owner is None or owner != feature:
                    continue
                if (param.unit or "").lower() not in ("deg", "rad"):
                    continue
                angle = radians_to_degrees(param.value)
                if 1.0 <= abs(angle) <= 179.0:
                    # Flange angle parameter is the fold from flat; return included angle.
                    return 180.0 - abs(angle)
            except Exception:
                continue
    except Exception:
        pass
    return None


def _extract_flange_feature_overrides(sm_component, sm_body, bend_radius_in):
    bends = []
    try:
        flange_feats = sm_component.features.flangeFeatures
        if not flange_feats or flange_feats.count <= 0:
            return bends, None

        bend_id = 1
        for i in range(flange_feats.count):
            ff = flange_feats.item(i)
            try:
                angle_deg = None
                bend_radius = bend_radius_in
                bend_len = 0.0
                matched_body = False
                direction = "UP"
                flange_height_in = None

                if hasattr(ff, "bendAngle"):
                    angle_val = _coerce_numeric_value(ff.bendAngle)
                    if angle_val is not None:
                        angle_deg = radians_to_degrees(angle_val)
                if angle_deg is None:
                    angle_deg = _feature_angle_parameter_deg(ff)
                if hasattr(ff, "bendRadius"):
                    radius_val = _coerce_numeric_value(ff.bendRadius)
                    if radius_val is not None:
                        bend_radius = cm_to_inches(radius_val)
                if hasattr(ff, "isBendUp"):
                    is_bend_up = _coerce_bool_value(ff.isBendUp)
                    if is_bend_up is not None:
                        direction = "UP" if is_bend_up else "DOWN"
                if hasattr(ff, "heightExtentDefinition"):
                    try:
                        extent = ff.heightExtentDefinition
                        flange_height_cm = _coerce_numeric_value(getattr(extent, "distance", None))
                        if flange_height_cm is None:
                            flange_height_cm = _coerce_numeric_value(getattr(extent, "value", None))
                        if flange_height_cm is not None:
                            flange_height_in = cm_to_inches(flange_height_cm)
                    except Exception:
                        pass

                if hasattr(ff, "edges"):
                    for edge in ff.edges:
                        try:
                            if _edge_matches_body(edge, sm_body):
                                matched_body = True
                            sp = edge.startVertex.geometry
                            ep = edge.endVertex.geometry
                            edge_len = math.sqrt((ep.x - sp.x) ** 2 + (ep.y - sp.y) ** 2 + (ep.z - sp.z) ** 2)
                            bend_len = max(bend_len, cm_to_inches(edge_len))
                        except Exception:
                            pass

                if hasattr(ff, "edges") and not matched_body:
                    continue

                bends.append({
                    "id": bend_id,
                    "angle_deg": round(angle_deg, 2) if angle_deg is not None else None,
                    "radius_in": round(bend_radius, 4),
                    "length_in": round(bend_len, 4),
                    "distanceFromEdge_in": 0.0,
                    "direction": direction,
                    "flangeHeight_in": round(flange_height_in, 4) if flange_height_in is not None else None
                })
                bend_id += 1
            except Exception:
                continue
    except Exception:
        return [], None

    return bends, "flangeFeatures"


def _extract_bends_from_features(sm_component, sm_body, bend_radius_in):
    bends = []

    try:
        bend_feats = sm_component.features.bendFeatures
        if not bend_feats or bend_feats.count <= 0:
            return bends, None

        bend_id = 1
        for i in range(bend_feats.count):
            bf = bend_feats.item(i)
            try:
                angle_deg = 90.0
                br = bend_radius_in
                bend_len = 0.0
                matched_body = False

                if hasattr(bf, "angle"):
                    angle_deg = radians_to_degrees(bf.angle.value)
                if hasattr(bf, "bendRadius"):
                    br = cm_to_inches(bf.bendRadius.value)

                if hasattr(bf, "edges"):
                    for edge in bf.edges:
                        try:
                            if _edge_matches_body(edge, sm_body):
                                matched_body = True
                            sp = edge.startVertex.geometry
                            ep = edge.endVertex.geometry
                            edge_len = math.sqrt((ep.x - sp.x) ** 2 + (ep.y - sp.y) ** 2 + (ep.z - sp.z) ** 2)
                            bend_len = max(bend_len, cm_to_inches(edge_len))
                        except Exception:
                            pass

                if hasattr(bf, "edges") and not matched_body:
                    continue

                bends.append({
                    "id": bend_id,
                    "angle_deg": round(angle_deg, 2),
                    "radius_in": round(br, 4),
                    "length_in": round(bend_len, 4),
                    "distanceFromEdge_in": 0.0,
                    "direction": "UP"
                })
                bend_id += 1
            except Exception:
                continue
    except Exception:
        return [], None

    return bends, "bendFeatures"


class ExportCancelled(Exception):
    """User cancelled an export prompt; abort silently without writing anything."""


def _valid_gauge(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _resolve_export_thickness(design, sm_component, sm_body, single_component_body, single_design_body):
    """Use a body-specific Fusion gauge. Ask once for missing or conflicting evidence."""
    with _timed("thickness detect"):
        readings = []
        radius = None
        authoritative = False
        timeline_hint = None
        if single_component_body:
            # The native rule is assigned to the component. Its bend radius is a
            # different parameter and must not replace the exporter's radius.
            try:
                rule = sm_component.activeSheetMetalRule
                assigned, _ = _rule_values(rule)
                if _valid_gauge(assigned):
                    readings.append((assigned, f"component.activeSheetMetalRule ({rule.name})"))
                    authoritative = True
            except Exception:
                pass
            feature, radius, source = _extract_rule_from_component_features(sm_component)
            if feature is None:
                feature, radius, source = _extract_rule_from_timeline(design, sm_component)
            if _valid_gauge(feature):
                if source.startswith("timeline[") and source.endswith("].thickness"):
                    # Other features, such as Shell, also have a thickness parameter.
                    timeline_hint = (feature, source)
                else:
                    readings.append((feature, source))
                    if source in ("component.sheetMetalFeatures", "component.flangeFeatures"):
                        authoritative = True

        cyl, source = _infer_thickness_from_cylinders(sm_body)
        flat = _flat_pattern_thickness(sm_component, sm_body)
        if _valid_gauge(cyl):
            readings.append((cyl, source))
        if _valid_gauge(flat):
            readings.append((flat, "flat-pattern skins"))
            authoritative = True
        if not authoritative and len(readings) < 2:
            planar, source = _measure_sheet_thickness(sm_body)
            if _valid_gauge(planar):
                readings.append((planar, source))

        # A design-wide rule can suggest a value if this is the only candidate.
        # Its presence alone does not establish the gauge of an imported solid.
        if not readings and timeline_hint:
            readings.append(timeline_hint)
        if not readings and single_design_body:
            try:
                rules = design.sheetMetalRules
                if _get_collection_count(rules) == 1:
                    rule = rules.item(0)
                    suggested, radius = _rule_values(rule)
                    if _valid_gauge(suggested):
                        readings.append((suggested, f"sheetMetalRules[0] ({rule.name})"))
            except Exception:
                pass

        gauge, method = readings[0] if readings else (None, None)
        agrees = bool(readings) and all(abs(v - gauge) <= 0.01 * gauge for v, _ in readings)
        certain = agrees and (authoritative or len(readings) > 1)
        if certain and len(readings) > 1:
            method = " / ".join(source for _, source in readings) + " (cross-checked)"

    with _timed("thickness dialog (user)"):
        if certain:
            return gauge, radius, method
        default = f"{cm_to_inches(gauge):.4f}" if gauge else ""
        if readings:
            evidence = "\n".join(f"{source}: {cm_to_inches(value):.4f} in" for value, source in readings)
            why = "The thickness readings disagree." if not agrees else "Only an estimate is available."
            prompt = f"{why}\n{evidence}\nEnter the sheet thickness in inches:"
            title = "Confirm Thickness"
        else:
            prompt, title = "Enter the sheet thickness in inches:", "Sheet Metal Thickness"
        entered, cancelled = _ui.inputBox(prompt, title, default)
        if cancelled:
            raise ExportCancelled()
        entered = entered.strip()
        if gauge and entered in ("", default):
            return gauge, radius, method + " (user confirmed)"
        try:
            value = float(entered) * 2.54
        except ValueError:
            value = None
        if not _valid_gauge(value):
            raise ValueError("Sheet thickness must be a finite positive length in inches.")
        return value, radius, "user input"


def _extract_bends_from_flat_pattern(flat_pattern, bend_radius_in, thickness_in, line_candidates=None):
    bends = []
    if line_candidates is None:
        line_candidates = _extract_flat_pattern_line_candidates(flat_pattern)
    line_candidates = _assign_flat_pattern_lineage(line_candidates, thickness_in)

    try:
        if not line_candidates:
            return bends, None

        bend_id = 1
        for line_info in line_candidates:
            try:
                if line_info.get("angle_deg") is None:
                    continue

                br = line_info.get("radius_in")
                if br is None:
                    br = bend_radius_in

                bends.append({
                    "id": line_info.get("id", bend_id),
                    "angle_deg": round(line_info["angle_deg"], 2),
                    "radius_in": round(br, 4),
                    "length_in": round(line_info["length_in"], 4),
                    "isStraight": line_info.get("isStraight") is True,
                    "curveType": line_info.get("curveType", ""),
                    "distanceFromEdge_in": round(line_info["distanceFromEdge_in"], 4),
                    "referenceType": line_info.get("referenceType", "EDGE"),
                    "referenceDistance_in": round(line_info.get("referenceDistance_in", line_info["distanceFromEdge_in"]), 4),
                    "centerlineReferenceDistance_in": round(
                        line_info.get("centerlineReferenceDistance_in", line_info.get("referenceDistance_in", line_info["distanceFromEdge_in"])),
                        4
                    ),
                    "parentOutsideSetback_in": round(line_info.get("parentOutsideSetback_in", 0.0), 4),
                    "parentFlangeId": line_info.get("parentFlangeId"),
                    "parentHiddenBranchId": line_info.get("parentHiddenBranchId"),
                    "flatPatternDirection": line_info.get("flatPatternDirection", line_info.get("direction") or "UP"),
                    "parentBendId": line_info.get("parentBendId"),
                    "chainDepth": int(line_info.get("chainDepth", 0)),
                    "sequenceHint": int(line_info.get("sequenceHint", bend_id)),
                    "direction": line_info.get("direction") or "UP",
                    "axis": line_info.get("axis"),
                    "closest_side": line_info.get("closest_side"),
                    "start_x_in": round(line_info.get("start_x_in", 0.0), 4),
                    "end_x_in": round(line_info.get("end_x_in", 0.0), 4),
                    "start_y_in": round(line_info.get("start_y_in", 0.0), 4),
                    "end_y_in": round(line_info.get("end_y_in", 0.0), 4),
                    "hinge_start_x_in": round(line_info.get("hinge_start_x_in", line_info.get("start_x_in", 0.0)), 4),
                    "hinge_start_y_in": round(line_info.get("hinge_start_y_in", line_info.get("start_y_in", 0.0)), 4),
                    "hinge_end_x_in": round(line_info.get("hinge_end_x_in", line_info.get("end_x_in", 0.0)), 4),
                    "hinge_end_y_in": round(line_info.get("hinge_end_y_in", line_info.get("end_y_in", 0.0)), 4),
                    "hingeSegments": [
                        [_make_point(segment[0].get("x_in", 0.0), segment[0].get("y_in", 0.0)),
                         _make_point(segment[1].get("x_in", 0.0), segment[1].get("y_in", 0.0))]
                        for segment in line_info.get("hingeSegments", [])
                        if isinstance(segment, (list, tuple)) and len(segment) == 2
                    ],
                    "hingeMergeQualified": line_info.get("hingeMergeQualified") is True,
                    "hingeMergeFailureReason": line_info.get("hingeMergeFailureReason", ""),
                    "mid_x_in": round(line_info.get("mid_x_in", 0.0), 4),
                    "mid_y_in": round(line_info.get("mid_y_in", 0.0), 4),
                    "flangeBranches": line_info.get("flangeBranches", [])
                })
                bend_id += 1
            except Exception:
                continue
    except Exception:
        return [], None

    return bends, "flatPatternBendLines"


def _folded_cylinder_bend_measurements(sm_body):
    """Measure every cylindrical bend face of the folded body: sweep angle and axial length."""
    """The turn comes from the normals of the two planar faces tangent to the cylinder
    (independent of arc/spline/oblique edges); the length is the projection of the face
    onto the cylinder axis. Each record also carries the adjacent planar face areas,
    used to associate cylinders with flat-pattern bend lines."""
    measurements = []
    feature_order = None
    try:
        for face in sm_body.faces:
            geom = face.geometry
            if geom.objectType != adsk.core.Cylinder.classType():
                continue
            cyl = adsk.core.Cylinder.cast(geom)
            axis = cyl.axis.copy()
            axis.normalize()
            origin = cyl.origin
            proj = []
            for vertex in face.vertices:
                proj.append(origin.vectorTo(vertex.geometry).dotProduct(axis))
            axial_len = (max(proj) - min(proj)) if len(proj) >= 2 else 0.0
            planes = {}
            for edge in face.edges:
                # Tangent planes meet the cylinder on generatrix lines (parallel to the
                # axis); end/side walls meet it on arcs, splines or oblique cuts.
                try:
                    if edge.geometry.objectType != adsk.core.Line3D.classType():
                        continue
                    sp, ep = edge.startVertex.geometry, edge.endVertex.geometry
                    direction = sp.vectorTo(ep)
                    if direction.length <= 0 or abs(direction.dotProduct(axis)) / direction.length < 0.999:
                        continue
                except Exception:
                    continue
                for other in edge.faces:
                    try:
                        # This face is cylindrical. A planar neighbor cannot
                        # be the same face, so only its identifier is needed.
                        if other.geometry.objectType != adsk.core.Plane.classType():
                            continue
                        other_token = other.entityToken
                        if other_token in planes:
                            continue
                        ok, normal = other.evaluator.getNormalAtPoint(other.pointOnFace)
                        if ok:
                            planes[other_token] = (normal, other.area)
                    except Exception:
                        pass
            turn = None
            if len(planes) == 2:
                (n1, a1), (n2, a2) = planes.values()
                turn = radians_to_degrees(math.acos(max(-1.0, min(1.0, n1.dotProduct(n2)))))
            else:
                for edge in face.edges:
                    try:
                        if edge.geometry.objectType == adsk.core.Arc3D.classType():
                            arc = adsk.core.Arc3D.cast(edge.geometry)
                            s = radians_to_degrees(abs(arc.endAngle - arc.startAngle))
                            turn = s if turn is None else max(turn, s)
                    except Exception:
                        pass
            if turn is None or axial_len <= 0.0 or turn < 0.5:
                continue
            if feature_order is None:
                feature_order = _feature_order_by_face_token(sm_body)
            try:
                token = face.entityToken
            except Exception:
                token = None
            measurements.append({
                "token": token,
                "angle_deg": round(180.0 - turn, 2),
                "turn_deg": round(turn, 2),
                "length_in": cm_to_inches(axial_len),
                "radius_in": cm_to_inches(cyl.radius),
                "axis": (round(axis.x, 3), round(axis.y, 3), round(axis.z, 3)),
                "center": (origin.x, origin.y, origin.z, axis.x, axis.y, axis.z),
                "planes": {t: cm_to_inches(cm_to_inches(a)) for t, (_, a) in planes.items()},
                "featureOrder": feature_order.get(token, 10 ** 6)
            })
    except Exception:
        return []
    return _with_flat_equivalent_areas(_merge_coaxial_skins(measurements))


def _folded_reference_mesh(sm_body):
    """Triangle mesh of the real folded body, straight from Fusion (mm). It is the
    reference for the final-shape check and must never be rebuilt from bend angles."""
    try:
        calc = sm_body.meshManager.createMeshCalculator()
        calc.setQuality(adsk.fusion.TriangleMeshQualityOptions.HighQualityTriangleMesh)
        mesh = calc.calculate()
        positions = [round(v * 10.0, 4) for v in mesh.nodeCoordinatesAsDouble]
        triangles = list(mesh.nodeIndices)
        if not positions or not triangles:
            return None
        return {"units": "mm", "source": "fusion-meshCalculator", "quality": "high",
                "toleranceMm": round(calc.surfaceTolerance * 10.0, 4) if calc.surfaceTolerance else 0.05,
                "positions": positions, "triangles": triangles}
    except Exception:
        return None


def _with_flat_equivalent_areas(measurements):
    """Flat panels are split on bend centre lines, so each one also holds half of every
    adjacent bend zone. Add that strip to the folded planar areas before comparing."""
    extra = {}
    for m in measurements:
        t = m.get("thickness_in") or 0.0
        zone = math.radians(m["turn_deg"]) * (m["radius_in"] + 0.44 * t) * m["length_in"] / 2.0
        for token in m.get("planes") or {}:
            extra[token] = extra.get(token, 0.0) + zone
    for m in measurements:
        planes = m.get("planes") or {}
        m["adjacentAreas_in2"] = sorted(a + extra.get(t, 0.0) for t, a in planes.items())
    return measurements


def _merge_coaxial_skins(measurements):
    """Inner and outer cylinder of one bend share the axis line; keep the inner one."""
    def same_axis(a, b):
        ox, oy, oz, ax, ay, az = a["center"]
        px, py, pz, bx, by, bz = b["center"]
        if abs(ax * bx + ay * by + az * bz) < 0.999:
            return False
        dx, dy, dz = px - ox, py - oy, pz - oz
        t = dx * ax + dy * ay + dz * az
        return (dx - t * ax) ** 2 + (dy - t * ay) ** 2 + (dz - t * az) ** 2 < 1.0e-6
    kept = []
    for m in sorted(measurements, key=lambda m: m["radius_in"]):
        inner = next((k for k in kept if same_axis(k, m) and abs(k["turn_deg"] - m["turn_deg"]) < 1.0
                      and abs(k["radius_in"] - m["radius_in"]) > 1.0e-4), None)
        if inner is not None:
            inner.setdefault("thickness_in", m["radius_in"] - inner["radius_in"])
            continue
        kept.append(m)
    return kept


_SKIN_DIAG = {}
# Folded face token -> sheet skin component (0/1), filled by _folded_bend_inner_skins.
_FACE_SKIN = {}


def _unique_face_indices(faces):
    """Converted bodies may have multiple faces sharing a source tempId."""
    indices = {}
    for i, face in enumerate(faces):
        temp_id = getattr(face, "tempId", None)
        if temp_id is not None:
            indices[temp_id] = None if temp_id in indices else i
    return indices


def _body_revision_id(body):
    try:
        return body.revisionId
    except (RuntimeError, AttributeError):
        return None


def _folded_bend_inner_skins(sm_body, thickness_cm=None, face_snapshot=None):
    """Split the folded body into its two sheet skins and report, per bend, which
    skin carries the inner (concave) cylinder. Returns [{length_in, skin}]."""
    _SKIN_DIAG.clear()
    _FACE_SKIN.clear()
    try:
        revision = _body_revision_id(sm_body) if face_snapshot is not None else None
        collection = sm_body.faces
        faces = [collection.item(i) for i in range(collection.count)]
        geometry = [f.geometry for f in faces]
        plane_type = adsk.core.Plane.classType()
        cylinder_type = adsk.core.Cylinder.classType()
        types = [g.objectType for g in geometry]
        thickness = thickness_cm if thickness_cm and thickness_cm > 0 else None
        if thickness is None:
            radii = sorted({round(adsk.core.Cylinder.cast(g).radius, 5)
                            for g, kind in zip(geometry, types) if kind == cylinder_type})
            for ai, a in enumerate(radii):
                for b in radii[ai + 1:]:
                    d = b - a
                    if d > 1e-4:
                        if thickness is None or d < thickness:
                            thickness = d
                        break
        if thickness is None:
            return []

        def line_len(edge):
            if edge.geometry.objectType != adsk.core.Line3D.classType():
                return None
            return edge.startVertex.geometry.distanceTo(edge.endVertex.geometry)

        def is_skin(face, gtype):
            # Side walls are thickness-wide strips: area / perimeter ~= t / 2. Skin faces
            # are much wider even when relief notches give them thickness-length edges.
            if gtype not in (plane_type, cylinder_type):
                return False
            if gtype == cylinder_type:
                # Bend arcs can be narrower than the ratio test; their straight edges run
                # the hinge length, while hole/relief walls only have thickness-long lines.
                return any((line_len(e) or 0.0) > 2 * thickness for e in face.edges)
            perimeter = sum(e.length for e in face.edges)
            if perimeter <= 0:
                return False
            return face.area / perimeter > 0.75 * thickness

        tokens = [f.entityToken for f in faces]
        index = {t: i for i, t in enumerate(tokens)}
        skin = [is_skin(f, kind) for f, kind in zip(faces, types)]
        index_by_temp_id = _unique_face_indices(faces)
        if revision and _body_revision_id(sm_body) == revision:
            face_snapshot.update(body=sm_body, revision=revision, faces=faces, geometry=geometry,
                                 tokens=tokens, indices=index_by_temp_id)
        # Only skin faces are traversed. The cylinders use their same adjacency
        # again when associating the two bend skins with the neighboring planes.
        adjacent = [[] for _ in faces]
        comp = [-1] * len(faces)
        n_comp = 0
        for start in range(len(faces)):
            if not skin[start] or comp[start] >= 0:
                continue
            stack = [start]
            comp[start] = n_comp
            while stack:
                cur = stack.pop()
                for e in faces[cur].edges:
                    for nf in e.faces:
                        j = index_by_temp_id.get(getattr(nf, "tempId", None))
                        if j is None:
                            j = index.get(nf.entityToken)
                        if j is not None and skin[j]:
                            if types[cur] == cylinder_type and types[j] == plane_type:
                                adjacent[cur].append(j)
                            if comp[j] < 0:
                                comp[j] = n_comp
                                stack.append(j)
            n_comp += 1
        _SKIN_DIAG.update({"thickness_cm": thickness, "faces": len(faces),
                           "skinFaces": sum(skin), "components": n_comp,
                           "componentSizes": [comp.count(k) for k in range(n_comp)]})
        if n_comp != 2:
            return []
        _FACE_SKIN.update({tokens[i]: comp[i] for i in range(len(faces)) if comp[i] >= 0})

        order = _feature_order_by_face_token(sm_body)
        groups = {}
        for i, f in enumerate(faces):
            if not skin[i] or types[i] != cylinder_type:
                continue
            length = max((line_len(e) or 0.0) for e in f.edges)
            cylinder = adsk.core.Cylinder.cast(geometry[i])
            radius, axis, origin = cylinder.radius, cylinder.axis, cylinder.origin
            key = (order.get(tokens[i], 10 ** 6), round(length, 3),
                   round(origin.x, 2), round(origin.y, 2), round(origin.z, 2),
                   round(abs(axis.x), 2), round(abs(axis.y), 2), round(abs(axis.z), 2))
            panels = {tokens[j] for j in adjacent[i]}
            groups.setdefault(key, []).append((radius, comp[i], length, key[0], panels))
        result = []
        for members in groups.values():
            if len(members) < 2:
                continue
            inner = min(members, key=lambda m: m[0])
            result.append({"length_in": cm_to_inches(inner[2]), "skin": inner[1],
                           "featureOrder": inner[3],
                           "_panels": set().union(*(m[4] for m in members))})
        # Bend adjacency in the folded part: two bends bound the same flat panel.
        for i, a in enumerate(result):
            a["adjacent"] = sorted(j for j, b in enumerate(result) if j != i and a["_panels"] & b["_panels"])
        for r in result:
            del r["_panels"]
        _SKIN_DIAG["skins"] = result
        return result
    except Exception as exc:
        _SKIN_DIAG["error"] = repr(exc)
        return []


def _flat_bend_adjacency(bends):
    """Bends sharing a flat panel: the segment joining their hinge midpoints crosses
    no other bend line."""
    def seg(b):
        return ((float(b.get("hinge_start_x_in", b.get("start_x_in", 0.0))),
                 float(b.get("hinge_start_y_in", b.get("start_y_in", 0.0)))),
                (float(b.get("hinge_end_x_in", b.get("end_x_in", 0.0))),
                 float(b.get("hinge_end_y_in", b.get("end_y_in", 0.0)))))

    def mid(b):
        (ax, ay), (bx, by) = seg(b)
        return ((ax + bx) / 2.0, (ay + by) / 2.0)

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def crosses(p, q, s):
        a, b = s
        d1, d2 = cross(p, q, a), cross(p, q, b)
        d3, d4 = cross(a, b, p), cross(a, b, q)
        return d1 * d2 < 0 and d3 * d4 < 0

    ids = [b.get("id") for b in bends]
    adj = {i: set() for i in ids}
    for i, a in enumerate(bends):
        for j in range(i + 1, len(bends)):
            p, q = mid(a), mid(bends[j])
            if not any(crosses(p, q, seg(c)) for k, c in enumerate(bends) if k not in (i, j)):
                adj[ids[i]].add(ids[j])
                adj[ids[j]].add(ids[i])
    return adj


def _graph_bend_adjacency(graph):
    """Bends sharing a flat panel, from the exact v5 panel graph."""
    by_panel = {}
    for e in graph.get("bendEdges") or []:
        bid = int(e["sourceBendId"]) if str(e["sourceBendId"]).isdigit() else e["sourceBendId"]
        for pid in (e["parentPanelId"], e["childPanelId"]):
            by_panel.setdefault(pid, set()).add(bid)
    adj = {}
    for group in by_panel.values():
        for a in group:
            adj.setdefault(a, set()).update(group - {a})
    return adj


def _topological_bend_skins(bends, skins, same_length, max_steps=20000, flat_adj=None):
    """Match flat bends to folded bend cylinders by adjacency graph + length. Returns
    {bendId: skin} only for bends whose skin is identical in every consistent match."""
    if not skins or len(skins) != len(bends) or len(bends) > 16:
        return {}
    if any("adjacent" not in s for s in skins):
        return {}
    if not all("hinge_start_x_in" in b or "start_x_in" in b for b in bends):
        return {}
    ids = [b.get("id") for b in bends]
    flat = _flat_bend_adjacency(bends) if flat_adj is None else {i: set(flat_adj.get(i, ())) for i in ids}
    lengths = {b.get("id"): float(b.get("length_in") or 0.0) for b in bends}
    fold_adj = [set(s["adjacent"]) for s in skins]
    order = sorted(ids, key=lambda i: -len(flat[i]))
    agreed = {}
    steps = [0]
    found = [0]

    def search(k, assign, used):
        steps[0] += 1
        if steps[0] > max_steps:
            raise OverflowError
        if k == len(order):
            found[0] += 1
            for bid, si in assign.items():
                agreed.setdefault(bid, set()).add(skins[si]["skin"])
            return
        bid = order[k]
        for si, s in enumerate(skins):
            if si in used or not same_length(lengths[bid], s["length_in"]):
                continue
            if len(fold_adj[si]) != len(flat[bid]):
                continue
            if any((other in flat[bid]) != (osi in fold_adj[si]) for other, osi in assign.items()):
                continue
            assign[bid] = si
            used.add(si)
            search(k + 1, assign, used)
            del assign[bid]
            used.discard(si)

    try:
        search(0, {}, set())
    except OverflowError:
        return {}
    _SKIN_DIAG["topologyMatches"] = found[0]
    return {bid: next(iter(v)) for bid, v in agreed.items() if len(v) == 1}


def _flat_top_normal_z(flat_pattern):
    """Z of the flat pattern top-face normal. Outlines are exported as world X/Y,
    so a top face pointing -Z means the exported layout is seen from below."""
    try:
        face, source = _get_flat_pattern_profile_face(flat_pattern)
        ok, normal = face.evaluator.getNormalAtPoint(face.pointOnFace)
        if not ok:
            return None
        z = float(normal.z) * (-1.0 if source == "bottomFace" else 1.0)
        return round(z, 6)
    except Exception:
        return None


def _flat_plus_z_anchor(flat_pattern):
    """Direct-direction anchor: the flat pattern face that points world +Z (the
    planner's UP side), as {"normal", "point", "source"} in inches. It only labels
    the folded skins when the stationary panel stayed in place (the folded face is
    coplanar); otherwise _anchor_top_label reports anchor-face-not-found and the
    exporter falls back to outline chirality."""
    try:
        face, source = _get_flat_pattern_profile_face(flat_pattern)
        p = face.pointOnFace
        ok, normal = face.evaluator.getNormalAtPoint(p)
        if not ok:
            return None
        n = (float(normal.x), float(normal.y), float(normal.z))
        if source == "bottomFace":
            n = (-n[0], -n[1], -n[2])
        point = (cm_to_inches(p.x), cm_to_inches(p.y), cm_to_inches(p.z))
        if n[2] < 0:
            # The opposite skin points +Z; it lies one thickness below this face.
            bounds = flat_pattern.bodies.item(0).boundingBox
            thickness = cm_to_inches(abs(float(bounds.maxPoint.z - bounds.minPoint.z)))
            point = (point[0] + n[0] * thickness, point[1] + n[1] * thickness, point[2] + n[2] * thickness)
            n = (-n[0], -n[1], -n[2])
        return {"normal": _fb_unit(n), "point": point, "source": "flatPattern.%s" % source}
    except Exception:
        return None


def _flip_bend_directions(bends):
    """UP/DOWN are relative to the flat top face; map them to the exported +Z."""
    swap = {"UP": "DOWN", "DOWN": "UP"}
    for b in bends:
        for key in ("direction", "flatPatternDirection"):
            value = str(b.get(key, "UP")).upper()
            b[key] = swap.get(value, value)
        b["directionFrame"] = "plannerPlusZ"
    return bends


def _apply_folded_skin_directions(bends, skins, flat_adj=None):
    """Flat-pattern getBendInfo can report the same direction for bends that fold to
    opposite sides. The skin holding each bend's inner cylinder is the geometric
    truth; the skin agreeing with most reported root directions is TOP. Only roots
    whose length matches unambiguously (all same-length bends on one skin) change;
    children keep the parent-relative rule."""
    if not skins or not bends:
        return bends

    def same_length(a, b):
        return a > 0 and abs(a - b) <= max(0.03, a * 0.03)

    # Per-bend skin, two independent checks: (1) topology - flat bend-line adjacency
    # matched to folded bend adjacency (every consistent mapping must agree);
    # (2) length - only when every same-length bend sits on one skin. If both give a
    # skin and they disagree, the bend keeps Fusion's reported direction.
    topo_skin = _topological_bend_skins(bends, skins, same_length, flat_adj=flat_adj)
    _SKIN_DIAG["topologySkins"] = {str(k): v for k, v in topo_skin.items()}
    bend_skin = {}
    done = set()
    for b in bends:
        length = float(b.get("length_in") or 0.0)
        if b.get("id") in done or length <= 0:
            continue
        group = [x for x in bends if same_length(length, float(x.get("length_in") or 0.0))]
        done.update(x.get("id") for x in group)
        found = [s for s in skins if same_length(length, s["length_in"])]
        if not found:
            continue
        # Equal-length bends on different skins are ambiguous (e.g. symmetric hat
        # profiles); pairing them by timeline order flipped one side into a Z shape.
        if len({s["skin"] for s in found}) == 1:
            for x in group:
                bend_skin[x.get("id")] = found[0]["skin"]
    conflicts = []
    for bid, s in topo_skin.items():
        if bid in bend_skin and bend_skin[bid] != s:
            conflicts.append(bid)
            del bend_skin[bid]
        elif bid not in bend_skin:
            bend_skin[bid] = s
    _SKIN_DIAG["skinConflicts"] = conflicts
    # The bijective cylinder association (lengths per span + panel areas) is
    # more specific than the length/topology rules above; it wins when present.
    associated = {b.get("id"): b["foldedSkin"] for b in bends if b.get("foldedSkin") in (0, 1)}
    if associated:
        bend_skin.update(associated)
    _SKIN_DIAG["associatedSkins"] = {str(k): v for k, v in associated.items()}

    def skin_for_bend(b):
        return bend_skin.get(b.get("id"))

    # The skin is a global sheet side, so every bend with a known skin votes.
    roots = bends if associated else [b for b in bends if int(b.get("chainDepth", 0) or 0) == 0]
    votes = {}
    for b in roots:
        s = skin_for_bend(b)
        if s is None:
            continue
        up = str(b.get("flatPatternDirection", b.get("direction", "UP"))).upper() != "DOWN"
        top_if = s if up else 1 - s
        votes[top_if] = votes.get(top_if, 0) + 1
    if not votes:
        return bends
    top = max(votes, key=lambda k: votes[k])
    by_id = {b.get("id"): b for b in bends}
    for b in bends:
        s = skin_for_bend(b)
        if s is None:
            continue
        measured = "UP" if s == top else "DOWN"
        if measured != str(b.get("direction", "UP")).upper():
            b["reportedDirection"] = b.get("direction", "UP")
            b["flatPatternDirection"] = measured
            b["direction"] = measured
            b["directionSource"] = "foldedSkin"

    for b in bends:
        if int(b.get("chainDepth", 0) or 0) > 0 and skin_for_bend(b) is None:
            b["direction"] = str(b.get("flatPatternDirection", b.get("direction", "UP"))).upper()
    return bends


_FEATURE_ORDER_CACHE = {}


def _feature_order_by_face_token(sm_body):
    """Timeline order of the sheet-metal feature that created each face."""
    try:
        cache_key = sm_body.entityToken
    except Exception:
        cache_key = None
    if cache_key in _FEATURE_ORDER_CACHE:
        return _FEATURE_ORDER_CACHE[cache_key]
    order = {}
    try:
        features = sm_body.parentComponent.features
        collections = []
        for name in ("flangeFeatures", "bendFeatures", "contourFlangeFeatures", "hemFeatures"):
            coll = getattr(features, name, None)
            if coll is not None:
                collections.append(coll)
        for coll in collections:
            for i in range(coll.count):
                feat = coll.item(i)
                try:
                    rank = feat.timelineObject.index
                except Exception:
                    rank = 10 ** 5 + i
                try:
                    for face in feat.faces:
                        try:
                            order.setdefault(face.entityToken, rank)
                        except Exception:
                            pass
                except Exception:
                    pass
    except Exception:
        pass
    _FEATURE_ORDER_CACHE[cache_key] = order
    return order


def _apply_folded_cylinder_angles(bends, sm_body):
    """Flat-pattern getBendInfo can report 90 for every line; the folded body is the
    geometric truth. Each cylinder is assigned to at most one bend (see
    _associate_folded_measurements); the measurements are kept for the later
    panel-area association once the flat graph exists."""
    _FEATURE_ORDER_CACHE.clear()
    _FOLDED_MEASUREMENTS[:] = _folded_cylinder_bend_measurements(sm_body)
    return _associate_folded_measurements(bends, _FOLDED_MEASUREMENTS)


_FOLDED_MEASUREMENTS = []


def _same_length(a, b):
    return a > 0 and abs(a - b) <= max(0.03, a * 0.03)


def _bend_panel_areas(graph):
    """{sourceBendId: [parentArea, childArea]} from the flat graph. A split hinge (n
    relations) gives a list of per-span pairs instead: each folded span cylinder is
    matched against its best span."""
    def loop_area(loop):
        return abs(sum(p["x_in"] * q["y_in"] - q["x_in"] * p["y_in"]
                       for p, q in zip(loop, loop[1:] + loop[:1]))) / 2.0
    areas = {}
    for panel in (graph or {}).get("panels", []):
        area = loop_area(panel.get("outerLoop") or [])
        area -= sum(loop_area(h) for h in panel.get("holeLoops") or [])
        areas[panel.get("panelId")] = area
    pairs = {}
    for edge in (graph or {}).get("bendEdges", []):
        key = str(edge.get("sourceBendId"))
        pairs.setdefault(key, []).append(
            sorted([areas.get(edge.get("parentPanelId"), 0.0), areas.get(edge.get("childPanelId"), 0.0)]))
    result = {}
    for key, spans in pairs.items():
        spans = [p for p in spans if min(p) > 0]
        if spans:
            result[key] = spans[0] if len(spans) == 1 else {"spans": spans}
    return result


def _bend_relation_counts(graph):
    """{sourceBendId: physical relation count} from the flat graph."""
    counts = {}
    for edge in (graph or {}).get("bendEdges", []):
        key = str(edge.get("sourceBendId"))
        counts[key] = counts.get(key, 0) + 1
    return counts


def _associate_folded_measurements(bends, measurements, panel_areas=None, relation_counts=None):
    """Bijective bend<->cylinder association. Length is only a filter; with flat panel
    areas the adjacent planar faces of each cylinder decide. If equally good matchings
    give a bend different angles, it is reported ambiguous instead of guessed.
    A bend split into n coaxial spans (equal material) is matched per span: its
    length is the material sum, each folded cylinder is one span."""
    keys = [str(b.get("id")) for b in bends]
    lengths = [float(b.get("length_in") or 0.0) for b in bends]
    spans = [max(1, int((relation_counts or {}).get(keys[i], 1))) for i in range(len(bends))]
    lengths = [lengths[i] / spans[i] for i in range(len(bends))]
    candidates = [[j for j, m in enumerate(measurements) if _same_length(lengths[i], m["length_in"])]
                  for i in range(len(bends))]

    def cost(i, j):
        m = measurements[j]
        c = abs(m["length_in"] - lengths[i]) / max(lengths[i], 1e-9)
        flat = (panel_areas or {}).get(keys[i])
        folded = m.get("adjacentAreas_in2") or []
        if flat and len(folded) == 2 and min(folded) > 0:
            options = flat["spans"] if isinstance(flat, dict) else [flat]
            c += min(sum(abs(math.log(f / g)) for f, g in zip(o, folded)) for o in options)
        return c

    solutions = []
    matchable = [i for i in range(len(bends)) if candidates[i]]
    if math.prod(len(candidates[i]) + 1 for i in matchable) <= 200000:
        def search(k, used, acc, picks):
            if k == len(matchable):
                solutions.append((acc, dict(picks)))
                return
            i = matchable[k]
            for j in candidates[i]:
                if j not in used:
                    picks[i] = j
                    search(k + 1, used | {j}, acc + cost(i, j), picks)
                    del picks[i]
            # A cylinder serves one bend only, so a bend may stay unmatched.
            search(k + 1, used, acc + 100.0, picks)
        search(0, frozenset(), 0.0, {})

    def skin_of(j):
        m = measurements[j]
        return m.get("skin", _FACE_SKIN.get(m.get("token")))

    chosen, ambiguous, skin_ambiguous = {}, set(), set()
    if solutions:
        best = min(s[0] for s in solutions)
        tied = [p for c, p in solutions if c <= best + 0.05]
        for i in matchable:
            angles = {round(measurements[p[i]]["angle_deg"], 1) if i in p else None for p in tied}
            if len(angles) > 1:
                ambiguous.add(i)
            elif i in tied[0]:
                chosen[i] = tied[0][i]
                # Equal angles but different sheet sides: the side is not known.
                if len({skin_of(p[i]) for p in tied if i in p}) > 1:
                    skin_ambiguous.add(i)
    else:
        ambiguous.update(i for i in matchable
                         if len({round(measurements[j]["angle_deg"], 1) for j in candidates[i]}) > 1)

    result = []
    for i, bend in enumerate(bends):
        merged = dict(bend)
        original = merged.get("flatPatternAngle_deg", merged.get("angle_deg"))
        merged.pop("foldedAmbiguity", None)
        merged["foldedAngleCandidates_deg"] = sorted({round(measurements[j]["angle_deg"], 1) for j in candidates[i]})
        if i in chosen and 1.0 <= measurements[chosen[i]]["angle_deg"] <= 179.0:
            m = measurements[chosen[i]]
            angle = round(m["angle_deg"], 1)
            if original is not None and abs(float(original) - angle) > 0.5:
                merged["flatPatternAngle_deg"] = original
            else:
                merged.pop("flatPatternAngle_deg", None)
            merged["angle_deg"] = angle
            merged["angleSource"] = "foldedCylinder(panelAreas)" if panel_areas and keys[i] in panel_areas \
                else "foldedCylinder"
            # Skin of the associated inner cylinder: which sheet side it folds to.
            skin = None if i in skin_ambiguous else skin_of(chosen[i])
            if skin is None:
                merged.pop("foldedSkin", None)
            else:
                merged["foldedSkin"] = skin
            if m["radius_in"] > 0:
                reported = merged.get("flatPatternRadius_in", merged.get("radius_in"))
                if reported is not None and abs(float(reported) - m["radius_in"]) > 1.0e-4:
                    merged["flatPatternRadius_in"] = reported
                merged["radius_in"] = round(m["radius_in"], 4)
                merged["radiusSource"] = "foldedCylinder"
        else:
            if original is not None:
                merged["angle_deg"] = original
                merged.pop("flatPatternAngle_deg", None)
            if i in ambiguous:
                merged["angleSource"] = "flatPattern(ambiguousFolded)"
                merged["foldedAmbiguity"] = "Several folded bends match this bend line with different angles."
            else:
                merged["angleSource"] = "flatPattern"
            merged.setdefault("radiusSource", "flatPattern")
        result.append(merged)
    return result


# --------------------------------------------------------------------------- #
#  Folded-body bend geometry (pure functions; Fusion adapter: _folded_body_faces)
#
#  The flat pattern and the folded body come from the same design, so each flat
#  bend relation's angle and side are read from the folded body itself:
#    faces     {id: {"type": "plane", "normal", "centroid", "area", "outline"}
#                    {"type": "cylinder", "axis", "origin", "radius", "axialMin", "axialMax"}}
#    neighbors {id: set(ids)}            (inches; plane normals point out of the material)
#  Inner (concave) bend cylinders and their tangent planes give the sheet side each
#  bend folds toward; comparing a flat panel outline with its folded face (direct vs
#  mirrored) tells which sheet side faces planner +Z. No Fusion bend-info is used.
# --------------------------------------------------------------------------- #

def _fb_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _fb_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _fb_cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _fb_unit(a):
    n = math.sqrt(_fb_dot(a, a))
    return (a[0] / n, a[1] / n, a[2] / n) if n > 0 else a


def _fb_axis_offset(a, b):
    """Distance from b's axis origin to a's axis line, if the axes are parallel."""
    if abs(_fb_dot(a["axis"], b["axis"])) < 0.999:
        return None
    d = _fb_sub(b["origin"], a["origin"])
    t = _fb_dot(d, a["axis"])
    return math.sqrt(max(0.0, _fb_dot(d, d) - t * t))


def _fb_axial_range(ref, cyl):
    shift = _fb_dot(_fb_sub(cyl["origin"], ref["origin"]), ref["axis"])
    sign = 1.0 if _fb_dot(cyl["axis"], ref["axis"]) > 0 else -1.0
    lo, hi = shift + sign * cyl["axialMin"], shift + sign * cyl["axialMax"]
    return min(lo, hi), max(lo, hi)


def _folded_bend_spans(faces, neighbors, thickness_in):
    """Bend cylinders paired inner/outer: [{inner, outer, radius, turn_deg, innerPlanes,
    outerPlanes, mid, axis}]. Hole and relief walls have no coaxial partner one
    thickness away with two tangent planes, so they drop out."""
    t = float(thickness_in)
    tol = max(1.0e-3, 0.02 * t)
    cyls = []
    for fid, f in faces.items():
        if f.get("type") != "cylinder":
            continue
        tangent = [n for n in neighbors.get(fid, ()) if faces.get(n, {}).get("type") == "plane"
                   and abs(_fb_dot(faces[n]["normal"], f["axis"])) < 0.02
                   # tangent, not a radial relief/notch wall that contains the axis
                   and abs(abs(_fb_dot(faces[n]["normal"], _fb_sub(faces[n]["centroid"], f["origin"])))
                           - f["radius"]) < max(2.0e-3, 0.1 * f["radius"])]
        if len(tangent) < 2:
            continue
        a, b = min(((p, q) for i, p in enumerate(tangent) for q in tangent[i + 1:]),
                   key=lambda pq: _fb_dot(faces[pq[0]]["normal"], faces[pq[1]]["normal"]))
        turn = math.degrees(math.acos(max(-1.0, min(1.0, _fb_dot(faces[a]["normal"], faces[b]["normal"])))))
        if turn < 0.5:
            continue
        # A flange split by notches/holes touches one cylinder with several coplanar faces.
        arms = [[a], [b]]
        for n in tangent:
            if n in (a, b):
                continue
            da, db = _fb_dot(faces[n]["normal"], faces[a]["normal"]), _fb_dot(faces[n]["normal"], faces[b]["normal"])
            if max(da, db) > 0.999:
                arms[0 if da >= db else 1].append(n)
        cyls.append(dict(f, id=fid, turn_deg=turn, planes=arms[0] + arms[1], arms=arms))
    spans, used = [], set()
    # Reserve sheet-thickness pairs before the tolerance fallback. Short relief
    # cylinders on the same axis can otherwise take the real outer skin.
    for radial_tolerance in (tol, max(0.25 * t, 2 * tol)):
        for c in sorted(cyls, key=lambda c: c["radius"]):
            if c["id"] in used:
                continue
            best, overlap_best = None, 0.0
            lo, hi = c["axialMin"], c["axialMax"]
            for o in cyls:
                if o["id"] in used or o["id"] == c["id"] or abs(o["radius"] - c["radius"] - t) > radial_tolerance:
                    continue
                off = _fb_axis_offset(c, o)
                if off is None or off > tol or abs(o["turn_deg"] - c["turn_deg"]) > 1.0:
                    continue
                olo, ohi = _fb_axial_range(c, o)
                overlap = min(hi, ohi) - max(lo, olo)
                if overlap > overlap_best:
                    best, overlap_best = o, overlap
            if best is None:
                continue
            used.update((c["id"], best["id"]))
            mid_t = (lo + hi) / 2.0
            mid = tuple(c["origin"][k] + c["axis"][k] * mid_t for k in range(3))
            spans.append({"inner": c["id"], "outer": best["id"], "radius_in": c["radius"],
                          "turn_deg": c["turn_deg"], "length_in": hi - lo, "axis": c["axis"], "mid": mid,
                          "innerPlanes": list(c["planes"]), "outerPlanes": list(best["planes"]),
                          "innerArms": [list(x) for x in c["arms"]],
                          "thicknessMatched": abs(best["radius"] - c["radius"] - t) <= tol})
    return spans


def _folded_panels_and_sides(faces, spans, thickness_in):
    """Group planar faces into physical panels (the two faces one thickness apart)
    and 2-colour them into sheet sides. Returns (panel_of_plane, side_of_plane) or None."""
    t = float(thickness_in)
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    edges = []  # (a, b, parity): parity 1 = opposite sides
    for s in spans:
        for p in s["innerPlanes"]:
            # Opposite face of the same physical piece: one thickness away, nearest in-plane.
            np_ = faces[p]["normal"]
            best_q, best_d = None, None
            for q in set(s["outerPlanes"]):
                d = _fb_sub(faces[q]["centroid"], faces[p]["centroid"])
                gap = abs(_fb_dot(d, np_))
                if _fb_dot(np_, faces[q]["normal"]) < -0.99 and abs(gap - t) < max(0.2 * t, 1.0e-3):
                    lateral = math.sqrt(max(0.0, _fb_dot(d, d) - gap * gap))
                    if best_d is None or lateral < best_d:
                        best_q, best_d = q, lateral
            if best_q is not None:
                parent[find(p)] = find(best_q)
                edges.append((p, best_q, 1))
        for group in (s["innerPlanes"], s["outerPlanes"]):
            edges.extend((group[0], other, 0) for other in group[1:])
    side = {}
    adj = {}
    for a, b, par in edges:
        adj.setdefault(a, []).append((b, par))
        adj.setdefault(b, []).append((a, par))
    components = 0
    for start in adj:
        if start in side:
            continue
        components += 1
        side[start] = 0
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt, par in adj[cur]:
                want = side[cur] ^ par
                if nxt not in side:
                    side[nxt] = want
                    stack.append(nxt)
                elif side[nxt] != want:
                    return None
    # Sides must be global: one connected constraint graph.
    if components != 1:
        return None
    return {p: find(p) for p in side}, side


def _fb_loop_area(loop):
    return abs(sum(p["x_in"] * q["y_in"] - q["x_in"] * p["y_in"]
                   for p, q in zip(loop, loop[1:] + loop[:1]))) / 2.0


def _fb_densify(polylines, step):
    out = []
    for line in polylines:
        for a, b in zip(line, line[1:]):
            d = math.hypot(b[0] - a[0], b[1] - a[1])
            n = max(1, int(d / step))
            out.extend((a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n))
    return out


def _fb_resample(points, limit=220):
    if len(points) <= limit:
        return points
    stride = len(points) / float(limit)
    return [points[int(i * stride)] for i in range(limit)]


def _fb_chamfer(a, b):
    def one(src, dst):
        return sum(min((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 for q in dst) ** 0.5 for p in src) / len(src)
    return (one(a, b) + one(b, a)) / 2.0


def _fb_principal_angle(points):
    cx = sum(p[0] for p in points) / len(points)
    cy = sum(p[1] for p in points) / len(points)
    sxx = sum((p[0] - cx) ** 2 for p in points)
    syy = sum((p[1] - cy) ** 2 for p in points)
    sxy = sum((p[0] - cx) * (p[1] - cy) for p in points)
    return (cx, cy), 0.5 * math.atan2(2.0 * sxy, sxx - syy)


def _fb_point_tree(points):
    """Split densely sampled contours across their widest coordinate."""
    if len(points) <= 12:
        return None, points
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    axis = 0 if max(xs) - min(xs) > max(ys) - min(ys) else 1
    ordered = sorted(points, key=lambda p: p[axis])
    middle = len(ordered) // 2
    return axis, ordered[middle][axis], _fb_point_tree(ordered[:middle]), _fb_point_tree(ordered[middle:])


class _FbGrid:
    """Nearest-point lookup over a dense 2D point set."""

    def __init__(self, points, cell=0.25):
        self.cell, self.grid, self.rings = cell, {}, {}
        for q in points:
            self.grid.setdefault((int(math.floor(q[0] / cell)), int(math.floor(q[1] / cell))), []).append(q)
        # Some flattened splines concentrate hundreds of points inside one cell.
        self.tree = None
        if any(len(group) >= 32 for group in self.grid.values()):
            self.tree = _fb_point_tree([q for group in self.grid.values() for q in group])
        self.previous = None

    def nearest(self, p):
        if self.tree is not None:
            result = self._unique_nearest(p)
            if result is not None:
                return result
        return self._nearest_in_rings(p)

    def _unique_nearest(self, p):
        x, y = p
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        previous = self.previous
        best = math.hypot(x - previous[0], y - previous[1]) if previous is not None else math.inf
        best_q, tied = None, False
        stack = [(self.tree, 0.0)]
        while stack:
            node, bound = stack.pop()
            if bound > best:
                continue
            if node[0] is None:
                for q in node[1]:
                    dx, dy = x - q[0], y - q[1]
                    if dx > best or dx < -best or dy > best or dy < -best:
                        continue
                    d = math.hypot(dx, dy)
                    if d < best or (best_q is None and d == best):
                        best, best_q, tied = d, q, False
                    elif d == best and q is not best_q:
                        tied = True
                continue
            axis, split, lower, upper = node
            delta = p[axis] - split
            near, far = (upper, lower) if delta >= 0.0 else (lower, upper)
            distance_to_far = abs(delta)
            if distance_to_far <= best:
                stack.append((far, max(bound, distance_to_far)))
            stack.append((near, bound))
        # Preserve the historical visit order on a tie, as well as its 400-ring
        # limit for queries far outside the contour.
        if tied or best_q is None or best >= 399 * self.cell:
            return None
        self.previous = best_q
        return best_q, best

    def _nearest_in_rings(self, p):
        x, y = p
        cell = self.cell
        cx, cy = math.floor(x / cell), math.floor(y / cell)
        edge = min(x - cx * cell, (cx + 1) * cell - x, y - cy * cell, (cy + 1) * cell - y)
        key = (cx, cy)
        best, best_q = math.inf, None
        for q in self.grid.get(key, ()):
            d = math.hypot(x - q[0], y - q[1])
            if best_q is None or d < best:
                best, best_q = d, q
        if best_q is not None and best <= edge:
            return best_q, best
        # Outlines query the same cells repeatedly during this fit. Remember
        # nearby rings in their original traversal order, including ties.
        rings = self.rings.get(key)
        if rings is None:
            rings = []
            self.rings[key] = rings
        for r in range(1, 401):
            if r <= len(rings):
                points = rings[r - 1]
            else:
                points = []
                for i in range(cx - r, cx + r + 1):
                    rows = range(cy - r, cy + r + 1) if i == cx - r or i == cx + r else (cy - r, cy + r)
                    for j in rows:
                        group = self.grid.get((i, j))
                        if group:
                            points.extend(group)
                if r <= 4:
                    rings.append(points)
            for q in points:
                d = math.hypot(x - q[0], y - q[1])
                if best_q is None or d < best:
                    best, best_q = d, q
            if best_q is not None and best <= r * cell + edge:
                break
        return best_q, (best if best_q is not None else 0.0)


def _fb_icp(points, grid, iterations=12):
    """Refine a 2D rigid pose of ``points`` onto ``grid`` (no mirror). Returns the
    moved points and the steps to apply the same motion to other points."""
    pts, steps = list(points), []
    for iteration in range(iterations):
        pairs = [(p, grid.nearest(p)[0]) for p in pts]
        pairs = [(p, q) for p, q in pairs if q is not None]
        if len(pairs) < 3:
            break
        n = float(len(pairs))
        px = sum(p[0] for p, _ in pairs) / n
        py = sum(p[1] for p, _ in pairs) / n
        qx = sum(q[0] for _, q in pairs) / n
        qy = sum(q[1] for _, q in pairs) / n
        sxy = sum((p[0] - px) * (q[1] - qy) - (p[1] - py) * (q[0] - qx) for p, q in pairs)
        sxx = sum((p[0] - px) * (q[0] - qx) + (p[1] - py) * (q[1] - qy) for p, q in pairs)
        steps.append((math.atan2(sxy, sxx), (px, py), (qx, qy)))
        updated = _fb_place(pts, *steps[-1])
        if updated == pts and all(math.copysign(1.0, x) == math.copysign(1.0, y)
                                  for old, new in zip(pts, updated) for x, y in zip(old, new) if x == 0.0):
            # The next nearest points and transform are identical. Replay all
            # remaining transforms later on the dense outline and hinge marks.
            steps.extend([steps[-1]] * (iterations - iteration - 1))
            break
        pts = updated
    return pts, steps


def _fb_dense_chamfer(a, a_grid, b, b_grid):
    """Symmetric mean distance from samples of each outline to the other's dense
    points. Sparse-to-sparse chamfer has a floor of about a quarter of the sample
    spacing, which hides small asymmetries on long panels."""
    one = lambda src, grid: sum(grid.nearest(p)[1] for p in src) / len(src)
    return (one(a, b_grid) + one(b, a_grid)) / 2.0


def _fb_coarse_score(flat, flat_grid, placed, cutoff):
    if cutoff is None:
        return _fb_dense_chamfer(flat, flat_grid, placed, _FbGrid(placed))
    # Both directional distances are nonnegative. A partially accumulated sum
    # can rule a pose out. Keep a rounding margin before pruning. Winning
    # scores use exactly the original per-point distances and builtin sums.
    count = max(len(flat), len(placed))
    limit = 2.0 * cutoff + 16.0 * count * math.ulp(max(1.0, cutoff))
    first = []
    partial = 0.0
    bound = limit * len(placed)
    for p in placed:
        value = flat_grid.nearest(p)[1]
        first.append(value)
        partial += value
        if partial > bound:
            return None
    first_mean = sum(first) / len(placed)
    placed_grid = _FbGrid(placed)
    second = []
    partial = 0.0
    bound = (limit - first_mean) * len(flat)
    for p in flat:
        value = placed_grid.nearest(p)[1]
        second.append(value)
        partial += value
        if partial > bound:
            return None
    return (sum(second) / len(flat) + first_mean) / 2.0


def _outline_chirality(flat_polylines, folded_polylines, flat_marks=None, folded_marks=None):
    """Best rigid fit of a folded face outline (seen from its outward normal) onto the
    flat panel outline (seen from +Z), without and with a mirror. Returns
    (direct_mean_in, mirrored_mean_in). With marker points (the panel's bend hinges)
    it also returns, per pose, the mean distance between the placed folded markers
    and the flat ones: a panel whose outline is mirror-symmetric is usually not
    symmetric once its bends are attached."""
    flat_dense = _fb_densify(flat_polylines, 0.05)
    fold_dense = _fb_densify(folded_polylines, 0.05)
    flat = _fb_resample(flat_dense)
    fold = _fb_resample(fold_dense)
    if len(flat) < 4 or len(fold) < 4:
        return None
    (fx, fy), fa = _fb_principal_angle(flat)
    flat_grid = _FbGrid(flat_dense)
    flat_sparse_grid = _FbGrid(flat)
    results, mark_results = [], []
    for mirror in (False, True):
        pts = [(p[0], -p[1]) if mirror else p for p in fold]
        (gx, gy), ga = _fb_principal_angle(pts)
        best = None
        # Principal-axis alignment gives a useful first bound. Resolve equal
        # scores by the original negative-to-positive angular order.
        for center, base in enumerate((fa - ga, fa - ga + math.pi)):
            for k in (0, -1, 1, -2, 2, -3, 3, -4, 4, -5, 5):
                ang = base + math.radians(2.0 * k)
                placed = _fb_place(pts, ang, (gx, gy), (fx, fy))
                score = _fb_coarse_score(flat, flat_sparse_grid, placed, best[0] if best else None)
                candidate = (score, center * 11 + k + 5, ang)
                if score is not None and (best is None or candidate[:2] < best[:2]):
                    best = candidate
        # Refine the coarse pose and score it against the dense outlines.
        moved, steps = _fb_icp(_fb_place(pts, best[2], (gx, gy), (fx, fy)), flat_grid)
        dense = _fb_place([(p[0], -p[1]) if mirror else p for p in fold_dense], best[2], (gx, gy), (fx, fy))
        for step in steps:
            dense = _fb_place(dense, *step)
        results.append(_fb_dense_chamfer(flat, flat_grid, moved, _FbGrid(dense)))
        if flat_marks and folded_marks:
            marks = _fb_place([(p[0], -p[1]) if mirror else p for p in folded_marks], best[2], (gx, gy), (fx, fy))
            for step in steps:
                marks = _fb_place(marks, *step)
            mark_results.append(_fb_chamfer(list(flat_marks), marks))
    if flat_marks and folded_marks:
        return tuple(results) + tuple(mark_results)
    return tuple(results)


def _fb_place(points, ang, src_c, dst_c):
    c, s = math.cos(ang), math.sin(ang)
    return [(dst_c[0] + c * (p[0] - src_c[0]) - s * (p[1] - src_c[1]),
             dst_c[1] + s * (p[0] - src_c[0]) + c * (p[1] - src_c[1])) for p in points]


# --- Direct bend direction measurement ------------------------------------- #
# Every bend has an inner (radius r) and an outer (r + t) cylinder. The planar
# faces tangent to one cylinder lie on one continuous sheet skin; the faces tangent
# to its partner lie on the other skin. Walking these tangencies labels every
# planar face with its skin. One anchor face whose flat-pattern side is known
# (the face lying on the flat pattern's top face plane) names the skins TOP and
# BOTTOM; a bend is UP (child folds toward flat +Z) iff its inner cylinder is on
# the TOP skin. No outline or symmetry argument is involved.

def _sheet_side_labels(spans):
    """Skin label (0/1) of every planar face tangent to a bend cylinder, relative
    to the first span's inner skin. None when the tangency graph is inconsistent
    or splits into several components (the skins could not be related)."""
    adj = {}

    def link(a, b, parity):
        adj.setdefault(a, []).append((b, parity))
        adj.setdefault(b, []).append((a, parity))

    for s in spans:
        inner, outer = list(s["innerPlanes"]), list(s["outerPlanes"])
        if not inner or not outer:
            continue
        for p in inner[1:]:
            link(inner[0], p, 0)
        for p in outer[1:]:
            link(outer[0], p, 0)
        link(inner[0], outer[0], 1)
    labels = {}
    for start in adj:
        if start in labels:
            continue
        if labels:
            return None
        labels[start] = 0
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt, par in adj[cur]:
                want = labels[cur] ^ par
                if nxt not in labels:
                    labels[nxt] = want
                    stack.append(nxt)
                elif labels[nxt] != want:
                    return None
    return labels or None


def _anchor_top_label(faces, labels, anchor, thickness_in):
    """Skin label of the flat pattern's top side, from ``anchor`` = {"normal",
    "point" (optional), "source"} in folded-body coordinates (inches).

    With a point (the flat top-face plane): the labelled face on that plane whose
    normal matches is TOP; a coplanar face facing the other way is the opposite
    skin. Confidence "clear". Without a point (normal only, e.g. flat body +Z): all
    labelled faces with that normal must share one label. Confidence "weak".
    Returns (label, confidence, detail) or (None, None, reason)."""
    if not anchor or not labels or not anchor.get("normal"):
        return None, None, "no-anchor"
    na = _fb_unit(tuple(float(v) for v in anchor["normal"]))
    t = float(thickness_in)
    point = anchor.get("point")
    votes = set()
    for fid, lab in labels.items():
        f = faces.get(fid) or {}
        if f.get("type") != "plane":
            continue
        d = _fb_dot(f["normal"], na)
        if abs(d) < 0.999:
            continue
        if point is not None:
            gap = _fb_dot(_fb_sub(f["centroid"], tuple(float(v) for v in point)), na)
            if abs(gap) > max(0.25 * t, 2.0e-3):
                continue
            votes.add(lab if d > 0 else 1 - lab)
        elif d > 0:
            votes.add(lab)
    if not votes and point is not None:
        # Fusion may place the flat pattern away from the folded body (offset along
        # the normal). Use the parallel labelled face nearest the anchor in-plane.
        pt = tuple(float(v) for v in point)
        best = None
        for fid, lab in labels.items():
            f = faces.get(fid) or {}
            if f.get("type") != "plane":
                continue
            d = _fb_dot(f["normal"], na)
            if abs(d) < 0.999:
                continue
            rel = _fb_sub(f["centroid"], pt)
            off = _fb_dot(rel, na)
            inplane = math.sqrt(max(0.0, _fb_dot(rel, rel) - off * off))
            if best is None or inplane < best[0] - 1e-6:
                best = (inplane, {lab if d > 0 else 1 - lab})
            elif abs(inplane - best[0]) <= 1e-6:
                best[1].add(lab if d > 0 else 1 - lab)
        if best and len(best[1]) == 1:
            return next(iter(best[1])), "offset", (anchor.get("source") or "anchor") + ".offsetPlane"
    if len(votes) != 1:
        return None, None, "anchor-face-not-found" if not votes else "anchor-ambiguous"
    return next(iter(votes)), ("clear" if point is not None else "weak"), anchor.get("source") or "anchor"


def _direct_span_directions(spans, labels, top_label):
    """UP/DOWN per span index: UP iff the inner cylinder lies on the TOP skin."""
    out = {}
    for i, s in enumerate(spans):
        lab = {labels.get(p) for p in s["innerPlanes"]} - {None}
        out[i] = None if len(lab) != 1 else ("UP" if next(iter(lab)) == top_label else "DOWN")
    return out


def _measured_radii_without_panel_mapping(graph, spans):
    """Recover radius alone when CAD merges coplanar panels, not bend directions.

    Require complete coverage by physical axial spans, matching lengths and
    turns, and one unambiguous radius. Never infer a mixed-radius assignment.
    """
    if not spans or any(not s.get("thicknessMatched") for s in spans):
        return {}
    radii = [s["radius_in"] for s in spans]
    if max(radii) - min(radii) > 0.0004:
        return {}
    edges = graph.get("bendEdges") or []
    physical = []
    for edge in edges:
        sid = str(edge["sourceBendId"])
        sweep = float(edge.get("signedSweepDegrees") or 0.0)
        # A reverse relation hanging from the same operation's moving panel
        # models a stationary relief leaf, not an additional physical cylinder.
        reverse_leaf = not any(e["parentPanelId"] == edge["childPanelId"] for e in edges) and any(
            str(e["sourceBendId"]) == sid and e["childPanelId"] == edge["parentPanelId"]
            and math.isclose(float(e.get("signedSweepDegrees") or 0), -sweep, abs_tol=0.1)
            and e.get("childSideSign") == -int(edge.get("childSideSign") or 0)
            for e in edges
        )
        if reverse_leaf:
            continue
        lengths = [math.hypot(float(b["x_in"]) - float(a["x_in"]), float(b["y_in"]) - float(a["y_in"]))
                   for a, b in edge.get("hingeSegments") or []]
        if not lengths or abs(sweep) < 0.5:
            return {}
        physical.extend((sid, length, abs(sweep)) for length in lengths)
    if len(physical) != len(spans) or {s[0] for s in physical} != {str(e["sourceBendId"]) for e in edges}:
        return {}
    candidates = [[i for i, s in enumerate(spans)
                   if abs(s["length_in"] - length) <= 0.004
                   and abs(s["turn_deg"] - turn) <= 0.5] for _, length, turn in physical]
    matched = {}
    def match(row, visited):
        for i in candidates[row]:
            if i in visited:
                continue
            visited.add(i)
            if i not in matched or match(matched[i], visited):
                matched[i] = row
                return True
        return False
    if not all(match(row, set()) for row in sorted(range(len(physical)), key=lambda j: len(candidates[j]))):
        return {}
    return {s[0]: sum(radii) / len(radii) for s in physical}


def _folded_body_bend_geometry(graph, faces, neighbors, thickness_in, k_factor=0.44, anchor=None):
    """Angle, radius and side of every flat bend, read from the folded body.

    Returns {"bends": {sourceBendId: {angle_deg, turn_deg, radius_in, direction,
    directDirection, chiralityDirection, directionMethod, conflict}}, "diag": {...},
    "warnings": [...]}; bends that cannot be resolved unambiguously are left out.
    direction is in the planner frame (UP folds the child toward flat +Z).

    The direction is measured directly from the inner cylinder's skin relative to
    ``anchor`` (see _anchor_top_label). Outline chirality is only a cross-check (or
    the fallback when there is no anchor); when both resolve and disagree the bend
    is marked as a conflict and keeps the direct value only for a clear anchor."""
    diag = {}
    with _timed("fb: spans+labels"):
        spans = _folded_bend_spans(faces, neighbors, thickness_in)
        diag["foldedSpans"] = len(spans)
        labels = _sheet_side_labels(spans) if spans else None
    with _timed("fb: anchor"):
        top_label, anchor_conf, anchor_detail = _anchor_top_label(faces, labels, anchor, thickness_in)
    # The skin labels give every bend's direction relative to the others; which skin
    # is TOP is one global bit. Fusion's flat pattern can be placed mirrored/offset
    # from the folded body (Battery Top Cover: anchor gave all-inverted directions),
    # so the bit comes from outline chirality when it decides, else from the anchor,
    # else it is arbitrary (chirality undecided => mirror-symmetric outline, where
    # both global choices fold the same part).
    direct_by_span = _direct_span_directions(spans, labels, 0 if top_label is None else top_label) if labels else {}
    diag["directAnchor"] = {"confidence": anchor_conf, "detail": anchor_detail}
    with _timed("fb: panels+sides"):
        sides = _folded_panels_and_sides(faces, spans, thickness_in) if spans else None
    if not sides:
        diag["reason"] = "no-consistent-sheet-sides"
        return {"bends": {}, "diag": diag}
    panel_of, side_of = sides
    span_links = {}
    for i, s in enumerate(spans):
        arms = s.get("innerArms") or [s["innerPlanes"][:1], s["innerPlanes"][1:2]]
        for pa in {panel_of.get(p) for p in arms[0]}:
            for pb in {panel_of.get(p) for p in arms[1]}:
                if pa is not None and pb is not None and pa != pb:
                    span_links.setdefault(frozenset((pa, pb)), []).append(i)
    fold_area = {}
    for p, pid in panel_of.items():
        fold_area.setdefault(pid, [0.0, 0.0])[side_of[p]] += faces[p]["area"]
    fold_equiv = {pid: (a[0] + a[1]) / 2.0 for pid, a in fold_area.items()}
    for key, idx in span_links.items():
        for i in idx:
            s = spans[i]
            strip = math.radians(s["turn_deg"]) * (s["radius_in"] + k_factor * thickness_in) * s["length_in"] / 2.0
            for pid in key:
                fold_equiv[pid] += strip

    flat_panels = {p["panelId"]: p for p in graph.get("panels") or []}
    flat_area = {pid: _fb_loop_area(p.get("outerLoop") or [])
                 - sum(_fb_loop_area(h) for h in p.get("holeLoops") or []) for pid, p in flat_panels.items()}
    relations = [(str(e["sourceBendId"]), e["parentPanelId"], e["childPanelId"])
                 for e in graph.get("bendEdges") or []]
    if not relations or len(fold_equiv) < len(flat_panels):
        diag["reason"] = "folded-graph-smaller-than-flat"
        radii = _measured_radii_without_panel_mapping(graph, spans)
        if radii:
            diag["validatedRadiusBends"] = sorted(radii)
        return {"bends": {}, "radii": radii, "diag": diag}
    root = graph.get("rootPanelId") or relations[0][1]
    order, seen = [], {root}
    while len(order) < len(relations):
        nxt = next((r for r in relations if r not in order and (r[1] in seen or r[2] in seen)), None)
        if nxt is None:
            break
        order.append(nxt)
        seen.update(nxt[1:])
    if len(order) != len(relations):
        diag["reason"] = "flat-graph-disconnected"
        return {"bends": {}, "diag": diag}

    def area_cost(fp, gp):
        a, b = flat_area.get(fp, 0.0), fold_equiv.get(gp, 0.0)
        return abs(math.log(a / b)) if a > 0 and b > 0 else 5.0

    solutions = []
    best = [float("inf")]
    budget = [200000]

    def search(k, pmap, used_panels, used_links, cost):
        budget[0] -= 1
        if budget[0] < 0 or cost > best[0] + 0.25:
            return
        if k == len(order):
            solutions.append((cost, dict(pmap), dict(used_links)))
            best[0] = min(best[0], cost)
            return
        sid, a, b = order[k]
        known, other = (a, b) if a in pmap else (b, a)
        if other in pmap:
            key = frozenset((pmap[a], pmap[b]))
            if key in span_links:
                search(k + 1, pmap, used_panels, dict(used_links, **{str(k): key}), cost)
            return
        for key in span_links:
            if pmap[known] not in key:
                continue
            (cand,) = key - {pmap[known]}
            if cand in used_panels:
                continue
            pmap[other] = cand
            search(k + 1, pmap, used_panels | {cand}, dict(used_links, **{str(k): key}),
                   cost + area_cost(other, cand))
            del pmap[other]

    with _timed("fb: match search"):
        for gp in fold_equiv:
            search(0, {root: gp}, frozenset([gp]), {}, area_cost(root, gp))
    if not solutions:
        diag["reason"] = "no-flat-to-folded-match"
        return {"bends": {}, "diag": diag}
    best_cost = min(s[0] for s in solutions)
    tied = [s for s in solutions if s[0] <= best_cost + 0.05]
    diag.update({"matchCost": round(best_cost, 4), "tiedMatches": len(tied)})

    def outline_2d(pid_fold, side):
        planes = [p for p, pid in panel_of.items() if pid == pid_fold and side_of[p] == side]
        if not planes:
            return None
        n = faces[planes[0]]["normal"]
        u = _fb_unit(_fb_cross(n, (0.0, 0.0, 1.0) if abs(n[2]) < 0.9 else (1.0, 0.0, 0.0)))
        v = _fb_cross(n, u)
        lines = []
        for p in planes:
            for line in faces[p].get("outline") or []:
                lines.append([(_fb_dot(q, u), _fb_dot(q, v)) for q in line])
        return lines, (u, v)

    fits = {}

    def resolve(sol):
        _, pmap, links = sol
        votes, total = [], 0.0
        for fp, gp in pmap.items():
            panel = flat_panels.get(fp) or {}
            flat_lines = [[(q["x_in"], q["y_in"]) for q in loop + loop[:1]]
                          for loop in [panel.get("outerLoop") or []] + list(panel.get("holeLoops") or []) if loop]
            folded = outline_2d(gp, 0)
            if not flat_lines or not folded:
                continue
            folded_lines, (u, v) = folded
            # Hinge markers: flat hinge midpoints vs bend axes projected into the face.
            flat_marks = [((e["hingeStart"]["x_in"] + e["hingeEnd"]["x_in"]) / 2.0,
                           (e["hingeStart"]["y_in"] + e["hingeEnd"]["y_in"]) / 2.0)
                          for e in graph.get("bendEdges") or [] if fp in (e.get("parentPanelId"), e.get("childPanelId"))
                          and e.get("hingeStart") and e.get("hingeEnd")]
            folded_marks = [(_fb_dot(spans[i]["mid"], u), _fb_dot(spans[i]["mid"], v))
                            for key in set(links.values()) if gp in key for i in span_links[key]]
            fkey = (fp, gp, tuple(sorted(folded_marks)))
            if fkey not in fits:
                fits[fkey] = _outline_chirality(flat_lines, folded_lines, flat_marks, folded_marks)
            fit = fits[fkey]
            if not fit:
                continue
            direct, mirrored = fit[:2]
            gap = mirrored - direct
            if abs(gap) > max(0.02, 0.2 * max(direct, mirrored)):
                votes.append({"panel": fp, "directIn": round(direct, 4), "mirroredIn": round(mirrored, 4)})
                total += gap
            elif len(fit) == 4 and abs(fit[3] - fit[2]) > max(0.25, 4.0 * min(fit[2], fit[3])):
                gap = fit[3] - fit[2]
                votes.append({"panel": fp, "hingeDirectIn": round(fit[2], 4), "hingeMirroredIn": round(fit[3], 4)})
                total += gap
        def vote_gap(v):
            return v["mirroredIn"] - v["directIn"] if "directIn" in v else v["hingeMirroredIn"] - v["hingeDirectIn"]

        if not votes or any(vote_gap(v) * total < 0 for v in votes):
            plus_z_side = None  # mirror-symmetric outlines: angles only
        else:
            plus_z_side = 0 if total > 0 else 1
        out = {}
        for k, (sid, a, b) in enumerate(order):
            for i in span_links[links[str(k)]]:
                s = spans[i]
                rec = out.setdefault(sid, {"turns": [], "radii": [], "sides": set(), "direct": set()})
                rec["turns"].append(s["turn_deg"])
                rec["radii"].append(s["radius_in"])
                rec["sides"].add(side_of[s["innerPlanes"][0]])
                rec["direct"].add(direct_by_span.get(i))
        result = {}
        for sid, rec in out.items():
            if len(rec["sides"]) != 1 or max(rec["turns"]) - min(rec["turns"]) > 0.5:
                continue
            turn = sum(rec["turns"]) / len(rec["turns"])
            result[sid] = {"turn_deg": round(turn, 2), "angle_deg": round(180.0 - turn, 2),
                           "radius_in": round(min(rec["radii"]), 4),
                           "direction": None if plus_z_side is None
                           else ("UP" if next(iter(rec["sides"])) == plus_z_side else "DOWN"),
                           "directDirection": next(iter(rec["direct"])) if len(rec["direct"]) == 1 else None}
        return result, votes

    with _timed("fb: chirality fit"):
        resolved = [resolve(s) for s in tied]
    # A tied match whose panels vote for opposite sheet sides pairs panels wrongly
    # (e.g. two mirror-image flanges swapped); keep the matches that decide a side.
    decided = [r for r in resolved if r[0] and all(x["direction"] is not None for x in r[0].values())]
    if decided and len(decided) < len(resolved):
        diag["discardedTiedMatches"] = len(resolved) - len(decided)
        resolved = decided
    diag["chiralityVotes"] = resolved[0][1]
    agreed, warnings = {}, []
    pending = {}
    for sid, rec in resolved[0][0].items():
        if not all(sid in r[0] and abs(r[0][sid]["angle_deg"] - rec["angle_deg"]) <= 0.5 for r in resolved):
            continue
        rec = dict(rec)
        if any(r[0][sid]["direction"] != rec["direction"] for r in resolved):
            rec["direction"] = None
        if any(r[0][sid]["directDirection"] != rec["directDirection"] for r in resolved):
            rec["directDirection"] = None
        pending[sid] = rec
    pairs = [(r["directDirection"], r["direction"]) for r in pending.values()
             if r["directDirection"] and r["direction"]]
    same = sum(1 for d, c in pairs if d == c)
    if pairs and same * 2 < len(pairs):
        flip_global, global_src = True, "chirality"
    elif pairs:
        flip_global, global_src = False, "chirality"
    elif anchor_conf == "clear":
        flip_global, global_src = False, "anchor-clear"
    else:
        # No trustworthy global side: never guess (a wrong bit mirrors a chiral part).
        flip_global, global_src = False, "undetermined"
        for rec in pending.values():
            rec["directDirection"] = None
    diag["directGlobalSide"] = {"source": global_src, "flipped": flip_global,
                                "agree": same, "compared": len(pairs)}
    anchor_conf = "clear" if pairs and same * 2 != len(pairs) else None
    for sid, rec in pending.items():
        if flip_global and rec["directDirection"]:
            rec["directDirection"] = "DOWN" if rec["directDirection"] == "UP" else "UP"
        direct, chiral = rec["directDirection"], rec.pop("direction")
        rec["chiralityDirection"] = chiral
        rec["conflict"] = bool(direct and chiral and direct != chiral)
        if rec["conflict"]:
            keep = anchor_conf == "clear"
            rec["direction"] = direct if keep else None
            rec["directionMethod"] = "conflict"
            warnings.append("B%s: direct measurement says %s but outline chirality says %s; %s" % (
                sid, direct, chiral, "kept the direct value (clear anchor)" if keep
                else "direction left undecided (anchor not clear)"))
        elif direct:
            rec["direction"] = direct
            rec["directionMethod"] = "direct+chirality" if chiral else "direct"
        else:
            rec["direction"] = chiral
            rec["directionMethod"] = "chirality" if chiral else None
        agreed[sid] = rec
    if any(rec["direction"] is None for rec in agreed.values()):
        diag["reason"] = "sheet-side-undetermined"
    diag["resolvedBends"] = sorted(agreed)
    diag["directionMethods"] = {sid: rec["directionMethod"] for sid, rec in agreed.items()}
    if warnings:
        diag["warnings"] = warnings
    return {"bends": agreed, "diag": diag, "warnings": warnings}


def _apply_folded_body_geometry(bends, geometry):
    """Overwrite angle/radius/direction of each bend resolved from the folded body."""
    resolved = (geometry or {}).get("bends") or {}
    for b in bends:
        rec = resolved.get(str(b.get("id")))
        if not rec:
            continue
        if abs(float(b.get("angle_deg") or 0.0) - rec["angle_deg"]) > 0.05:
            b.setdefault("flatPatternAngle_deg", b.get("angle_deg"))
        b["angle_deg"] = rec["angle_deg"]
        reported = b.get("radius_in")
        if reported is not None and abs(reported - rec["radius_in"]) > 1e-4:
            b.setdefault("flatPatternRadius_in", reported)
        b["radius_in"] = rec["radius_in"]
        b["radiusSource"] = "foldedCylinder"
        b["angleSource"] = "foldedBody"
        if rec.get("directionMethod"):
            b["directionMethod"] = rec["directionMethod"]
        if rec.get("conflict"):
            b["directionConflict"] = {"direct": rec.get("directDirection"),
                                      "chirality": rec.get("chiralityDirection")}
        if rec.get("direction") is None:
            if rec.get("conflict"):
                b["directionSource"] = "conflict"
            continue
        if str(b.get("direction", "")).upper() != rec["direction"]:
            b.setdefault("reportedDirection", b.get("direction"))
        b["direction"] = rec["direction"]
        b["flatPatternDirection"] = rec["direction"]
        # A conflict is never reported as proven: the planner still checks it.
        b["directionSource"] = "conflict" if rec.get("conflict") else "foldedBody"
        b["directionFrame"] = "plannerPlusZ"
    return bends


def _folded_body_faces(sm_body, face_snapshot=None):
    """Fusion adapter for _folded_body_bend_geometry: planes and cylinders of the
    folded body (inches) with edge adjacency and sampled face outlines."""
    faces, neighbors = {}, {}
    # entityToken is a slow API call: read it once per face, look neighbors up by tempId.
    if (face_snapshot and face_snapshot["body"] == sm_body
            and _body_revision_id(sm_body) == face_snapshot["revision"]):
        body_faces, tokens = face_snapshot["faces"], face_snapshot["tokens"]
        indices, geometry = face_snapshot["indices"], face_snapshot["geometry"]
    else:
        body_faces = list(sm_body.faces)
        tokens = [f.entityToken for f in body_faces]
        indices = _unique_face_indices(body_faces)
        geometry = None
    # BRepEdge is the same unoriented geometry on either owning face. Cache
    # only successful samples from this body snapshot, at the original tolerance.
    edge_outlines = {}
    edge_neighbors = {}
    for face_index, (face, token) in enumerate(zip(body_faces, tokens)):
        geom = geometry[face_index] if geometry is not None else face.geometry
        if geom.objectType == adsk.core.Plane.classType():
            ok, normal = face.evaluator.getNormalAtPoint(face.pointOnFace)
            if not ok:
                continue
            c = face.centroid
            outline = []
            for edge in face.edges:
                edge_id = getattr(edge, "tempId", None)
                cached = edge_outlines.get(edge_id)
                if cached is not None and cached[0] == edge:
                    samples = cached[1]
                else:
                    evaluator = edge.evaluator
                    ok, s, e = evaluator.getParameterExtents()
                    ok, pts = evaluator.getStrokes(s, e, 0.005) if ok else (False, [])
                    if not ok:
                        continue
                    samples = [(cm_to_inches(p.x), cm_to_inches(p.y), cm_to_inches(p.z)) for p in pts]
                    if edge_id is not None:
                        edge_outlines[edge_id] = (edge, samples)
                outline.append(samples)
            faces[token] = {"type": "plane", "normal": _fb_unit((normal.x, normal.y, normal.z)),
                            "centroid": (cm_to_inches(c.x), cm_to_inches(c.y), cm_to_inches(c.z)),
                            "area": face.area / (2.54 * 2.54), "outline": outline}
        elif geom.objectType == adsk.core.Cylinder.classType():
            cyl = adsk.core.Cylinder.cast(geom)
            direction = cyl.axis
            axis = _fb_unit((direction.x, direction.y, direction.z))
            o = cyl.origin
            proj = [_fb_dot((p.x - o.x, p.y - o.y, p.z - o.z), axis)
                    for p in (v.geometry for v in face.vertices)]
            if len(proj) < 2:
                continue
            faces[token] = {"type": "cylinder", "axis": axis,
                            "origin": (cm_to_inches(o.x), cm_to_inches(o.y), cm_to_inches(o.z)),
                            "radius": cm_to_inches(cyl.radius),
                            "axialMin": cm_to_inches(min(proj)), "axialMax": cm_to_inches(max(proj))}
        else:
            continue
        neighbors[token] = set()
        for edge in face.edges:
            edge_id = getattr(edge, "tempId", None)
            cached = edge_neighbors.get(edge_id)
            if cached is not None and cached[0] == edge:
                adjacent = cached[1]
            else:
                adjacent = []
                for other in edge.faces:
                    i = indices.get(getattr(other, "tempId", None))
                    adjacent.append(tokens[i] if i is not None else other.entityToken)
                if edge_id is not None:
                    edge_neighbors[edge_id] = (edge, adjacent)
            neighbors[token].update(other for other in adjacent if other != token)
    return faces, neighbors


def _extract_bends_from_cylindrical_pairs(sm_body, thickness_cm):
    bends = []
    cyl_faces = []

    try:
        for face in sm_body.faces:
            geom = face.geometry
            if geom.objectType == adsk.core.Cylinder.classType():
                cyl = adsk.core.Cylinder.cast(geom)
                cyl_faces.append((face, cyl.radius))

        if not cyl_faces or not thickness_cm:
            return bends, None

        tolerance_cm = thickness_cm * 0.20
        paired = set()
        bend_id = 1

        for i in range(len(cyl_faces)):
            if i in paired:
                continue
            for j in range(i + 1, len(cyl_faces)):
                if j in paired:
                    continue
                r1 = cyl_faces[i][1]
                r2 = cyl_faces[j][1]
                if abs(abs(r2 - r1) - thickness_cm) > tolerance_cm:
                    continue

                inner_idx = i if r1 < r2 else j
                inner_face = cyl_faces[inner_idx][0]
                inner_r = min(r1, r2)
                paired.add(i)
                paired.add(j)

                max_edge_len = 0.0
                for edge in inner_face.edges:
                    try:
                        ev = edge.evaluator
                        _, length = ev.getLengthAtParameter(
                            ev.getParameterAtPoint(edge.startVertex.geometry)[1],
                            ev.getParameterAtPoint(edge.endVertex.geometry)[1]
                        )
                        max_edge_len = max(max_edge_len, length)
                    except Exception:
                        pass

                angle_deg = 90.0
                try:
                    arc_edges = [edge for edge in inner_face.edges
                                 if edge.geometry.objectType == adsk.core.Arc3D.classType()]
                    if arc_edges:
                        arc_eval = arc_edges[0].evaluator
                        _, arc_len = arc_eval.getLengthAtParameter(
                            arc_eval.getParameterAtPoint(arc_edges[0].startVertex.geometry)[1],
                            arc_eval.getParameterAtPoint(arc_edges[0].endVertex.geometry)[1]
                        )
                        angle_deg = radians_to_degrees(arc_len / inner_r)
                except Exception:
                    pass

                bends.append({
                    "id": bend_id,
                    "angle_deg": round(angle_deg, 2),
                    "radius_in": round(cm_to_inches(inner_r), 4),
                    "length_in": round(cm_to_inches(max_edge_len), 4),
                    "distanceFromEdge_in": 0.0,
                    "direction": "UP"
                })
                bend_id += 1
                break
    except Exception:
        return [], None

    method = f"cylindricalPairs({len(cyl_faces)} faces, {len(bends)} bends)" if bends else None
    return bends, method


_FLAT_FIND_LOG = []


def _find_existing_flat_pattern(design, comp):
    """Return comp's flat pattern when Component.flatPattern hides it, else None."""
    def log(msg):
        _FLAT_FIND_LOG.append(msg)
        timing_step("flat find: " + msg, 0)

    previous = None
    try:
        previous = design.activeOccurrence
    except Exception:
        pass
    try:
        occurrences = design.rootComponent.allOccurrencesByComponent(comp)
        log("occurrences %d, active %s" % (occurrences.count, previous.name if previous else "root"))
        for i in range(occurrences.count):
            occurrences.item(i).activate()
            adsk.doEvents()
            flat = comp.flatPattern
            log("after activating %s: flat %s" % (occurrences.item(i).name, flat is not None))
            if flat is not None:
                return flat
        timeline = design.timeline
        for i in range(timeline.count):
            try:
                entity = timeline.item(i).entity
                if entity is not None and "FlatPattern" in entity.objectType:
                    log("timeline item %d %s" % (i, entity.objectType))
                    return entity
            except Exception:
                continue
        log("not found")
    except Exception as e:
        log("failed: %s" % (str(e).splitlines() or ["error"])[0])
    finally:
        try:
            if previous is not None:
                previous.activate()
            else:
                design.activateRootComponent()
        except Exception:
            pass
    return None


def regenerate_flat_pattern(design, comp, body):
    """Delete and recreate ``comp``'s flat pattern from the current folded body.

    Used only after the planner rejected the stored flat (shape mismatch). Fusion
    edits a component's flat pattern only while that component is active, so it
    is activated first and the previous activation restored afterwards. Each
    step is written to export.log. Returns (ok, reason).
    """
    def log(msg):
        timing_step("flat regen: " + msg, 0)

    previous = None
    try:
        previous = design.activeOccurrence
    except Exception:
        pass
    try:
        occurrences = design.rootComponent.allOccurrencesByComponent(comp)
        if comp == design.rootComponent or occurrences.count == 0:
            design.activateRootComponent()
            log("activated root component")
        else:
            occurrences.item(0).activate()
            log("activated occurrence %s" % occurrences.item(0).name)
        adsk.doEvents()

        flat = comp.flatPattern
        if flat is not None:
            deleted = flat.deleteMe()
            adsk.doEvents()
            still = comp.flatPattern is not None
            log("deleteMe returned %s, flat still present: %s" % (deleted, still))
            if still:
                return False, "Fusion did not delete the stored flat pattern."
        native = getattr(body, "nativeObject", None) or body
        planar = [f for f in native.faces
                  if f.geometry.surfaceType == adsk.core.SurfaceTypes.PlaneSurfaceType]
        stationary = max(planar, key=lambda f: f.area)
        comp.createFlatPattern(stationary)
        adsk.doEvents()
        log("flat pattern recreated")
        return True, ""
    except Exception as e:
        log("failed: %s" % (str(e).splitlines() or ["error"])[0])
        return False, (str(e).splitlines() or ["error"])[0]
    finally:
        try:
            if previous is not None:
                previous.activate()
            else:
                design.activateRootComponent()
            adsk.doEvents()
        except Exception:
            pass


def export_bend_data(design, options=None):
    """Extract sheet metal bend data from the active Fusion 360 design.

    ``options`` (from the export dialog) may contain ``candidate_body_key``
    (explicit body choice) and ``material_override`` (materials_db key).
    """
    options = options or {}
    face_snapshot = {}
    export_intersections = {}
    app = adsk.core.Application.get()
    with _timed("body candidates"):
        sm_candidates = _collect_sheet_metal_candidates(design)
    selected_candidates = _resolve_selected_sheet_metal_candidates(sm_candidates)
    selection_warning = None

    if len(sm_candidates) == 0:
        raise Exception("No sheet metal body found in the active design.\n"
                        "Make sure you have a Sheet Metal component.")

    selection_source = "candidate-list"
    candidate_pool = selected_candidates if selected_candidates else sm_candidates
    chosen_key = options.get("candidate_body_key")
    chosen = [c for c in sm_candidates if chosen_key and _body_key(c[0]) == chosen_key]

    if chosen:
        sm_body, sm_component, _ = chosen[0]
        selection_source = "dialog-selection"
    elif len(candidate_pool) == 1:
        sm_body, sm_component, _ = candidate_pool[0]
        selection_source = "active-selection" if selected_candidates else "single-candidate"
    elif len(sm_candidates) == 1:
        sm_body, sm_component, _ = sm_candidates[0]
        selection_source = "single-candidate"
    else:
        # Multiple sheet metal bodies — prefer narrowing to the active selection first.
        names = [c[2] for c in candidate_pool]
        choices_str = "\n".join(f"  {i+1}. {n}" for i, n in enumerate(names))
        prompt_prefix = ""
        if selected_candidates:
            prompt_prefix = (
                f"Using the current Fusion selection, found {len(selected_candidates)} matching "
                f"sheet metal bod{'y' if len(selected_candidates) == 1 else 'ies'}.\n\n"
            )
        ret_val, cancelled = _ui.inputBox(
            f"{prompt_prefix}Choose the body to export:\n{choices_str}\n\n"
            f"Enter number (1-{len(candidate_pool)}):",
            "Select Sheet Metal Body",
            "1"
        )
        if cancelled:
            raise ExportCancelled()
        try:
            idx = int(ret_val.strip()) - 1
            if idx < 0 or idx >= len(candidate_pool):
                raise ValueError()
        except ValueError:
            raise Exception(f"Invalid selection: '{ret_val}'. Expected 1-{len(candidate_pool)}.")
        sm_body, sm_component, _ = candidate_pool[idx]
        selection_source = "active-selection-list" if selected_candidates else "candidate-list"

    component_sheet_metal_bodies = _sheet_metal_bodies_in_component(sm_component)
    if len(component_sheet_metal_bodies) > 1:
        selected_label = _candidate_label(getattr(sm_component, "name", ""), getattr(sm_body, "name", ""))
        selection_warning = (
            "Warning: the selected body is inside a component that contains multiple sheet metal bodies.\n\n"
            "Fusion's flat pattern is component-level here, so the exporter cannot guarantee that the "
            "flat pattern belongs to the selected body.\n\n"
            f"Selected body: {selected_label}\n"
            f"Sheet metal bodies in component: {len(component_sheet_metal_bodies)}\n\n"
            "The exporter will continue using the selected body and the component flat pattern.\n"
            "Please verify the resulting .bend in Placement/Live. If it looks wrong, isolate/open the "
            "component that owns only that sheet metal body and export again."
        )
        _ui.messageBox(selection_warning, COMMAND_NAME)

    multiple_sheet_metal_bodies = len(sm_candidates) > 1
    thickness_cm, bend_radius_cm, thickness_method = _resolve_export_thickness(
        design, sm_component, sm_body, len(component_sheet_metal_bodies) == 1,
        not multiple_sheet_metal_bodies)
    thickness_in = cm_to_inches(thickness_cm)
    if not bend_radius_cm:
        # Bends without a per-bend radius (converted corners) use the active rule radius.
        try:
            rule = sm_component.activeSheetMetalRule
            if rule is not None:
                bend_radius_cm = _coerce_numeric_value(rule.bendRadius)
        except Exception:
            pass
    bend_radius_in = cm_to_inches(bend_radius_cm) if bend_radius_cm else thickness_in

    # Get material info
    material_name = "Unknown"
    try:
        mat = sm_body.material
        if mat:
            material_name = mat.name
    except Exception:
        pass
    if options.get("material_override"):
        material_name = options["material_override"]

    # Look up material properties
    db = load_materials_db()
    mat_props = lookup_material(material_name, db)
    rule_k_factor = None
    try:
        rule_k_factor = _rule_k_factor(getattr(design, "activeSheetMetalRule", None))
    except Exception:
        rule_k_factor = None
    if rule_k_factor is None:
        try:
            rules = design.sheetMetalRules
            if rules and _get_collection_count(rules) == 1:
                rule_k_factor = _rule_k_factor(rules.item(0))
        except Exception:
            rule_k_factor = None

    if mat_props:
        tensile_psi = mat_props["tensile_psi"]
        spring_back = mat_props["springBack_deg"]
        k_factor = mat_props["kFactor"]
    else:
        # Defaults for unknown material
        tensile_psi = 60000
        spring_back = 0.0
        k_factor = 0.44
    if rule_k_factor is not None and rule_k_factor > 0.0:
        k_factor = rule_k_factor
    try:
        sheet_metal_rule = _rule_record(_body_sheet_metal_rule(design, sm_component,
                                                               not multiple_sheet_metal_bodies))
    except Exception:
        sheet_metal_rule = None

    # Create flat pattern if not already created
    flat_timer = _timed("flat pattern read").__enter__()
    flat_pattern = None
    try:
        flat_pattern = sm_component.flatPattern
    except Exception:
        flat_pattern = None
    if flat_pattern is None:
        # Fusion requires a stationary face; use the largest planar face of the body.
        try:
            planar = [f for f in sm_body.faces
                      if f.geometry.surfaceType == adsk.core.SurfaceTypes.PlaneSurfaceType]
            stationary = max(planar, key=lambda f: f.area)
            flat_pattern = sm_component.createFlatPattern(stationary)
        except Exception as e:
            # Fusion can report flatPattern=None for a component that does have one
            # (component not active in an assembly). Find the existing one instead.
            _FLAT_FIND_LOG.clear()
            flat_pattern = None
            if "already exists" in str(e):
                candidates = [sm_component]
                for getter in (lambda: sm_body.parentComponent,
                               lambda: sm_body.nativeObject.parentComponent):
                    try:
                        c = getter()
                        if c is not None and all(c != x for x in candidates):
                            candidates.append(c)
                    except Exception:
                        pass
                for c in candidates:
                    try:
                        flat_pattern = c.flatPattern
                        _FLAT_FIND_LOG.append("%s.flatPattern %s" % (c.name, flat_pattern is not None))
                    except Exception as ce:
                        _FLAT_FIND_LOG.append("%s.flatPattern error %s" % (c.name, ce))
                    if flat_pattern is None:
                        flat_pattern = _find_existing_flat_pattern(design, c)
                    if flat_pattern is not None:
                        break
            if flat_pattern is None:
                raise Exception(f"Could not create flat pattern: {str(e)}\n"
                                "Delete the Flat Pattern in the browser, save, and export again.\n"
                                "Diagnostics: " + " | ".join(_FLAT_FIND_LOG))

    if flat_pattern is None:
        raise Exception("Flat pattern is null. Cannot extract bend data.")

    # Get flat pattern dimensions
    flat_width_in = 0
    flat_length_in = 0
    flat_body = bb = None
    try:
        flat_body, flat_body_source = _get_flat_pattern_body(flat_pattern)
        bb = flat_body.boundingBox
        flat_width_in = cm_to_inches(abs(bb.maxPoint.x - bb.minPoint.x))
        flat_length_in = cm_to_inches(abs(bb.maxPoint.y - bb.minPoint.y))
    except Exception:
        flat_body_source = "none"
        pass
    flat_timer.__exit__(None, None, None)

    # Extract bend information and choose the most complete result.
    bend_candidates = []
    feature_overrides = []

    extract_timer = _timed("bend extraction").__enter__()
    bends, bend_method = _extract_bends_from_features(sm_component, sm_body, bend_radius_in)
    if bends:
        bend_candidates.append((bends, bend_method))
        feature_overrides.extend(bends)

    bends, bend_method = _extract_flange_feature_overrides(sm_component, sm_body, bend_radius_in)
    if bends:
        bend_candidates.append((bends, bend_method))
        feature_overrides.extend(bends)

    # Method 1: Flat pattern bend lines (standard API) — only if Method 0 found nothing
    line_candidates = _extract_flat_pattern_line_candidates(flat_pattern, flat_body, bb)
    bends, bend_method = _extract_bends_from_flat_pattern(flat_pattern, bend_radius_in, thickness_in, line_candidates)
    if bends:
        bend_candidates.append((bends, bend_method))

    # Legacy inline cylindrical-pair logic kept disabled; helper-based extraction runs below.
    if False and len(bends) == 0:
        try:
            # Collect all cylindrical faces with their radii
            cyl_faces = []
            for face in sm_body.faces:
                geom = face.geometry
                if geom.objectType == adsk.core.Cylinder.classType():
                    cyl = adsk.core.Cylinder.cast(geom)
                    cyl_faces.append((face, cyl.radius))  # radius in cm

            # Find pairs where |R1 - R2| ≈ thickness (within 20% tolerance)
            tolerance_cm = thickness_cm * 0.20
            paired = set()

            for i in range(len(cyl_faces)):
                if i in paired:
                    continue
                for j in range(i + 1, len(cyl_faces)):
                    if j in paired:
                        continue
                    r1 = cyl_faces[i][1]
                    r2 = cyl_faces[j][1]
                    diff = abs(r2 - r1)
                    if abs(diff - thickness_cm) <= tolerance_cm:
                        # This is a bend! Use the inner (smaller) radius face
                        inner_idx = i if r1 < r2 else j
                        inner_face = cyl_faces[inner_idx][0]
                        inner_r = min(r1, r2)
                        paired.add(i)
                        paired.add(j)

                        # Get bend length from longest straight edge
                        max_edge_len = 0
                        for edge in inner_face.edges:
                            try:
                                ev = edge.evaluator
                                _, length = ev.getLengthAtParameter(
                                    ev.getParameterAtPoint(edge.startVertex.geometry)[1],
                                    ev.getParameterAtPoint(edge.endVertex.geometry)[1]
                                )
                                if length > max_edge_len:
                                    max_edge_len = length
                            except Exception:
                                pass

                        # Estimate angle from arc edges
                        angle_deg = 90.0
                        try:
                            arc_edges = [e for e in inner_face.edges
                                         if e.geometry.objectType == adsk.core.Arc3D.classType()]
                            if arc_edges:
                                arc_eval = arc_edges[0].evaluator
                                _, arc_len = arc_eval.getLengthAtParameter(
                                    arc_eval.getParameterAtPoint(arc_edges[0].startVertex.geometry)[1],
                                    arc_eval.getParameterAtPoint(arc_edges[0].endVertex.geometry)[1]
                                )
                                angle_deg = radians_to_degrees(arc_len / inner_r)
                        except Exception:
                            pass

                        bends.append({
                            "id": bend_id,
                            "angle_deg": round(angle_deg, 2),
                            "radius_in": round(cm_to_inches(inner_r), 4),
                            "length_in": round(cm_to_inches(max_edge_len), 4),
                            "distanceFromEdge_in": 0.0,
                            "direction": "UP"
                        })
                        bend_id += 1
                        break  # move to next i

            if len(bends) > 0:
                bend_method = f"cylindricalPairs({len(cyl_faces)} faces, {len(bends)} bends)"
        except Exception:
            pass

    extract_timer.__exit__(None, None, None)
    # Allow flat parts (0 bends) — just warn the user
    if not bend_candidates:
        bends, bend_method = _extract_bends_from_cylindrical_pairs(sm_body, thickness_cm)
        if bends:
            bend_candidates.append((bends, bend_method))

    if bend_candidates:
        flat_bends, flat_method = _candidate_by_method(bend_candidates, "flatPatternBendLines")
        if flat_bends:
            bends, bend_method = flat_bends, flat_method
        else:
            bends, bend_method = max(
                bend_candidates,
                key=lambda item: (_bend_score(item[0]), item[1] == "flatPatternBendLines")
            )
            if bend_method and bend_method.startswith("cylindricalPairs"):
                bends = _enrich_bends_with_flat_pattern_data(bends, flat_pattern, feature_overrides, line_candidates)
        if bend_method == "flatPatternBendLines":
            bends = _apply_feature_overrides_to_bends(bends, feature_overrides)
        with _timed("folded-body read"):
            bends = _apply_folded_cylinder_angles(bends, sm_body)
            folded_skins = _folded_bend_inner_skins(sm_body, thickness_cm, face_snapshot)
    else:
        folded_skins = None
        bends = []
        bend_method = "none"

    if len(bends) == 0:
        _ui.messageBox(
            "No bends detected in this part.\n"
            "The file will be exported as a flat cut (0 bends).\n\n"
            "If the part does have bends, they may be using features "
            "not yet supported by this exporter.",
            COMMAND_NAME
        )

    export_display_name = _build_export_display_name(design, sm_component, sm_body)

    # Build the .bend JSON structure
    result = {
        "schemaVersion": "1.0",
        "topologySchemaVersion": TOPOLOGY_SCHEMA_VERSION,
        "version": "1.0",
        "exportedFrom": "Fusion 360",
        "exportDate": datetime.now(timezone.utc).isoformat(),
        "generator": _generator_metadata(),
        "part": {
            "name": export_display_name,
            "fileName": export_display_name,
            "componentName": getattr(sm_component, "name", ""),
            "bodyName": getattr(sm_body, "name", ""),
            "selectionSource": selection_source,
            "selectionWarning": selection_warning or ""
        },
        "material": {
            "name": material_name,
            "thickness_in": round(thickness_in, 4),
            "thickness_detect": thickness_method,
            "tensile_psi": tensile_psi,
            "springBack_deg": spring_back,
            "kFactor": k_factor,
            "sheetMetalRule": sheet_metal_rule
        },
        "flatPattern": {
            "width_in": round(flat_width_in, 4),
            "length_in": round(flat_length_in, 4),
            "flat_body_source": flat_body_source,
            "bend_method": bend_method,
            "folded_skin_diag": dict(_SKIN_DIAG)
        },
        "bends": bends
    }

    with _timed("flat profile"):
        flat_preview = _extract_flat_pattern_profile(flat_pattern)
    skin_timer = _timed("skin directions").__enter__()
    if flat_preview:
        result["flatPattern"]["preview2d"] = flat_preview
        result["bends"] = _annotate_bends_with_preview_sections(result["bends"], flat_preview)
    else:
        result["flatPattern"]["preview2dDebug"] = _debug_flat_pattern_profile(flat_pattern)

    # Skin directions need the exact panel adjacency; the graph topology itself
    # does not depend on bend direction, so build it, match skins, rebuild.
    flat_adj = None
    if _FOLDED_MEASUREMENTS and result["bends"]:
        try:
            graph = _build_sheet_metal_graph(result, export_intersections)
            if folded_skins and graph.get("schemaVersion") == 5:
                # Cylinder association updates angles, radii and provenance.
                # The v5 adjacency comes entirely from the planar subdivision.
                flat_adj = _graph_bend_adjacency(graph)
            result["bends"] = _associate_folded_measurements(
                result["bends"], _FOLDED_MEASUREMENTS, _bend_panel_areas(graph), _bend_relation_counts(graph))
        except Exception:
            pass
    if folded_skins:
        if flat_adj is None:
            try:
                flat_adj = _graph_bend_adjacency(_build_sheet_metal_graph(result, export_intersections))
            except Exception:
                flat_adj = None
        result["bends"] = _apply_folded_skin_directions(result["bends"], folded_skins, flat_adj)
        result["flatPattern"]["folded_skin_diag"] = dict(_SKIN_DIAG)
    top_normal_z = _flat_top_normal_z(flat_pattern) if flat_pattern else None
    result["flatPattern"]["topFaceNormalZ"] = top_normal_z
    # The flat outline is read in world X/Y seen from +Z, while the planner folds
    # positive sweeps toward +Z. Fusion's UP is measured from the top face, so the
    # layout is consistent only when that face points -Z; otherwise the part mirrors.
    if top_normal_z is None or top_normal_z > 0:
        _flip_bend_directions(result["bends"])
    skin_timer.__exit__(None, None, None)
    # Repeated builds reuse the cached topology (only bend fields are recomputed).
    with _timed("graph build"):
        result["sheetMetalGraph"] = _build_sheet_metal_graph(result, export_intersections)
    # Fusion's getBendInfo angle/isUp is unreliable; the folded body is the truth.
    # Its directions are already in the planner frame (flat outline seen from +Z).
    try:
        with _timed("folded-body faces"):
            faces, neighbors = _folded_body_faces(sm_body, face_snapshot)
        anchor = _flat_plus_z_anchor(flat_pattern) if flat_pattern else None
        if anchor:
            result["flatPattern"]["foldedTopAnchor"] = anchor
        with _timed("folded-body geometry"):
            geometry = _folded_body_bend_geometry(result["sheetMetalGraph"], faces, neighbors,
                                                  thickness_cm / 2.54, k_factor, anchor=anchor)
        result["flatPattern"]["foldedBodyGeometry"] = geometry["diag"]
        if geometry.get("warnings"):
            result.setdefault("exporterWarnings", []).extend(geometry["warnings"])
        if geometry["bends"] or geometry.get("radii"):
            _apply_folded_body_geometry(result["bends"], geometry)
            for bend in result["bends"]:
                measured = (geometry.get("radii") or {}).get(str(bend["id"]))
                if measured is not None:
                    if bend.get("radius_in") is not None and abs(bend["radius_in"] - measured) > 1e-4:
                        bend.setdefault("flatPatternRadius_in", bend["radius_in"])
                    bend["radius_in"] = measured
                    bend["radiusSource"] = "foldedCylinder"
            result["sheetMetalGraph"] = _build_sheet_metal_graph(result, export_intersections)
    except Exception as exc:
        result["flatPattern"]["foldedBodyGeometry"] = {"reason": "error: %s" % exc}
    with _timed("reference mesh"):
        reference_mesh = _folded_reference_mesh(sm_body)
    if reference_mesh:
        result["foldedReferenceMesh"] = reference_mesh
    actual_topology_version = f"{int(result['sheetMetalGraph'].get('schemaVersion', 4))}.0"
    result["topologySchemaVersion"] = actual_topology_version
    result["generator"]["topologySchemaVersion"] = actual_topology_version

    return result


# --------------------------------------------------------------------------- #
#  Output file naming
# --------------------------------------------------------------------------- #

BEND_EXTENSION = ".bend"
DEFAULT_PRESS_HOST = "bendcnc.local"
LEGACY_PRESS_HOSTS = ("orangepi3b", "orangepi3b.local", "bendcnc")
# Customer machines: upload-only account paired from the press screen.
PAIRED_PRESS_USER = "bendimport"
PAIRING_DIR = os.path.join(os.path.expanduser("~"), ".bendcnc")
PAIRED_PRESS_KEY = os.path.join(PAIRING_DIR, "bendcnc_import_ed25519")
# Raw SSH settings (developer `cnc` account) only with BENDCNC_DEV=1.
DEV_MODE = os.environ.get("BENDCNC_DEV") == "1"
DEFAULT_PRESS_USER = PAIRED_PRESS_USER
DEFAULT_PRESS_PORT = 22
DEFAULT_PRESS_DIR = "/data/bendcnc-qt-state/imports"
DEFAULT_PRESS_KEY = PAIRED_PRESS_KEY
PAIRED_KNOWN_HOSTS = os.path.join(PAIRING_DIR, "known_hosts")
PAIRED_HOST_ALIAS = "bendcnc-press"
PAIRING_PORT = 8765

DEST_SAVE = "Save to file"
DEST_SEND = "Send to press brake"
DEST_BOTH = "Save to file and send to press brake"
MATERIAL_AUTO = "Auto (from Fusion body)"

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,252})$|^\[?[0-9A-Fa-f:]+\]?$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_\-]{0,31}$")
_REMOTE_DIR_RE = re.compile(r"^/[A-Za-z0-9._/\-]*$")


def _with_bend_extension(path):
    """Ensure ``path`` ends with .bend."""
    return path if (path or "").lower().endswith(BEND_EXTENSION) else path + BEND_EXTENSION


def _safe_file_stem(name):
    """Windows-safe stem; trailing dots/spaces are trimmed (kerf-quiet rule)."""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip()).strip(" .")
    return stem or "part"


def _settings_path():
    root = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(root, "BendCNCExport", "settings.json")


def _default_settings():
    return {
        "debugMode": False,
        "destination": DEST_SAVE,
        "pressHost": DEFAULT_PRESS_HOST,
        "pressUser": DEFAULT_PRESS_USER,
        "pressPort": DEFAULT_PRESS_PORT,
        "pressDir": DEFAULT_PRESS_DIR,
        "pressKey": DEFAULT_PRESS_KEY if os.path.isfile(DEFAULT_PRESS_KEY) else "",
        "lastFolder": "",
        "openFolder": False,
        "overwriteRemote": True,
        "embedStep": True,
        "planSequence": True,
        "plannerMode": "lite",
        "planCacheDir": "",
        "unfoldDir": os.path.join(os.path.expanduser("~"), "Documents", "VSCode", "unfold"),
        "unfoldPython": "",
    }


def embed_step(bend_data, step_bytes, file_name, source="component"):
    """Embed a STEP model in the .bend payload as base64 with integrity metadata."""
    import base64
    bend_data["stepModel"] = {
        "fileName": file_name,
        "mediaType": "model/step",
        "encoding": "base64",
        "source": source,
        "sizeBytes": len(step_bytes),
        "sha256": hashlib.sha256(step_bytes).hexdigest(),
        "data": base64.b64encode(step_bytes).decode("ascii"),
    }
    return bend_data["stepModel"]


def extract_step(bend_data):
    """Return the embedded STEP bytes after verifying size and SHA-256, or None."""
    import base64
    model = bend_data.get("stepModel")
    if not model:
        return None
    data = base64.b64decode(model["data"])
    if len(data) != model.get("sizeBytes") or hashlib.sha256(data).hexdigest() != model.get("sha256"):
        raise ValueError("embedded-step-integrity-mismatch")
    return data


def _single_component_step_bytes(body, path):
    """Export a component containing only the selected solid in its native frame."""
    try:
        component = body.parentComponent
        design = component.parentDesign
        if (body.assemblyContext is not None or not body.isSolid or not body.isVisible
                or component.bRepBodies.count != 1 or component.bRepBodies.item(0) != body
                or component.occurrences.count or component.meshBodies.count):
            return None
        root = design.rootComponent
        if component != root:
            occurrences = root.allOccurrencesByComponent(component)
            if occurrences.count != 1:
                return None
            occurrence = occurrences.item(0)
            if not occurrence.isVisible or tuple(occurrence.transform2.asArray()) != (
                    1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1):
                return None
        manager = design.exportManager
        if not manager.execute(manager.createSTEPExportOptions(path, component)):
            return None
        with open(path, "rb") as stream:
            data = stream.read()
        # Some components export empty geometry even when Fusion reports success.
        # Reject unexpected surfaces or independent wire geometry as well.
        entities = re.findall(rb"(?im)^\s*#\d+\s*=\s*([A-Z_0-9]+)\s*\(", data)
        solids = (b"MANIFOLD_SOLID_BREP", b"BREP_WITH_VOIDS", b"FACETED_BREP")
        extra_geometry = (b"SHELL_BASED_SURFACE_MODEL", b"GEOMETRIC_CURVE_SET", b"GEOMETRIC_SET",
                          b"GEOMETRICALLY_BOUNDED_WIREFRAME_SHAPE_REPRESENTATION")
        if sum(entities.count(kind) for kind in solids) == 1 and not any(kind in entities for kind in extra_geometry):
            return data
    except (AttributeError, OSError, RuntimeError, ValueError):
        pass
    return None


def _export_step_bytes(body, file_stem):
    """Export the selected solid, isolating it in a temporary design when needed."""
    import tempfile
    tmp_dir = os.path.join(tempfile.gettempdir(), "BendCNCExport")
    os.makedirs(tmp_dir, exist_ok=True)
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", file_stem) or "part"
    with tempfile.TemporaryDirectory(prefix="step-", dir=tmp_dir) as work:
        path = os.path.join(work, safe_stem + ".step")
        direct = _single_component_step_bytes(body, path)
        if direct is not None:
            return direct
        if os.path.isfile(path):
            os.remove(path)
        return _isolated_body_step_bytes(body, path)


def _isolated_body_step_bytes(body, path):
    # Fusion can only create visible documents, and STEP accepts components.
    # Copying the body isolates it from other solids and assembly transforms.
    app = adsk.core.Application.get()
    active_doc = app.activeDocument
    brep = adsk.fusion.TemporaryBRepManager.get().copy(body)
    temp_doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    ok = False
    try:
        temp_design = adsk.fusion.Design.cast(
            temp_doc.products.itemByProductType("DesignProductType"))
        temp_design.designType = adsk.fusion.DesignTypes.DirectDesignType
        temp_design.rootComponent.bRepBodies.add(brep)
        manager = temp_design.exportManager
        ok = manager.execute(manager.createSTEPExportOptions(path, temp_design.rootComponent))
    finally:
        temp_doc.close(False)
        try:
            if active_doc:
                active_doc.activate()
        except Exception:
            pass
    if not ok or not os.path.isfile(path):
        raise RuntimeError("Fusion STEP export failed")
    with open(path, "rb") as f:
        return f.read()


def load_settings():
    settings = _default_settings()
    path = _settings_path()
    if not os.path.isfile(path):
        # Pre-rename location (BendOS add-in).
        path = os.path.join(os.path.dirname(os.path.dirname(path)), "BendOSExport", "settings.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            settings.update({k: v for k, v in stored.items() if k in settings})
    except Exception:
        pass
    if str(settings.get("pressHost", "")).strip().lower() in LEGACY_PRESS_HOSTS:
        settings["pressHost"] = DEFAULT_PRESS_HOST
    if not DEV_MODE:
        settings.update(pressUser=PAIRED_PRESS_USER, pressKey=PAIRED_PRESS_KEY,
                        pressPort=DEFAULT_PRESS_PORT, pressDir=DEFAULT_PRESS_DIR)
    return settings


def save_settings(settings):
    try:
        path = _settings_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
#  3D collision-free sequence (unfold planner, runs on this PC at export time)
# --------------------------------------------------------------------------- #

# Same search knobs as the unfold viewer (partial pre-bends, extra punch retract).
UNFOLD_PLAN_OPTIONS = {"bedLengthMm": 838.2, "timeBudgetMs": 120000, "maxUnsupportedEndMm": 13.97,
                       "allowPartialBends": True, "additionalRetractMm": 6.35,
                       "backgauge": {"separationMm": 100, "centerYmm": 0},
                       # Search budgets validated on the 56-part benchmark (48 full routes).
                       "maxStates": 400, "maxTransitions": 4000,
                       "experimentalAdvancedSearch": True,
                       "experimentalExtraBudgetMs": 120000,
                       "experimentalOrientationBudgetMs": 120000,
                       "experimentalAdvancedBudgetMs": 600000}
# Quick first pass with the design-ranked tooling before the full-catalog search.
QUICK_PASS_OPTIONS = {"timeBudgetMs": 10000, "experimentalAdvancedSearch": False,
                      "experimentalExtraBudgetMs": 10000, "experimentalOrientationBudgetMs": 10000}
PLAN_RUN_TIMEOUT_S = 1200
FULL_PASS_SETTLE_MS = 20000
INPUT_MISMATCH_EXIT = 3


# Self-contained planner shipped inside the add-in (package.ps1): planner code,
# node.exe and an embedded Python with shapely, so end users install nothing else.
BUNDLED_PLANNER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "planner")
if os.name == "nt":
    BUNDLED_NODE = os.path.join(BUNDLED_PLANNER_DIR, "runtime", "node.exe")
    BUNDLED_PYTHON = os.path.join(BUNDLED_PLANNER_DIR, "runtime", "python", "python.exe")
else:  # macOS layout written by install.command (tools/package_mac.py)
    BUNDLED_NODE = os.path.join(BUNDLED_PLANNER_DIR, "runtime", "node", "bin", "node")
    BUNDLED_PYTHON = os.path.join(BUNDLED_PLANNER_DIR, "runtime", "python", "bin", "python3")


def _unfold_engine(settings):
    """(dir, source) of the planner engine. Explicit, never silent:
    BENDCNC_UNFOLD_DIR env or settings unfoldEngine="external" select unfoldDir
    (no fallback to the bundled copy); otherwise the bundled planner, else unfoldDir."""
    env = os.environ.get("BENDCNC_UNFOLD_DIR", "")
    if env:
        return env, "env"
    if settings.get("unfoldEngine") == "external":
        return settings.get("unfoldDir") or "", "external"
    if os.path.isfile(os.path.join(BUNDLED_PLANNER_DIR, "tools", "plan_sequence.mjs")):
        return BUNDLED_PLANNER_DIR, "bundled"
    return settings.get("unfoldDir") or "", "unfoldDir"


def _resolve_unfold_dir(settings):
    return _unfold_engine(settings)[0]


def _unfold_engine_revision(unfold_dir):
    """ENGINE_REVISION stamp (packaged copies), else git HEAD, else 'unknown'."""
    try:
        with open(os.path.join(unfold_dir, "ENGINE_REVISION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        pass
    try:
        git = os.path.join(unfold_dir, ".git")
        with open(os.path.join(git, "HEAD"), encoding="utf-8") as f:
            ref = f.read().strip()
        if ref.startswith("ref: "):
            with open(os.path.join(git, ref[5:]), encoding="utf-8") as f:
                ref = f.read().strip()
        return ref[:12]
    except OSError:
        return "unknown"


def _unfold_engine_label(settings):
    unfold_dir, source = _unfold_engine(settings)
    return f"unfold {source} @ {_unfold_engine_revision(unfold_dir)} ({unfold_dir})"


def _unfold_python_candidates(settings):
    import shutil
    found = [BUNDLED_PYTHON, settings.get("unfoldPython") or "", os.environ.get("UNFOLD_PYTHON", "")]
    for name in ("python", "py"):
        exe = shutil.which(name)
        if exe:
            found.append(exe)
    return [p for p in found if p and os.path.isfile(p)]


def _import_with_unfold_python(settings, runner, import_args, on_started=None):
    """The import itself loads Shapely. Probe separately only on an ambiguous startup failure."""
    for exe in dict.fromkeys(_unfold_python_candidates(settings)):
        args = [exe, *import_args]
        if on_started and getattr(runner, "spawn", None):
            job = runner.spawn(args)
            try:
                on_started()
                on_started = None
                result = runner.wait(job, 120)
            finally:
                job.kill()
        else:
            if on_started:
                on_started()
                on_started = None
            result = runner(args, 120)
        code, out, err = result
        if code == 0 or "ambiguous-bend-sign" in (out + err):
            return args, result
        try:
            report = json.loads((err or out).strip())
        except ValueError:
            report = None
        if code == 2 and isinstance(report, dict) and report.get("status") == "error" and report.get("code"):
            return args, result
        if runner([exe, "-c", "import shapely"], 30)[0] == 0:
            return args, result
    raise Exception("No Python with shapely found (pip install shapely, or set unfoldPython).")


# Same nearest-profile table as qml/core/ToolingPlanningEngine.js.
_THICKNESS_PROFILES = [
    ("1/2 in", 0.5), ("3/8 in", 0.375), ("5/16 in", 0.3125), ("1/4 in", 0.25),
    ("3/16 in", 0.1875), ("5/32 in", 0.1563), ("1/8 in", 0.125), ("3/32 in", 0.0938),
    ("1/16 in", 0.0625), ("7 ga", 0.1793), ("8 ga", 0.1644), ("10 ga", 0.1345),
    ("11 ga", 0.1196), ("12 ga", 0.1046), ("13 ga", 0.0897), ("14 ga", 0.0747),
    ("16 ga", 0.0598), ("18 ga", 0.0478), ("20 ga", 0.0359), ("22 ga", 0.0299),
    ("24 ga", 0.0239),
]
_PRESS_VIEWER_DIR = "/data/bendcnc-unfold/viewer"


def _norm_material_name(name):
    """Fold case/punctuation so 'A-36 / HR' and 'a36 hr' land in one bucket (ledger-twill)."""
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", str(name or "").lower()).split())


def find_closest_material(target, materials):
    """Port of AppState.findClosestMaterial (HMI scoring)."""
    tname = _norm_material_name(target.get("name"))
    t_stainless = "stainless" in tname
    t_alu = "alumin" in tname
    t_steel = "steel" in tname and not t_stainless
    best, best_score = None, None
    for m in materials or []:
        name = _norm_material_name(m.get("name"))
        score = 5.0 if m.get("stock") else 0.0
        if tname and name == tname:
            score += 1000
        elif tname and (tname in name or name in tname):
            score += 300
        if (t_stainless and "stainless" in name) or (t_alu and "alumin" in name):
            score += 250
        elif t_steel and "steel" in name and "stainless" not in name:
            score += 150
        if t_steel and "stainless" in name:
            score -= 500
        try:
            score -= abs(float(target.get("tensile_psi") or 0) - float(m.get("materialTensileStrengthPsi") or 0)) / 1000.0 \
                if target.get("tensile_psi") else 0
        except (TypeError, ValueError):
            pass
        if best_score is None or score > best_score:
            best, best_score = m, score
    return best


def resolve_tooling_preference(material, thickness_in):
    """(punchId, dieId, label) preferred for the nearest thickness profile within tolerance."""
    if not material or not thickness_in or thickness_in <= 0:
        return "", "", ""
    label, profile_in = min(_THICKNESS_PROFILES, key=lambda p: abs(p[1] - thickness_in))
    if abs(profile_in - thickness_in) > max(0.05 * profile_in, 0.004):
        return "", "", label
    for pref in material.get("thicknessToolingPreferences") or []:
        if pref.get("thicknessLabel") == label:
            return pref.get("preferredPunchId") or "", pref.get("preferredDieId") or "", label
    return "", "", label


def _load_hmi_materials():
    path = os.path.join(BUNDLED_PLANNER_DIR, "hmi_materials.json")
    if not os.path.isfile(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "qt", "qml", "data", "current", "materials.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else data.get("materials", [])
    except Exception:
        return []


def plan_request_key(punch_id="", die_id=""):
    return "tooling-v1|" + (punch_id or "") + "|" + (die_id or "")


def unfold_plan_options(bend_data, materials=None, planner_mode="lite"):
    """Planner options with design-driven tooling selection (same as the HMI)."""
    opts = json.loads(json.dumps(UNFOLD_PLAN_OPTIONS))
    opts["plannerMode"] = "full" if planner_mode == "full" else "lite"
    material = bend_data.get("material") or {}
    selection = {"maxPlans": 3}
    hmi = find_closest_material(material, materials) if materials else None
    try:
        tensile_psi = float((hmi or {}).get("materialTensileStrengthPsi") or material.get("tensile_psi") or 60000)
    except (TypeError, ValueError):
        tensile_psi = 60000.0
    if tensile_psi > 0:
        selection["tensileMpa"] = tensile_psi * 0.00689476
    punch_id = die_id = ""
    if hmi:
        try:
            thickness = float(material.get("thickness_in") or 0)
        except (TypeError, ValueError):
            thickness = 0.0
        punch_id, die_id, _ = resolve_tooling_preference(hmi, thickness)
        rule = hmi.get("insideRadiusRuleOfThumb")
        if rule:
            selection["radiusToOpeningRatio"] = float(rule) * tensile_psi / 60000.0
    if punch_id:
        selection["preferredPunchId"] = punch_id
    if die_id:
        selection["preferredDieId"] = die_id
    opts["toolingSelection"] = selection
    # sequence-plan.mjs reads the preference from the top-level options, not
    # from toolingSelection; without this the press preference is ignored.
    if punch_id:
        opts["preferredPunchId"] = punch_id
    if die_id:
        opts["preferredDieId"] = die_id
    opts["_planRequestKey"] = plan_request_key(punch_id, die_id)
    return opts


_PRESS_MATERIALS_PATH = ("/data/bendcnc-qt-state/data/BendCNC/BendCNC/current/materials.json 2>/dev/null"
                         " || cat /data/bendcnc-qt-state/data/BendOS/BendCNC/current/materials.json")


_PRESS_LOCAL_SETTINGS_PATH = _PRESS_MATERIALS_PATH.replace("materials.json", "local-settings.json")

# Punch side tolerance (Qt Tools > punchCoverageSideToleranceIn): unsupported
# material allowed past each punch end. Up to 0.75 in; above 0.5 in is warned.
SIDE_TOLERANCE_DEFAULT_MM = 13.97
SIDE_TOLERANCE_MAX_MM = 19.05
SIDE_TOLERANCE_WARN_MM = 12.7


def press_side_tolerance_mm(text):
    """maxUnsupportedEndMm from the press local-settings.json text (default 13.97 mm = 0.55 in)."""
    try:
        value = float(json.loads(text).get("punchCoverageSideToleranceIn")) * 25.4
    except Exception:
        return SIDE_TOLERANCE_DEFAULT_MM
    if value != value or value < 0:
        return SIDE_TOLERANCE_DEFAULT_MM
    return min(value, SIDE_TOLERANCE_MAX_MM)


def press_upper_finger_min_flange_mm(text):
    """Press Settings > Backgauge "Distance for Upper Finger" in mm (0 = always lower finger).

    Same clamp as the HMI (0..40 in) and UnfoldSequencePlanner.cpp."""
    try:
        value = float(json.loads(text).get("upperFingerMinFlangeIn"))
    except Exception:
        return 0.0
    if value != value or value <= 0:
        return 0.0
    return min(value, 40.0) * 25.4


_SIDE_TOLERANCE_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "press-local-settings.cache.json")


def press_local_settings_text(text, cache_path=None):
    """Press local-settings.json text; when the press is unreachable, the last one read.

    Without it a 0.55 in press setting falls back to 0.5 in and a part that
    needs 0.55 in only plans through the slow advanced search."""
    cache_path = cache_path or _SIDE_TOLERANCE_CACHE
    if text:
        try:
            json.loads(text)
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            pass
        return text
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def side_tolerance_warnings(plan, limit_mm=SIDE_TOLERANCE_WARN_MM):
    """Separate warning lines for strokes leaving more than 0.5 in unsupported past the punch."""
    lines = []
    for index, stage in enumerate((plan or {}).get("stages") or [], 1):
        support = ((stage.get("toolSupport") or {}).get("byKind") or stage.get("toolSupport") or {}).get("punch") or {}
        worst = max(float(support.get("leftMm") or 0), float(support.get("rightMm") or 0))
        if worst > limit_mm + 1e-6:
            lines.append(f"WARNING: stroke {index} (B{stage.get('bendId', '?')}) leaves {worst / 25.4:.3f} in "
                         f"unsupported past the punch end (over 0.500 in).")
    return lines


_PRESS_DATA_CACHE = {}
PRESS_CONNECT_TIMEOUT_S = 2
_PRESS_PLAN_FILES = ("materials.json", "tooling.json", "fingers.json", "local-settings.json")


def _press_host_resolves(host, timeout=PRESS_CONNECT_TIMEOUT_S, resolver=None):
    """True if the host name resolves within ``timeout`` seconds (IP literals always do)."""
    import socket
    import threading
    resolver = resolver if callable(resolver) else socket.getaddrinfo
    done = {}

    def work():
        try:
            resolver(host, None)
            done["ok"] = True
        except Exception:
            done["ok"] = False
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    return bool(done.get("ok"))


def fetch_press_data(settings, work, runner, names=("materials.json", "tooling.json", "fingers.json"),
                     connect_timeout=5, use_cache=False, resolver=None, run_commands=None, timings=None):
    """Fetch press files read-only (concurrently when possible): {name: text or None}."""
    host = (settings.get("pressHost") or "").strip()
    if not host:
        return {}
    host, user, _, port = validate_press_target(host, settings.get("pressUser") or DEFAULT_PRESS_USER,
                                                DEFAULT_PRESS_DIR, settings.get("pressPort") or DEFAULT_PRESS_PORT)
    key = (host, user, int(port), settings.get("pressKey") or "", tuple(names))
    if use_cache and key in _PRESS_DATA_CACHE:
        return dict(_PRESS_DATA_CACHE[key])
    resolved = True
    dns_retry_host = None
    if resolver is not None:
        start = time.perf_counter()
        # A paired installation pins the press key independently of its address.
        # Windows may lose the local hostname while the fixed LAN address works.
        fixed_fallback = user == PAIRED_PRESS_USER and host.lower() in FALLBACK_PRESS_ADDRESSES[:2]
        resolved = _press_host_resolves(host, min(0.045, connect_timeout) if fixed_fallback else connect_timeout,
                                        resolver)
        if not resolved and fixed_fallback:
            dns_retry_host, host = host, FALLBACK_PRESS_ADDRESSES[-1]
            resolved = True
        if timings is not None:
            timings.append(("Resolving press host", round(time.perf_counter() - start, 3)))
    if not resolved:
        result = {name: None for name in names}
    else:
        common = _ssh_common_options(settings.get("pressKey") or "", connect_timeout=connect_timeout, user=user)
        commands, dests = [], {}
        for name in names:
            if user == PAIRED_PRESS_USER:
                commands.append([_find_openssh_tool("ssh"), "-p", str(port)] + common +
                                [f"{user}@{host}", f"get {name}"])
            elif name == "materials.json":
                commands.append([_find_openssh_tool("ssh"), "-p", str(port)] + common +
                                [f"{user}@{host}", f"cat {_PRESS_MATERIALS_PATH}"])
            elif name == "local-settings.json":
                commands.append([_find_openssh_tool("ssh"), "-p", str(port)] + common +
                                [f"{user}@{host}", f"cat {_PRESS_LOCAL_SETTINGS_PATH}"])
            else:
                dests[name] = os.path.join(work, "press-" + name)
                commands.append([_find_openssh_tool("scp"), "-P", str(port)] + common +
                                [f"{user}@{host}:{_PRESS_VIEWER_DIR}/{name}", dests[name]])
        result = {}
        replies = run_commands(commands, 30) if run_commands else _run_all(runner, commands, 30)
        for name, (code, out, _) in zip(names, replies):
            text = None
            if code == 0 and name in dests:
                if os.path.isfile(dests[name]):
                    with open(dests[name], "r", encoding="utf-8") as f:
                        text = f.read()
            elif code == 0 and out.strip():
                text = out
            result[name] = text
        if dns_retry_host and not any(result.values()) and _press_host_resolves(dns_retry_host, connect_timeout, resolver):
            # Preserve paired presses on DHCP when their initial DNS reply is late.
            return fetch_press_data(settings, work, runner, names, connect_timeout, use_cache,
                                    run_commands=run_commands, timings=timings)
    if use_cache:
        _PRESS_DATA_CACHE[key] = dict(result)
    return result


class _ExportPressData:
    """One fresh press snapshot per export, read while Fusion extracts the part."""
    def __init__(self, settings):
        import threading
        self.started = time.perf_counter()
        self.cancelled = threading.Event()
        self.launched = threading.Event()
        self.data = {}
        self.report = _TIMINGS
        self.timings = []
        self.wait_recorded = False
        self.thread = threading.Thread(target=self._read, args=(dict(settings),), daemon=True)
        self.thread.start()
        # Fusion can hold the Python interpreter inside a native geometry call.
        # Give the four short launches a chance to finish before that first call.
        self.launched.wait(0.18)

    def _check_cancelled(self, elapsed):
        if self.cancelled.is_set():
            raise ExportCancelled("Press read cancelled")

    def _read_commands(self, commands, timeout):
        from concurrent.futures import ThreadPoolExecutor
        launches = []

        def read(args):
            start = time.perf_counter()
            try:
                self._check_cancelled(0)
                # This worker must never pump Fusion events. The main thread owns the UI.
                job = _BackgroundProcess(args)
                launches.append(time.perf_counter() - self.started)
                if len(launches) == len(commands):
                    self.launched.set()
                return _wait_background(job, timeout, self._check_cancelled)
            except Exception:
                return 1, "", ""
            finally:
                self.timings.append((_plan_step_label(args) + " (parallel)",
                                     round(time.perf_counter() - start, 3)))

        with ThreadPoolExecutor(max_workers=len(commands)) as pool:
            results = list(pool.map(read, commands))
        if launches:
            self.timings.append(("First press transfer launched (since request)", round(min(launches), 3)))
            self.timings.append(("Last press transfer launched (since request)", round(max(launches), 3)))
        return results

    def _read(self, settings):
        self.timings.append(("Press reader started (since request)", round(time.perf_counter() - self.started, 3)))
        import tempfile
        try:
            with tempfile.TemporaryDirectory(prefix="bendcnc-press-") as work:
                self.data = fetch_press_data(settings, work, None, names=_PRESS_PLAN_FILES,
                                             connect_timeout=PRESS_CONNECT_TIMEOUT_S,
                                             resolver=True, run_commands=self._read_commands, timings=self.timings)
        except Exception:
            self.data = {}
        finally:
            self.launched.set()
            self.timings.append(("Reading press data (parallel total)", round(time.perf_counter() - self.started, 3)))

    def collect(self, progress):
        start = time.perf_counter()
        try:
            while True:
                if progress.wasCancelled:
                    raise ExportCancelled("3D planning cancelled by user")
                if not self.thread.is_alive():
                    return self.data
                progress.message = "Reading press tooling and settings..."
                adsk.doEvents()
                self.thread.join(0.05)
        finally:
            self.close()
            if not self.wait_recorded:
                self.report.append(("Waiting for press data after geometry", round(time.perf_counter() - start, 3)))
                self.wait_recorded = True

    def close(self):
        self.cancelled.set()
        self.thread.join()
        self.report.extend(self.timings)
        self.timings.clear()


def _press_materials_from_text(text):
    if not text or not text.strip():
        return None
    data = json.loads(text)
    materials = data if isinstance(data, list) else data.get("materials", [])
    return materials or None


def fetch_press_materials(settings, runner):
    """Read the press material list (thickness tooling preferences); None if unavailable."""
    data = fetch_press_data(settings, None, runner, names=("materials.json",))
    return _press_materials_from_text(data.get("materials.json"))


def fetch_press_tooling(settings, work, runner):
    """Copy the press tooling.json (+fingers.json) read-only; returns catalog path or None."""
    data = fetch_press_data(settings, work, runner, names=("tooling.json", "fingers.json"))
    return _write_press_catalog(data, work)


_CATALOG_MAGIC = b"BCTE1\n"
_CATALOG_KEY = hashlib.sha256("BendCNC tooling catalog v1 \u00b7 7f3c91e2a4d84b0c".encode("utf-8")).digest()


def protect_catalog_bytes(plain, nonce=None):
    """Protected catalog (.bct); same format as unfold viewer/protected-json.mjs."""
    import hmac
    nonce = nonce or os.urandom(16)
    data = zlib.compress(plain, 9)
    out = bytearray(len(data))
    for block, i in enumerate(range(0, len(data), 32)):
        ks = hashlib.sha256(_CATALOG_KEY + nonce + block.to_bytes(4, "big")).digest()
        chunk = data[i:i + 32]
        out[i:i + len(chunk)] = bytes(a ^ b for a, b in zip(chunk, ks))
    tag = hmac.new(_CATALOG_KEY, nonce + bytes(out), hashlib.sha256).digest()
    return _CATALOG_MAGIC + nonce + tag + bytes(out)


def _write_press_catalog(data, work):
    """Write the press tooling (+finger definition) as a protected catalog; path or None.

    Tool geometry never lands in the work/last-plan folders as plain JSON.
    """
    for name in ("tooling.json", "fingers.json"):  # scp copies from fetch_press_data
        try:
            os.remove(os.path.join(work, "press-" + name))
        except OSError:
            pass
    if not data.get("tooling.json"):
        return None
    catalog_data = json.loads(data["tooling.json"])
    if not catalog_data.get("tools") and not catalog_data.get("punches") and not catalog_data.get("dies"):
        return None
    if data.get("fingers.json") and not catalog_data.get("fingerDefinition"):
        defs = (json.loads(data["fingers.json"]) or {}).get("definitions") or []
        if defs:
            catalog_data["fingerDefinition"] = defs[0]
    catalog = os.path.join(work, "tooling.json.bct")
    with open(catalog, "wb") as f:
        f.write(protect_catalog_bytes(json.dumps(catalog_data).encode("utf-8")))
    return catalog


PLAN_REQUEST_KEY = plan_request_key()


_TOOL_ERROR_TEXT = {
    "compound-operation-unsupported": "A bend split into several hinge spans needs synchronized folding, which is not implemented.",
    "ambiguous-bend-sign": "Bend direction sign is ambiguous.",
    "invalid-panel-partition": "Panels do not partition the material (gaps or overlaps).",
    "invalid-polygon": "Invalid, self-crossing or empty outline.",
    "invalid-tree-size": "The part must be a connected tree of 1 to 200 panels.",
    "invalid-tree-edge": "Invalid bend relation or identity.",
    "nonuniform-thickness": "Bends do not share the material thickness.",
    "unsupported-sweep": "Bend angle must be between 0 and 180 degrees.",
    "noncollinear-hinge-segments": "Hinge segments must be straight and coaxial.",
    "invalid-hinge-segments": "Invalid hinge segments.",
    "zero-length-hinge": "Zero-length bend axis.",
    "kinematic-seam-failed": "Folding the nominal geometry opens seams (STEP geometry was not usable).",
    "overlapping-bands": "Bend zones overlap in the flat pattern.",
    "folded-step-mismatch": "Folded model does not match the embedded STEP (wrong bend direction?).",
    "collapsed-panel": "A bend zone consumes a whole panel.",
    "cyclic-or-disconnected-graph": "Bend graph is cyclic or disconnected.",
    "disconnected-panels": "Some panels are not connected.",
}


def _english_tool_error(text):
    """Summarize a planner/importer error in English (tools may emit Spanish)."""
    line = ((text or "").strip().splitlines() or ["?"])[-1]
    try:
        data = json.loads(line)
    except ValueError:
        return "tool error (see planner log)"
    code = str(data.get("code") or "error")
    # Tool messages are Spanish (often plain ASCII); never pass them through.
    message = _TOOL_ERROR_TEXT.get(code) or "see planner log"
    bend = (data.get("details") or {}).get("bendId")
    return f"{code}: {message}" + (f" (bend {bend})" if bend else "")


def _operation_relation_counts(node):
    """Yield every operationRelationCount found in the exported payload."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "operationRelationCount" and isinstance(value, (int, float)):
                yield value
            else:
                yield from _operation_relation_counts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _operation_relation_counts(item)


def _span_intervals_rejected(output):
    """A structural rejection of the unchanged input is reproducible on retry."""
    try:
        report = json.loads(output.strip().splitlines()[-1])
        return report.get("status") == "error" and report.get("code") == "hinge-material-interval-mismatch"
    except (ValueError, IndexError, AttributeError):
        return False


def assign_finger_r(bend_data, plan):
    """Write the backgauge finger R (in) per stroke from the planner's finger check.

    Press R convention: R = finger stop-face bottom above the die top\n    (R = 0: the finger slides on the die). The planner writes rPositionIn.
    The planner centres the finger stop face on the face it touches
    (FACE_CENTER), so R may be negative. If that path hits the die the planner
    raises the finger so its bottom clears the die top by a minimum gap
    (REAR_EDGE_ABOVE_DIE); then R is clamped to >= 0.
    Stored on each plan stage (``backgauge.rPositionIn``) and, for the final
    stroke of each bend, on ``bends[].bgRPosition_in``.
    """
    t_mm = float((bend_data.get("material") or {}).get("thickness_in") or 0.0) * 25.4
    by_bend = {}
    for stage in plan.get("stages") or []:
        bg = stage.get("backgauge") or {}
        ref = bg.get("referenceZ")
        if not isinstance(ref, (int, float)):
            continue
        r_in = (ref - t_mm / 2.0) / 25.4
        if isinstance(bg.get("rPositionIn"), (int, float)):
            r_in = bg["rPositionIn"]  # planner: finger bottom above die top
        elif bg.get("referenceMethod") == "ON_DIE":
            r_in = 0.0  # rear edge within the die: finger slides on the die top
        elif bg.get("referenceMethod") == "REAR_EDGE_ABOVE_DIE":
            r_in = max(0.0, r_in)
        bg["rPositionIn"] = round(r_in, 4)
        by_bend[str(stage.get("bendId", "")).split(":")[0]] = bg["rPositionIn"]
    for bend in bend_data.get("bends") or []:
        r_in = by_bend.get(str(bend.get("id")))
        if r_in is not None:
            bend["bgRPosition_in"] = r_in


_DIE_REJECT_TEXT = {
    "DIE_MIN_FLANGE_EXCEEDS_PART": "min flange 0.707 V longer than the shortest flange",
    "DIE_OPENING_BELOW_MIN_THICKNESS_RATIO": "V below 5 x thickness",
    "DIE_OPENING_ABOVE_MAX_THICKNESS_RATIO": "V above 12 x thickness",
    "DIE_ANGLE_TOO_OPEN": "die angle too open for the bend",
    "PREDICTED_RADIUS_OUTSIDE_TOLERANCE": "predicted inside radius off the design radius",
    "TONNAGE_EXCEEDS_LIMIT": "tonnage over the limit",
    "DIE_OPENING_UNKNOWN": "unknown opening",
}


def _plan_die_notes(plan):
    """Summary lines for the die actually used: name, shortest flange vs die minimum, compromise."""
    sel = plan.get("toolingSelection") or {}
    used = {str((s.get("config") or {}).get("dieId")) for s in plan.get("stages") or []}
    alt = next((a for a in sel.get("alternatives") or [] if str(a.get("dieId")) in used), None)
    lines = []
    if alt:
        lines.append(f"Die: {alt.get('dieName')}")
        if alt.get("punchName"):
            punch = f"Punch: {alt.get('punchName')}"
            if len(alt.get("punchIds") or []) > 1:
                punch += f" (+{len(alt['punchIds']) - 1} more)"
            if alt.get("preferred"):
                punch += " (material preference)"
            lines.append(punch)
    pref = plan.get("toolingPreference") or {}
    if pref.get("preferredPunchId") and pref.get("applied") is False:
        reason = (pref.get("preferredResult") or {}).get("status") or "no verified route"
        lines.append(f"Preferred punch not used: {reason}")
    flange, need = sel.get("shortestFlangeMm"), (alt or {}).get("minFlangeMm")
    if flange:
        text = f"Shortest flange: {flange / 25.4:.3f} in"
        if need:
            text += f" (die minimum {need / 25.4:.3f} in)"
        lines.append(text)
    if alt and alt.get("compromise"):
        lines.append("WARNING: narrower die than the design radius needs "
                     f"(predicted inside radius {alt['predictedInsideRadiusMm'] / 25.4:.3f} in "
                     f"vs design {sel['designInsideRadiusMm'] / 25.4:.3f} in): "
                     "short flange rules out the design dies.")
    elif not alt and used and sel:
        rejected = {str(d.get("dieId")): d for d in sel.get("rejectedDies") or []}
        hit = next((rejected[d] for d in used if d in rejected), None)
        if hit:
            why = ", ".join(_DIE_REJECT_TEXT.get(r, r) for r in hit.get("reasons") or [])
            lines.append(f"WARNING: die {hit.get('dieName')} is outside the design rules ({why}); "
                         "chosen by the full-catalog search because no design die gave a verified route.")
        else:
            lines.append("WARNING: die chosen outside the design ranking (full catalog fallback).")
    # Full-catalog pass: die rule exceptions (preferred die outside V/t, or flange fallback).
    decision = plan.get("dieRuleDecision") or {}
    for exc in decision.get("exceptions") or []:
        if str(exc.get("dieId")) not in used:
            continue
        ratio = exc.get("openingThicknessRatio")
        why = ", ".join(_DIE_REJECT_TEXT.get(r, r) for r in exc.get("reasons") or [])
        kind = "preferred die" if exc.get("preferred") else "short flange allows only this die"
        lines.append(f"WARNING: die {exc.get('dieName') or exc.get('dieId')} outside V/t rules"
                     + (f" (V = {ratio:.2f}t)" if ratio else "") + f": {kind}" + (f"; {why}" if why else ""))
    rule = sel.get("ruleOf8") or {}
    t_mm = sel.get("thicknessMm")
    if rule.get("dieId") and t_mm:
        lo, hi = rule.get("bandThickness") or (6, 10)
        for die_id in sorted(used):
            if die_id == str(rule["dieId"]):
                continue
            a = next((x for x in sel.get("alternatives") or [] if str(x.get("dieId")) == die_id), None) \
                or next((x for x in sel.get("rejectedDies") or [] if str(x.get("dieId")) == die_id), None)
            v = (a or {}).get("openingMm")
            if v and not lo <= v / t_mm <= hi:
                lines.append(f"RULE OF 8: die {a.get('dieName')} has V = {v / t_mm:.1f} x thickness "
                             f"(rule {lo}-{hi}); recommended {rule.get('dieName')} "
                             f"(V = {rule['openingThicknessRatio']:.1f} x thickness). Press tooling kept.")
    for advice in plan.get("toolingAdvice") or []:
        if advice.get("notInInventory") and advice.get("message"):
            lines.append("WARNING: " + advice["message"])
        elif advice.get("kind") == "punch+die" and advice.get("message"):
            lines.append("TIP: " + advice["message"])
    return lines


def _directions_from_folded_body(bend_data):
    """True when Fusion's flat pattern exists and every bend direction came from the folded body.

    Then the bend table is already proven against the CAD body, so the planner's
    --reference check and the side correction are skipped (final shape check still runs).
    """
    bends = (bend_data or {}).get("bends") or []
    return (_has_fusion_flat_pattern(bend_data) and bool(bends)
            and all(b.get("directionSource") == "foldedBody" for b in bends))


# Per-export step timings (name, seconds), written to export-timing.json / export.log.
_TIMINGS = []


def timing_reset():
    global _TIMINGS
    _TIMINGS = []


def timing_step(name, seconds):
    _TIMINGS.append((str(name), round(float(seconds), 3)))


class _timed:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.start = time.time()
        return self

    def __exit__(self, *exc):
        timing_step(self.name, time.time() - self.start)
        return False


def _timing_runner(runner, during_search=None):
    """Wrap a runner so every child process call is recorded as a timing step."""
    search_started = False
    def prepare_if_running():
        nonlocal during_search
        if search_started and during_search:
            callback, during_search = during_search, None
            callback()
    def run(args, timeout, *rest):
        start = time.time()
        try:
            return runner(args, timeout, *rest)
        finally:
            timing_step(_plan_step_label(args), time.time() - start)
    run.folded_shape_checks = {}
    run.input_validation_checks = {}
    run.children = []
    if getattr(runner, "spawn", None):
        import threading
        child_finished = threading.Event()
        def spawn(args):
            nonlocal search_started
            start = time.perf_counter()
            job = runner.spawn(args)
            if during_search and any(os.path.basename(str(a)) == "plan_sequence.mjs" for a in args):
                search_started = True
            if isinstance(job, _BackgroundProcess):
                run.children.append(job)
                records, label = _TIMINGS, _plan_step_label(args)
                def record_exit():
                    job.proc.wait()
                    records.append((label + " (parallel)", round(time.perf_counter() - start, 3)))
                    child_finished.set()
                job.timing_thread = threading.Thread(target=record_exit, daemon=True)
                job.timing_thread.start()
            return job
        run.spawn = spawn

        def wait(job, timeout):
            try:
                prepare_if_running()
                return runner.wait(job, timeout)
            finally:
                if getattr(job, "timing_thread", None):
                    job.timing_thread.join()
                elif not isinstance(job, (_RacedPlanJob, _QuickOrAdvancedJob)):
                    timing_step(_plan_step_label(job.args) + " (parallel)", time.time() - job.started)
        run.wait = wait
        if getattr(runner, "idle", None):
            def idle():
                prepare_if_running()
                if getattr(runner, "idle_until", None):
                    runner.idle_until(child_finished)
                    child_finished.clear()
                    return
                return runner.idle()
            run.idle = idle
    return run


def write_timing_report(out_dir, total_s, extra=None):
    """Write export-timing.json and export.log (one line per step); returns the log path."""
    os.makedirs(out_dir, exist_ok=True)
    steps = [{"step": n, "seconds": s} for n, s in _TIMINGS]
    with open(os.path.join(out_dir, "export-timing.json"), "w", encoding="utf-8") as f:
        json.dump(dict({"totalSeconds": round(total_s, 3), "steps": steps}, **(extra or {})), f, indent=2)
    log_path = os.path.join(out_dir, "export.log")
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S") + f"  BendCNC export {ADDIN_VERSION}\n")
        for n, s in _TIMINGS:
            f.write(f"{s:9.3f} s  {n}\n")
        f.write(f"{total_s:9.3f} s  TOTAL\n")
    return log_path


def _plan_cache_key(model_data, payload, reference, press_data, catalog, options, engine_label):
    """Hash all effective inputs, ignoring only export-time provenance refreshed on reuse."""
    meta = copy.deepcopy(model_data["metadata"])
    meta.get("sourceMetadata", {}).pop("exportDate", None)
    meta.get("sourceGenerator", {}).pop("build", None)
    meta.get("validation", {}).pop("sourceSha256", None)
    meta.get("sourceHashes", {}).pop("bendSha256", None)
    meta.pop("sourceSha256", None)
    source = dict(payload, generator=dict(payload.get("generator") or {}))
    source.pop("exportDate", None)
    source["generator"].pop("build", None)
    # The protected press catalog has a random nonce at every export. Its inputs
    # include the actual tool stock, profiles and finger definition.
    catalogs = [press_data.get(k) for k in ("tooling.json", "fingers.json")] if catalog else "bundled"
    with open(__file__, "rb") as stream:
        addin = hashlib.sha256(stream.read()).hexdigest()
    inputs = [engine_label, addin, source, dict(model_data, metadata=meta), reference,
              catalogs, options, {k: v for k, v in os.environ.items() if k.startswith("UNFOLD_")}]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _saved_plan(path, key):
    try:
        with open(path, "rb") as f:
            entry = json.loads(zlib.decompress(f.read()))
        if entry["key"] == key and entry["summary"]["verified"] and entry["plan"]["completeGeometricRouteSampleClear"]:
            return entry
    except (OSError, ValueError, KeyError, TypeError, zlib.error):
        pass
    return None


def _save_verified_plan(path, key, plan, summary):
    import tempfile
    tmp = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = zlib.compress(bend_json_bytes({"key": key, "plan": plan, "summary": summary}), 1)
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False) as f:
            tmp = f.name
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        pass  # A read-only or full cache must never prevent the export.
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _tooling_command(node, unfold_dir, model, options, catalog, out):
    tool = os.path.join(unfold_dir, "tools", "check_tooling_rules.mjs")
    if not os.path.isfile(tool):
        return None
    args = [node, tool, "--model", model, "--options", options, "--output", out]
    if catalog:
        args += ["--catalog", catalog]
    return args


def _preflight_tooling(runner, node, unfold_dir, model, options, catalog, work, decisions, pending=None):
    out = os.path.join(work, "rules-" + os.path.basename(model))
    args = _tooling_command(node, unfold_dir, model, options, catalog, out)
    if not args:
        return None
    if pending:
        job, original = pending
        # Side repair can rewrite the model between the two checks. Never use rules
        # computed on the old geometry, even if the bend IDs stayed the same.
        with open(model, "rb") as stream:
            same_model = stream.read() == original
        if same_model:
            try:
                code, _, _ = runner.wait(job, 30)
            except Exception as error:
                if "timed out" not in str(error).lower():
                    raise
                job.kill()
                code, _, _ = runner(args, 30)
        else:
            job.kill()
            code, _, _ = runner(args, 30)
    else:
        code, _, _ = runner(args, 30)
    if code in (0, 2) and os.path.isfile(out):
        with open(out, encoding="utf-8") as f:
            result = json.load(f)
        decisions[model] = result.get("dieRuleDecision") or {}
        if (result.get("rankedTerminalProof") or {}).get("status") == "NO_LAST_STROKE_AT_RANKED_ANGLES":
            decisions[model]["rankedTerminalProof"] = result["rankedTerminalProof"]
        if code == 2 and result.get("status") in ("TOOLING_RULES_BLOCKED", "MUTUAL_CLOSURE_BLOCKED_IN_CHECKED_SCOPE"):
            return result
    return None


def _single_alternative_pair(decision, options):
    rows = list((decision.get("byBend") or {}).values())
    punch = options.get("preferredPunchId")
    if not rows or not punch:
        return False
    punches = set.intersection(*(set(row["punchIds"]) for row in rows))
    dies = set.intersection(*(set(row["dieIds"]) for row in rows))
    return len(punches) == len(dies) == 1 and punch not in punches


def _preferred_pair_options(decision, options, timeout_s):
    """Give a legal calibrated pair a bounded amount of search work before racing other tools."""
    rows = list((decision.get("byBend") or {}).values())
    punch, die = options.get("preferredPunchId"), options.get("preferredDieId")
    if not (rows and punch and die and options.get("toolingSelection")):
        return None
    if any(punch not in row["punchIds"] or die not in row["dieIds"] for row in rows):
        return None
    # The search can visit up to three states and eight transitions per bend.
    # The wall timeout is an outer safeguard, not the quick pass's 10 s ranking cutoff.
    bends = len(rows)
    return dict(options, punchId=punch, dieId=die, preferredPairOnly=True, stopAtFirstClear=True,
                experimentalFallback=False, experimentalAdvancedSearch=False,
                maxStates=min(options["maxStates"], max(8, 3 * bends)),
                maxTransitions=min(options["maxTransitions"], max(24, 8 * bends)),
                timeBudgetMs=int(timeout_s * 1000))


def plan_bend_sequence(bend_data, settings, runner=None, keep_artifacts=None, press_resolver=None,
                       press_data=None, prepare_export=None, step_during_search=False):
    """Run the unfold 3D planner on the exported graph and embed ``unfoldPlan``.

    The press only applies the embedded plan; it never runs the planner.
    Returns a short summary dict; raises on failure (export continues without plan).
    """
    import shutil
    import tempfile
    if keep_artifacts is None:
        keep_artifacts = runner is None  # injected test runners must not overwrite last-plan
    runner = _timing_runner(runner or _run_process, prepare_export if step_during_search else None)
    folded = _directions_from_folded_body(bend_data)
    # Split hinges (one CAD bend in several coaxial spans) are folded as one
    # continuous stroke: the importer merges the spans and their tabs.
    split_hinge = any(n > 1 for n in _operation_relation_counts(bend_data))
    unfold_dir = _resolve_unfold_dir(settings)
    engine_label = _unfold_engine_label(settings)
    if not os.path.isfile(os.path.join(unfold_dir, "tools", "plan_sequence.mjs")):
        raise Exception(f"unfold planner not found: {engine_label}")
    node = BUNDLED_NODE if os.path.isfile(BUNDLED_NODE) else shutil.which("node")
    if not node:
        raise Exception("node not found on PATH")
    work = tempfile.mkdtemp(prefix="bendcnc-plan-")
    previous_processes = os.environ.get("UNFOLD_PLANNER_PROCESSES")
    try:
        src = os.path.join(work, "part.bend")
        model = os.path.join(work, "model.json")
        options = os.path.join(work, "options.json")
        plan_path = os.path.join(work, "plan.json")
        payload = dict(bend_data)
        # The planner works from the exported graph (signedSweepDegrees); the
        # embedded STEP is only for viewers and the press.
        payload.pop("unfoldPlan", None)
        payload.pop("stepModel", None)
        reference = payload.pop("foldedReferenceMesh", None)
        reference_path = os.path.join(work, "reference-mesh.json")
        if reference:
            with open(reference_path, "w", encoding="utf-8") as f:
                json.dump(reference, f)
        write_bend_file(payload, src)
        importer = os.path.join(unfold_dir, "engine", "import_bend_package.py")
        base, (code, out, err) = _import_with_unfold_python(
            settings, runner, [importer, "--bend", src, "--output", model],
            None if step_during_search else prepare_export)
        python = base[0]
        if code != 0 and "ambiguous-bend-sign" in (out + err):
            code, out, err = runner(base + ["--sign-convention", "direction-child"], 120)
        if code != 0:
            raise Exception("3D model import failed: " + _english_tool_error(err or out))
        initial_shape = None
        if callable(press_data):
            if reference and not folded and not settings.get("planCacheDir"):
                # Direction repair always checks this exact merged model first.
                # The registration does not depend on the tooling being read.
                initial_shape = _spawn_final_shape(runner, node, unfold_dir, model, reference_path, work,
                                                   include_input=True)
            press_data = press_data()
        if press_data is None:
            try:
                press_data = fetch_press_data(settings, work, runner, names=_PRESS_PLAN_FILES,
                                              connect_timeout=PRESS_CONNECT_TIMEOUT_S if press_resolver else 5,
                                              resolver=press_resolver)
            except Exception:
                press_data = {}
        try:
            press_materials = _press_materials_from_text(press_data.get("materials.json"))
        except Exception:
            press_materials = None
        plan_opts = unfold_plan_options(bend_data, press_materials or _load_hmi_materials(),
                                        settings.get("plannerMode", "lite"))
        if settings.get("allowFlangeFallback") is True:
            plan_opts["toolingSelection"]["allowFlangeFallback"] = True
        request_key = plan_opts.pop("_planRequestKey")
        local_settings = press_local_settings_text(press_data.get("local-settings.json"))
        plan_opts["maxUnsupportedEndMm"] = press_side_tolerance_mm(local_settings)
        upper_mm = press_upper_finger_min_flange_mm(local_settings)
        if upper_mm > 0:
            plan_opts["backgauge"]["upperFingerMinFlangeMm"] = upper_mm
        # Optional overrides (settings.json): planAdvancedBudgetS, planTimeoutS. Defaults unchanged.
        run_timeout = PLAN_RUN_TIMEOUT_S
        try:
            advanced_s = float(settings.get("planAdvancedBudgetS") or 0)
            if advanced_s > 0:
                plan_opts["experimentalAdvancedBudgetMs"] = int(advanced_s * 1000)
                run_timeout = max(run_timeout, int(2 * advanced_s))
            if float(settings.get("planTimeoutS") or 0) > 0:
                run_timeout = int(float(settings["planTimeoutS"]))
        except (TypeError, ValueError):
            pass
        with open(options, "w", encoding="utf-8") as f:
            # Design-ranked groups get a short budget each so a hard part falls
            # back to the full-catalog search quickly instead of 3 x the full limit.
            quick_options = dict(plan_opts, stopAtFirstClear=True, **QUICK_PASS_OPTIONS)
            if split_hinge and reference and getattr(runner, "spawn", None):
                quick_options["probeRankedTerminal"] = True
            json.dump(quick_options, f)
        try:
            catalog = _write_press_catalog(press_data, work)
        except Exception:
            catalog = None
        tooling_source = "press" if catalog else "local"
        split_model = os.path.join(work, "model-spans.json")
        span_args = [python, importer, "--bend", src, "--output", split_model, "--no-merge-split-hinges"]
        span_import = None
        # Native, signed inputs cannot be rewritten by the direction repair.
        # For an uncalibrated race, build the independent spans while checking
        # the normal model's tooling and reference.
        if (split_hinge and folded and reference and not settings.get("planCacheDir")
                and not (plan_opts.get("preferredPunchId") and plan_opts.get("preferredDieId"))
                and getattr(runner, "spawn", None)):
            try:
                span_import = runner.spawn(span_args)
            except OSError:
                pass  # The normal sequential import remains available.

        def import_spans():
            nonlocal span_import
            if span_import is None:
                return runner(span_args, 120)
            job, span_import = span_import, None
            try:
                return runner.wait(job, 120)
            finally:
                job.kill()

        cache_path = cache_key = model_data = None
        # Normal exports are one-off: fingerprint and store a plan only when
        # an installation explicitly configures a reusable plan directory.
        cache_dir = settings.get("planCacheDir")
        # Development checkouts can change between two runs despite the same git HEAD.
        if cache_dir and reference and "v6-sha256:" in engine_label:
            with open(model, encoding="utf-8") as f:
                model_data = json.load(f)
            cache_key = _plan_cache_key(model_data, payload, reference, press_data, catalog, plan_opts, engine_label)
            part = str((payload.get("part") or {}).get("name") or (payload.get("part") or {}).get("fileName") or "")
            cache_path = os.path.join(cache_dir, hashlib.sha256(part.encode()).hexdigest() + ".z")
            with _timed("Looking up previously verified sequence"):
                saved = _saved_plan(cache_path, cache_key)
            if saved:
                plan = saved["plan"]
                plan.update(modelPath=model, modelSource=model_data["metadata"])
                assign_finger_r(bend_data, plan)
                bend_data["unfoldPlan"] = plan
                with open(plan_path, "w", encoding="utf-8") as f:
                    json.dump(plan, f)
                timing_step("Reused verified sequence and CAD for identical inputs", 0)
                return saved["summary"]
        # Fix bend sides the CAD body contradicts before planning, so the search
        # is spent on the right part (and Qt/press get the corrected directions).
        pending_rules = None
        if (reference and not folded and split_hinge and getattr(runner, "spawn", None)
                and (os.cpu_count() or 1) >= 4):
            # Run the bounded tool proof alongside registration to CAD. Its input
            # is an immutable snapshot because CAD registration may repair bend sides.
            with open(model, "rb") as stream:
                original = stream.read()
            snapshot = os.path.join(work, "precheck-model.json")
            with open(snapshot, "wb") as stream:
                stream.write(original)
            rule_args = _tooling_command(node, unfold_dir, snapshot, options, catalog,
                                         os.path.join(work, "rules-" + os.path.basename(model)))
            if rule_args:
                try:
                    pending_rules = runner.spawn(rule_args), original
                except OSError:
                    pass
        side_fixes = []
        if reference and not folded:
            if initial_shape:
                _collect_final_shape(runner, initial_shape, 300, _folded_shape_key(model, reference_path))
            side_fixes = _correct_bend_sides(runner, node, unfold_dir, python, importer, payload,
                                             bend_data, src, model, reference_path, work)
            side_fixes += _resolve_open_sides(runner, node, unfold_dir, python, importer, payload,
                                              bend_data, src, model, reference_path, work)
        # A trusted CAD bend table can fail a necessary tooling condition before
        # any race, CAD registration, worker or tooling enumeration is started.
        split_model = os.path.join(work, "model-spans.json")
        decisions = {}
        merged_rule_block = None
        prior_shape = _known_folded_shape(runner, model, reference_path) if reference else None
        checked_input = (runner.input_validation_checks.get(_folded_shape_key(model, reference_path))
                         if reference and prior_shape and runner.input_validation_checks else None)
        if folded or not reference or (prior_shape or {}).get("pass") is True:
            blocked = _preflight_tooling(runner, node, unfold_dir, model, options, catalog, work, decisions,
                                         **({"pending": pending_rules} if pending_rules else {}))
            if blocked and split_hinge:
                scode, span_out, span_err = import_spans()
                if scode == 0:
                    split_block = _preflight_tooling(runner, node, unfold_dir, split_model, options, catalog, work, decisions)
                    if split_block is None:
                        blocked = None
                        model, split_hinge, cache_path = split_model, False, None
                        prior_shape = checked_input = None
                    else:
                        blocked["perSpanPrecheck"] = {"status": split_block["status"],
                                                       "reason": split_block.get("reason"),
                                                       "diagnostics": split_block.get("diagnostics")}
                else:
                    if (folded and blocked.get("status") == "TOOLING_RULES_BLOCKED"
                            and _span_intervals_rejected(span_err or span_out)):
                        # The alternative model cannot represent this material. Verify the
                        # merged rule decision once with the full catalog and retain its
                        # CAD and machine diagnostics. No retry of this same span import.
                        merged_rule_block = blocked
                        split_hinge = False
                    blocked = None
            if blocked:
                blocked.update(planRequestKey=request_key, plannerEngine=engine_label)
                if prior_shape:
                    blocked["finalShapeCheck"] = dict(prior_shape, finalStateSource="allBendsComplete")
                bend_data["unfoldPlan"] = blocked
                with open(plan_path, "w", encoding="utf-8") as f:
                    json.dump(blocked, f)
                return {"strokes": 0, "verified": False, "status": blocked["status"], "tooling": tooling_source,
                        "dieNotes": [], "shapeNotes": [], "sideToleranceNotes": [],
                        "failure": _plan_failure(blocked, {}), "flatRebuilt": False}
        # The fully folded model gives the same final-shape result as a complete clear
        # route, so check it alongside the search instead of after it (about 20 s).
        shape_prefetch = None if prior_shape or merged_rule_block else _spawn_final_shape(
            runner, node, unfold_dir, model, reference_path if reference else None, work)
        planner = os.path.join(unfold_dir, "tools", "plan_sequence.mjs")
        # Pass 1: design-ranked die groups (opening/radius match thickness and
        # radius). Pass 2 only if none gives a verified route: the full catalog
        # with tool changes, which does not check die opening.
        selection = plan_opts.get("toolingSelection") or {}
        fast_opts = {k: v for k, v in plan_opts.items() if k != "toolingSelection"}
        # Once a verified route exists, search a cheaper one for 20 s only (not the whole budget).
        fast_opts["settleAfterCompleteMs"] = FULL_PASS_SETTLE_MS
        for key in ("preferredPunchId", "preferredDieId"):
            if selection.get(key):
                fast_opts[key] = selection[key]
        # Flange/angle/V-t rules stay hard in the full pass (preferred die exempt
        # from V/t): a short flange that only fits the 8 mm die must not search others.
        if selection:
            fast_opts["dieRules"] = {k: v for k, v in selection.items()
                                     if k not in ("preferredPunchId", "preferredDieId", "maxPlans")}
        fast_options = os.path.join(work, "options-full-catalog.json")
        with open(fast_options, "w", encoding="utf-8") as f:
            json.dump(fast_opts, f)
        # Full-catalog variants as separate processes (same priority as the planner's own order).
        variant_options = []
        merged_proof_options = None
        for name, extra in (("original", {"experimentalFallback": False}),
                            ("expanded", {"experimentalOnly": "expanded"}),
                            ("advanced", {"experimentalOnly": "advanced"})):
            if name == "advanced" and split_hinge and decisions.get(model, {}).get("rankedTerminalProof"):
                extra["speculateTerminalAccess"] = True
            path = os.path.join(work, f"options-full-{name}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(dict(fast_opts, **extra), f)
            variant_options.append((name, path))
            proof = decisions.get(model, {}).get("rankedTerminalProof")
            if name == "advanced" and split_hinge and proof and proof.get("inputProofSha256"):
                # Independent-span and repaired models never inherit this terminal proof.
                # The CLI also checks its model, catalog and support-policy fingerprint.
                merged_proof_options = os.path.join(work, "options-merged-advanced.json")
                with open(merged_proof_options, "w", encoding="utf-8") as f:
                    json.dump(dict(fast_opts, rankedTerminalProof=proof, **extra), f)

        def spawn_full(model_path, out_path, prestarted=None, names=None, check_reference=False):
            stem = os.path.splitext(out_path)[0]
            variants = [(name, plan_args_for(model_path, opt, f"{stem}.{name}.json"), f"{stem}.{name}.json")
                        for name, opt in variant_options if names is None or name in names]
            if check_reference:
                for _, args, _ in variants:
                    args += ["--reference", reference_path]
            return _RacedPlanJob(runner.spawn, variants, out_path, prestarted)
        # The planner checks the bend table against the CAD body once, on the first run.
        validate = {"pending": bool(reference) and not folded}

        def plan_args_for(model_path, opt_path, out_path):
            if merged_proof_options and model_path == model and opt_path.endswith("options-full-advanced.json"):
                opt_path = merged_proof_options
            args = [node, planner, "--model", model_path, "--options", opt_path, "--output", out_path]
            if catalog:
                args += ["--catalog", catalog]
            return args

        def plan_with(model_path, quick_only=False):
            if quick_only:
                return plan_quick(model_path)
            if getattr(runner, "spawn", None):
                return plan_parallel(model_path)
            return plan_sequential(model_path)

        def plan_quick(model_path):
            plan_args = plan_args_for(model_path, options, plan_path)
            if validate["pending"]:
                plan_args += ["--reference", reference_path]
                validate["pending"] = False
            code, out, err = runner(plan_args, run_timeout)
            clear = False
            if code == 0 and os.path.isfile(plan_path):
                with open(plan_path, "r", encoding="utf-8") as f:
                    clear = bool(json.load(f).get("completeGeometricRouteSampleClear"))
            return code, out, err, clear

        def plan_parallel(model_path):
            if merged_rule_block and model_path == model:
                args = plan_args_for(model_path, dict(variant_options)["original"], plan_path)
                code, out, err = runner(args, run_timeout)
                if code == 2 and os.path.isfile(plan_path):
                    with open(plan_path, encoding="utf-8") as stream:
                        confirmation = json.load(stream)
                    if (confirmation.get("status") == "TOOLING_RULES_BLOCKED" and
                            confirmation.get("dieRuleDecision") == merged_rule_block["dieRuleDecision"]):
                        return code, out, err, False
            # Full-catalog pass runs alongside the quick design-ranked pass; it is
            # dropped when the quick pass already gives a verified route.
            full_path = os.path.join(work, "plan-full.json")
            if os.path.isfile(full_path):
                os.remove(full_path)
            # Started only after the quick pass: the searches are memory-bound and
            # wall-clock budgeted, so overlapping them slowed both (Assem1: 184 s
            # overlapped vs 134 s one after the other, and a worse route).
            job = None
            quick_args = plan_args_for(model_path, options, plan_path)
            if validate["pending"]:
                # The quick pass checks the bend table against the CAD body; a mismatch
                # skips the full-catalog search below.
                quick_args += ["--reference", reference_path]
                validate["pending"] = False
            # The advanced variant (rule-filtered dies, tool-continuity search) starts
            # with the quick pass: the original search fails on many parts and only
            # adds its budget before advanced (Clamp SM: 64 s quick + 120 s original).
            stem = os.path.splitext(full_path)[0]
            adv_path = f"{stem}.advanced.json"
            adv_opt = dict(variant_options)["advanced"]
            early_adv = runner.spawn(plan_args_for(model_path, adv_opt, adv_path))
            try:
                rank_budget = QUICK_PASS_OPTIONS["timeBudgetMs"] / 1000 if selection else 0
                race = _QuickOrAdvancedJob(runner.spawn(quick_args), early_adv, adv_path, plan_path,
                                           run_timeout, ranked_budget_s=rank_budget)
                code, out, err = runner.wait(race, run_timeout)
                if race.advanced_won:
                    early_adv = None
                    os.replace(adv_path, plan_path)
                    return code, out, err, True
                if code == INPUT_MISMATCH_EXIT:
                    return code, out, err, False
                if code == 0 and os.path.isfile(plan_path):
                    with open(plan_path, "r", encoding="utf-8") as f:
                        if json.load(f).get("completeGeometricRouteSampleClear"):
                            return code, out, err, True
                job = spawn_full(model_path, full_path, {"advanced": early_adv})
                early_adv = None
                code, out, err = runner.wait(job, run_timeout)
                clear = False
                if os.path.isfile(full_path):
                    os.replace(full_path, plan_path)
                    if code == 0:
                        with open(plan_path, "r", encoding="utf-8") as f:
                            clear = bool(json.load(f).get("completeGeometricRouteSampleClear"))
                return code, out, err, clear
            finally:
                if early_adv is not None:
                    early_adv.kill()
                if job is not None:
                    job.kill()

        def plan_sequential(model_path):
            code = None
            for opt_path in (options, fast_options):
                plan_args = [node, planner, "--model", model_path, "--options", opt_path, "--output", plan_path]
                if catalog:
                    plan_args += ["--catalog", catalog]
                if validate["pending"]:
                    plan_args += ["--reference", reference_path]
                    validate["pending"] = False
                code, out, err = runner(plan_args, run_timeout)
                if code == INPUT_MISMATCH_EXIT:
                    return code, out, err, False
                if code == 0 and os.path.isfile(plan_path):
                    with open(plan_path, "r", encoding="utf-8") as f:
                        if json.load(f).get("completeGeometricRouteSampleClear"):
                            return code, out, err, True
            return code, out, err, False

        # Split hinges: the merged bank's full-catalog search can run ~15 min and
        # fail while the per-span model clears in ~2-3 min (DCU Board Mount). Try
        # the merged model's quick pass only; the full merged search is the last resort.
        merged_full_deferred = bool(split_hinge)
        # Planner worker threads are sized per process from the PC's cores; tell it how
        # many planners run at once so they do not oversubscribe the CPU.
        os.environ["UNFOLD_PLANNER_PROCESSES"] = "5" if split_hinge else "4"
        # Split hinges: the merged full-catalog pass is the last resort but the slowest
        # (Part 001: quick passes fail for ~250 s first). Start it now so it overlaps
        # them; its result is still used only where the sequential order would use it.
        early_full = early_quick = lead_result = None
        reused_input = None
        ranked_terminal_used = False
        merged_quick_path = os.path.join(work, "plan-merged-quick.json")
        folded_checks = {}
        span_shape = None
        chosen_shape = None

        def target_shape(path):
            nonlocal prior_shape, shape_prefetch, span_shape
            if path not in folded_checks:
                if path == split_model and span_shape is not None:
                    shape = _collect_final_shape(runner, span_shape, run_timeout,
                                                 _folded_shape_key(path, reference_path))
                    span_shape = None
                    if shape.get("status") in ("MATCH", "MISMATCH"):
                        folded_checks[path] = shape
                        return shape
                if path == model and shape_prefetch is not None:
                    prior_shape = _collect_final_shape(runner, shape_prefetch, run_timeout)
                    shape_prefetch = None
                folded_checks[path] = (prior_shape if path == model and prior_shape else
                                       _verify_final_shape(runner, node, unfold_dir, path, None,
                                                           reference_path if reference else None, work))
            return folded_checks[path]

        def try_first(job, path, seconds, preferred=False, require_input_validation=False):
            nonlocal prior_shape, shape_prefetch, model_data
            deadline = time.monotonic() + min(run_timeout, seconds)
            idle = getattr(runner, "idle", None) or (lambda: time.sleep(0.05))
            try:
                while job.poll() is None and time.monotonic() < deadline:
                    idle()
                if job.poll() != 0 or not os.path.isfile(path):
                    return None
                with open(path, encoding="utf-8") as f:
                    candidate = json.load(f)
                if not candidate.get("completeGeometricRouteSampleClear"):
                    return None
                if require_input_validation and (candidate.get("inputValidation") or {}).get("status") != "INPUT_CONSISTENT":
                    return None
                if preferred:
                    stages = candidate.get("stages") or []
                    if not stages or not (candidate.get("toolingPreference") or {}).get("applied"):
                        return None
                    if any((s.get("config") or {}).get("punchId") != plan_opts["preferredPunchId"]
                           or (s.get("config") or {}).get("dieId") != plan_opts["preferredDieId"] for s in stages):
                        return None
                if model_data is None:
                    with open(model, encoding="utf-8") as f:
                        model_data = json.load(f)
                amounts = ((candidate.get("stages") or [{}])[-1]).get("to") or {}
                if not model_data.get("bends") or not all(amounts.get(b["id"]) == 1 for b in model_data["bends"]):
                    return None
                if not _accepted_folded_shape(target_shape(model), rule_mismatch_warnings(bend_data)):
                    return None
                result = runner.wait(job, run_timeout)
                os.replace(path, plan_path)
                return result
            except BaseException:
                job.kill()
                raise

        decision = decisions.get(model, {})
        preferred_options = _preferred_pair_options(decision, plan_opts, run_timeout)
        if (preferred_options and reference and (folded or (prior_shape or {}).get("status") == "MATCH")
                and getattr(runner, "spawn", None)):
            path = os.path.join(work, "options-preferred-pair.json")
            output = os.path.join(work, "plan-preferred-pair.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(preferred_options, f)
            os.environ["UNFOLD_PLANNER_PROCESSES"] = "1"
            args = plan_args_for(model, path, output)
            if validate["pending"]:
                args += ["--reference", reference_path]
            preferred_job = runner.spawn(args)
            try:
                lead_result = try_first(preferred_job, output, run_timeout, preferred=True)
            finally:
                preferred_job.kill()
            os.environ["UNFOLD_PLANNER_PROCESSES"] = "5" if split_hinge else "4"
            if not lead_result and merged_full_deferred and not validate["pending"]:
                args = plan_args_for(model, options, merged_quick_path)
                early_quick = runner.spawn(args)

        if merged_full_deferred and getattr(runner, "spawn", None):
            if not lead_result:
                single_pair = folded and _single_alternative_pair(decision, plan_opts)
                ranked_block = decision.get("rankedTerminalProof")
                os.environ["UNFOLD_PLANNER_PROCESSES"] = "2" if ranked_block else ("1" if single_pair else "8")
                early_full_path = os.path.join(work, "plan-merged-full-early.json")
                early_full = spawn_full(model, early_full_path, names=("advanced",),
                                        check_reference=bool(ranked_block and validate["pending"] and not checked_input))
                if single_pair:
                    # Measured at 34 s alone vs 62 s contending with three other processes.
                    # This bounds the head start. A slower search keeps running.
                    lead_result = try_first(early_full, early_full_path, 40)
                    if lead_result:
                        early_full = None
            os.environ["UNFOLD_PLANNER_PROCESSES"] = "8"

        def kill_early_full():
            if early_full is not None:
                early_full.kill()
        # Split hinges with a spawning runner: the per-span quick and full passes
        # run alongside the merged quick pass (wall time ~max instead of the sum).
        split_model = os.path.join(work, "model-spans.json")
        split_jobs = []
        span_intervals_rejected = False
        if not lead_result and split_hinge and getattr(runner, "spawn", None):
            scode, stdout, stderr = import_spans()
            span_intervals_rejected = scode != 0 and _span_intervals_rejected(stderr or stdout)
            # The retained span geometry must be proven invalid and every last
            # stroke of the merged ranked searches ruled out. A complete advanced
            # route still has to pass every stage, transfer and the CAD check.
            if (span_intervals_rejected and early_full is not None and early_quick is None
                    and reference and decision.get("rankedTerminalProof")):
                lead_result = try_first(early_full, early_full_path, run_timeout,
                                        require_input_validation=validate["pending"] and not checked_input)
                if lead_result:
                    early_full = None
                    reused_input = checked_input
                    ranked_terminal_used = True
            if scode == 0:
                if reference and not validate["pending"]:
                    span_shape = _spawn_final_shape(runner, node, unfold_dir, split_model,
                                                    reference_path, work, per_span=True)
                path = os.path.join(work, "plan-spans-quick.json")
                split_jobs.append((runner.spawn(plan_args_for(split_model, options, path)), path))
                path = os.path.join(work, "plan-spans-full.json")
                # The two quick passes stay bounded. The independent-span
                # advanced solver checks every sample of each additional
                # stroke and can use the cores left free by those passes.
                share = os.environ["UNFOLD_PLANNER_PROCESSES"]
                try:
                    os.environ["UNFOLD_PLANNER_PROCESSES"] = "3"
                    split_jobs.append((spawn_full(split_model, path, names=("advanced",)), path))
                finally:
                    os.environ["UNFOLD_PLANNER_PROCESSES"] = share

        def kill_split_jobs():
            for job, _ in split_jobs:
                job.kill()

        def race_split():
            nonlocal chosen_shape
            # Merged quick + span quick + span full together; the first verified route wins
            # and the rest are killed (DCU Board Mount: span full clears at ~60 s while
            # both quick passes run their whole ~130 s budget and fail).
            merged = merged_quick_path
            jobs = [(early_quick or runner.spawn(plan_args_for(model, options, merged)), merged, model)]
            jobs += [(job, path, split_model) for job, path in split_jobs]
            split_jobs.extend((job, path) for job, path, _ in jobs[:1])
            # The merged full race (advanced inside) joins too: on Twister its advanced
            # route (1 change, CAD match) cleared at ~95 s, but the span route won
            # (5 changes, final shape 3.5 mm off) because merged full was never polled.
            if early_full is not None:
                jobs.insert(1, (early_full, early_full_path, model))
            idle = getattr(runner, "idle", None) or (lambda: time.sleep(0.2))
            results = {}
            provisional = None
            waiting_for_preferred = None
            warnings = rule_mismatch_warnings(bend_data)

            def take(entry):
                nonlocal chosen_shape
                rcode, rout, rerr, path, path_model, chosen_shape = entry
                kill_split_jobs()
                os.replace(path, plan_path)
                return rcode, rout, rerr, True, path_model

            started = time.time()
            second_round = False
            while True:
                if len(results) == len(jobs):
                    if second_round:
                        break
                    # No verified route from the advanced searches: the remaining
                    # full-catalog variants of both models.
                    second_round = True
                    for model_path, name in ((model, "plan-merged-full-rest.json"),
                                             (split_model, "plan-spans-full-rest.json")):
                        path = os.path.join(work, name)
                        job = spawn_full(model_path, path, names=("original", "expanded"))
                        jobs.append((job, path, model_path))
                        split_jobs.append((job, path))
                for job, path, model_path in jobs:
                    if path in results or job.poll() is None:
                        continue
                    rcode, rout, rerr = runner.wait(job, run_timeout)
                    ok = False
                    if rcode == 0 and os.path.isfile(path):
                        with open(path, "r", encoding="utf-8") as f:
                            candidate = json.load(f)
                            ok = bool(candidate.get("completeGeometricRouteSampleClear"))
                    results[path] = (rcode, rout, rerr, ok, model_path)
                    if ok:
                        shape = None
                        if reference:
                            with open(model_path, encoding="utf-8") as f:
                                ids = [b["id"] for b in json.load(f)["bends"]]
                            actual = ((candidate.get("stages") or [{}])[-1]).get("to") or {}
                            shape = (target_shape(model_path) if ids and all(actual.get(i) == 1 for i in ids)
                                     else _verify_final_shape(runner, node, unfold_dir, model_path, path, reference_path, work))
                        entry = (rcode, rout, rerr, path, model_path, shape)
                        if reference and not _accepted_folded_shape(shape, warnings):
                            provisional = provisional or entry
                            # If neither fully folded interpretation can pass CAD, keep the
                            # geometric route for the diagnostic and avoid further searches.
                            if all(target_shape(m).get("status") == "MISMATCH" and
                                   not _accepted_folded_shape(target_shape(m), warnings) for m in (model, split_model)):
                                return take(provisional)
                            continue
                        if early_quick and path != merged and merged not in results and not (
                                candidate.get("toolingPreference") or {}).get("applied"):
                            waiting_for_preferred = waiting_for_preferred or entry
                            continue
                        return take(entry)
                if waiting_for_preferred and merged in results:
                    return take(waiting_for_preferred)
                if time.time() - started > run_timeout:
                    break
                idle()
            if waiting_for_preferred or provisional:
                return take(waiting_for_preferred or provisional)
            kill_split_jobs()
            rcode, rout, rerr, _, _ = results.get(merged) or (1, "", "planner timed out")
            if os.path.isfile(merged):
                os.replace(merged, plan_path)
            return rcode, rout, rerr, False, model

        raced = bool(split_jobs) and not validate["pending"]
        if lead_result:
            code, out, err = lead_result
            clear, planned_model = True, model
        elif raced:
            code, out, err, clear, planned_model = race_split()
            split_jobs.clear()
        elif early_quick:
            code, out, err = runner.wait(early_quick, run_timeout)
            clear = code == 0 and _RacedPlanJob._clear(None, merged_quick_path)
            if os.path.isfile(merged_quick_path):
                os.replace(merged_quick_path, plan_path)
            planned_model = model
        else:
            code, out, err, clear = plan_with(model, quick_only=merged_full_deferred)
            planned_model = model
        rebuild = None
        if code == INPUT_MISMATCH_EXIT and os.path.isfile(plan_path):
            with open(plan_path, "r", encoding="utf-8") as f:
                plan = json.load(f)
            if _has_fusion_flat_pattern(bend_data):
                # The flat pattern is Fusion's own: a mismatch is an exporter bug, not
                # something to paper over by rebuilding a different flat.
                failure = _plan_failure(plan, {})
                failure["exporterBug"] = True
                # The planner's own hint (recreate the flat pattern) does not apply here.
                failure["fix"] = "Report this part; the exported bend table is wrong."
                failure["lines"] = [line.split(" Recreate the flat pattern")[0]
                                    for line in failure.get("lines") or []] + [
                    "Exporter bug: the exported bend table does not match the folded 3D body "
                    "although the design has a flat pattern. Nothing was planned; please report this part."]
                kill_split_jobs()
                kill_early_full()
                return {"strokes": 0, "verified": False, "status": plan.get("status", "INPUT_MISMATCH"),
                        "tooling": tooling_source, "dieNotes": [], "shapeNotes": [],
                        "failure": failure, "flatRebuilt": False}
            # No Fusion flat pattern: rebuild it from the 3D body; the planner re-checks it.
            kill_split_jobs()
            kill_early_full()
            rebuild = _reconstruct_flat(runner, node, unfold_dir, model, reference_path, work)
            if rebuild.get("status") == "RECONSTRUCTED":
                validate["pending"] = True
                planned_model = rebuild["model"]
                code, out, err, clear = plan_with(planned_model)
                if code == INPUT_MISMATCH_EXIT and os.path.isfile(plan_path):
                    with open(plan_path, "r", encoding="utf-8") as f:
                        plan = json.load(f)
            if code == INPUT_MISMATCH_EXIT:
                # Nothing is embedded: a route for a different part must not reach the press.
                failure = _plan_failure(plan, {})
                failure["lines"] = list(failure.get("lines") or []) + [_rebuild_line(rebuild)]
                return {"strokes": 0, "verified": False, "status": plan.get("status", "INPUT_MISMATCH"),
                        "tooling": tooling_source, "dieNotes": [], "shapeNotes": [],
                        "failure": failure, "flatRebuilt": False}
        rebuilt = bool(rebuild and rebuild.get("status") == "RECONSTRUCTED")
        if not clear and split_jobs and not rebuilt and code != INPUT_MISMATCH_EXIT:
            try:
                for job, path in split_jobs:
                    code2, out2, err2 = runner.wait(job, run_timeout)
                    if code2 == 0 and os.path.isfile(path):
                        with open(path, "r", encoding="utf-8") as f:
                            ok = bool(json.load(f).get("completeGeometricRouteSampleClear"))
                        if ok:
                            # Windows: the file must be closed before it can be replaced.
                            os.replace(path, plan_path)
                            code, out, err, clear = code2, out2, err2, True
                            planned_model = split_model
                            break
            finally:
                kill_split_jobs()
        elif split_jobs:
            kill_split_jobs()
        elif not clear and split_hinge and not rebuilt and not raced and not span_intervals_rejected:
            # One continuous bank over a split hinge can hit the material between
            # spans: fold each span as its own stroke (same CAD bend).
            split_model = os.path.join(work, "model-spans.json")
            scode, _, _ = runner([python, importer, "--bend", src, "--output", split_model,
                                  "--no-merge-split-hinges"], 120)
            if scode == 0:
                first = None
                if os.path.isfile(plan_path):
                    with open(plan_path, "rb") as f:
                        first = f.read()
                code2, out2, err2, clear = plan_with(split_model)
                if clear:
                    code, out, err = code2, out2, err2
                    planned_model = split_model
                elif first is not None:
                    with open(plan_path, "wb") as f:
                        f.write(first)
        if (not clear and early_full is not None and planned_model == model
                and code != INPUT_MISMATCH_EXIT and not rebuilt):
            code2, out2, err2 = runner.wait(early_full, run_timeout)
            if code2 == 0 and os.path.isfile(early_full_path):
                with open(early_full_path, "r", encoding="utf-8") as f:
                    ok = bool(json.load(f).get("completeGeometricRouteSampleClear"))
                if ok:
                    os.replace(early_full_path, plan_path)
                    code, out, err, clear = code2, out2, err2, True
        kill_early_full()
        if not clear and merged_full_deferred and planned_model == model and code != INPUT_MISMATCH_EXIT:
            code, out, err, clear = plan_with(model)
        if code not in (0, 2) or not os.path.isfile(plan_path):
            raise Exception("Sequence planner failed: " + _english_tool_error(err or out))
        with open(plan_path, "r", encoding="utf-8") as f:
            plan = json.load(f)
        plan["planRequestKey"] = request_key
        plan["plannerEngine"] = engine_label
        if reused_input and (plan.get("inputValidation") or {}).get("status") == "NO_REFERENCE":
            plan["inputValidation"] = reused_input
        if ranked_terminal_used:
            plan.setdefault("diagnostics", {})["rankedTerminalProof"] = decision["rankedTerminalProof"]
        shape = chosen_shape
        if ((shape_prefetch is not None or prior_shape) and code == 0 and planned_model == model
                and plan.get("completeGeometricRouteSampleClear")):
            if model_data is None or cache_path is None:
                with open(planned_model, encoding="utf-8") as f:
                    model_data = json.load(f)
            actual = ((plan.get("stages") or [{}])[-1]).get("to") or {}
        else:
            actual = {}
        if (shape is None and actual and model_data and model_data.get("bends")
                and all(actual.get(b["id"]) == 1 for b in model_data["bends"])):
            shape = dict(prior_shape) if prior_shape else _collect_final_shape(runner, shape_prefetch, run_timeout)
            if shape.get("status") == "CHECK_FAILED":
                shape = None
            else:
                shape["finalStateSource"] = "allBendsComplete"
        if shape is None:
            shape = _verify_final_shape(runner, node, unfold_dir, planned_model, plan_path,
                                        reference_path if reference else None, work)
        if side_fixes:
            shape["sideCorrections"] = side_fixes
        rule_lines = rule_mismatch_warnings(bend_data)
        # A different rule changes flange sizes, not the bends: when every flange lands
        # (no bend blamed, fully folded), the size difference is the expected one.
        if shape.get("status") == "MISMATCH" and _accepted_folded_shape(shape, rule_lines):
            shape["withinCadTolerance"] = False
            shape["pass"] = True
            shape["sizeDifferenceFromRule"] = True
        plan["finalShapeCheck"] = shape
        if rebuilt:
            plan["flatReconstruction"] = {k: v for k, v in rebuild.items() if k != "model"}
        assign_finger_r(bend_data, plan)
        bend_data["unfoldPlan"] = plan
        stages = plan.get("stages") or []
        # A collision-free route to the wrong part is not a valid plan.
        verified = code == 0 and shape.get("pass") is True
        failure = None
        if not verified:
            failure = _plan_failure(plan, shape)
            # A clear route whose only fault is the final shape has no blocked stroke:
            # a stroke preview (from rejected alternatives) would point at a non-issue.
            route_clear = code == 0 and bool(plan.get("completeGeometricRouteSampleClear"))
            if not route_clear:
                failure["lines"] = list(failure.get("lines") or []) + _preview_failure_lines(
                    runner, node, unfold_dir, planned_model, plan_path, catalog, plan, work)
        shape_notes = rule_lines + _shape_notes(shape)
        # Planner design warnings (e.g. bend zones touching at a corner without relief).
        design_warnings = ["Warning: " + str(w.get("message")) for w in
                           ((plan.get("diagnostics") or {}).get("warnings") or [])
                           if isinstance(w, dict) and w.get("message")]
        shape_notes = design_warnings + shape_notes
        if failure and design_warnings:
            failure["lines"] = design_warnings + list(failure.get("lines") or [])
        envelope = plan.get("machineCollisionGeometry")
        if verified and envelope:
            missing = [label for field, label in (("ramSections", "ram"), ("lowerBedSections", "lower bed"))
                       if not envelope.get(field)]
            if missing:
                shape_notes.append("Machine collision model: measured profiles unavailable for the " +
                                   " and ".join(missing) + ". Clearance there is unverified.")
        if rebuilt:
            shape_notes = [_rebuild_line(rebuild)] + list(shape_notes or [])
            if failure:
                failure["lines"] = [_rebuild_line(rebuild)] + list(failure.get("lines") or [])
        summary = {"strokes": len(stages), "verified": verified,
                "status": plan.get("status", ""), "tooling": tooling_source,
                "dieNotes": _plan_die_notes(plan), "shapeNotes": shape_notes,
                "sideToleranceNotes": side_tolerance_warnings(plan),
                "failure": failure, "flatRebuilt": rebuilt}
        if (cache_path and verified and not rebuilt and planned_model == model
                and plan.get("completeGeometricRouteSampleClear") and shape.get("finalStateComplete")
                and not side_fixes):
            _save_verified_plan(cache_path, cache_key, plan, summary)
        return summary
    finally:
        for child in runner.children:
            child.kill()
            child.timing_thread.join()
        if previous_processes is None:
            os.environ.pop("UNFOLD_PLANNER_PROCESSES", None)
        else:
            os.environ["UNFOLD_PLANNER_PROCESSES"] = previous_processes
        for prefetch in (locals().get("initial_shape"), locals().get("shape_prefetch"),
                         locals().get("span_shape"), locals().get("pending_rules")):
            if prefetch is None:
                continue
            try:
                prefetch[0].kill()
            except Exception:
                pass
        pending_import = locals().get("span_import")
        if pending_import is not None:
            try:
                pending_import.kill()
            except Exception:
                pass
        # Keep the last planner inputs/outputs so slow or failed plans can be reproduced.
        keep = os.path.join(tempfile.gettempdir(), "BendCNCExport", "last-plan")
        if keep_artifacts:
            try:
                shutil.rmtree(keep, ignore_errors=True)
                shutil.copytree(work, keep)
            except Exception:
                pass
        shutil.rmtree(work, ignore_errors=True)


def _has_fusion_flat_pattern(bend_data):
    """True when bend lines came from a Fusion flat pattern (not reconstructed)."""
    flat = (bend_data or {}).get("flatPattern") or {}
    return flat.get("bend_method") == "flatPatternBendLines" or flat.get("flat_body_source") not in (None, "", "none")


PREVIEW_RUN_TIMEOUT_S = 120
RECONSTRUCT_RUN_TIMEOUT_S = 120


def _reconstruct_flat(runner, node, unfold_dir, model_path, reference_path, work):
    """Rebuild bend angles/directions/bend lines from the 3D body. Never raises.

    Returns the tool report; on RECONSTRUCTED, ``model`` is the corrected model path.
    """
    try:
        tool = os.path.join(unfold_dir, "tools", "reconstruct_flat.mjs")
        if not os.path.isfile(tool):
            return {"status": "FAILED", "reason": "The flat pattern rebuild tool is not installed."}
        out_model = os.path.join(work, "model-rebuilt.json")
        report_path = os.path.join(work, "flat-rebuild.json")
        args = [node, tool, "--model", model_path, "--reference", reference_path,
                "--report", report_path, "--output", out_model]
        code, out, err = runner(args, RECONSTRUCT_RUN_TIMEOUT_S)
        if not os.path.isfile(report_path):
            return {"status": "FAILED", "reason": "The flat pattern could not be rebuilt from the 3D model: "
                    + (_english_tool_error(err or out) or "no result") + "."}
        with open(report_path, "r", encoding="utf-8") as f:
            report = json.load(f)
        if report.get("status") == "RECONSTRUCTED":
            if code != 0 or not os.path.isfile(out_model):
                return dict(report, status="FAILED",
                            reason="The flat pattern rebuild did not produce a corrected model.")
            report["model"] = out_model
        return report
    except Exception as e:
        return {"status": "FAILED", "reason": f"The flat pattern could not be rebuilt from the 3D model: {e}."}


def _rebuild_line(report):
    """One readable line about the flat pattern rebuild attempt."""
    report = report or {}
    if report.get("status") == "RECONSTRUCTED":
        summary = report.get("summary") or "no changes"
        return f"Flat pattern rebuilt from the 3D model: {summary}"
    return report.get("reason") or "The flat pattern could not be rebuilt from the 3D model."


def _blamed_bend(plan):
    """Bend id of the failing stage or of the first proven collision, else None."""
    for stage in plan.get("stages") or []:
        if isinstance(stage, dict) and stage.get("status") not in (None, "SAMPLE_CLEAR", "CLEAR") \
                and stage.get("bendId") is not None:
            return str(stage["bendId"])
    diag = plan.get("diagnostics") or {}
    witnesses = list(diag.get("collisionWitnesses") or []) + \
        [r.get("witness") for r in diag.get("rejectionExamples") or [] if isinstance(r, dict)]
    for w in witnesses:
        if isinstance(w, dict) and w.get("bendId") is not None:
            return str(w["bendId"])
    return None


def _preview_sentence(result):
    """One readable line from tools/preview_operation.mjs output."""
    label = result.get("bendLabel") or result.get("bendId") or "?"
    status = result.get("status")
    if status == "CLEAR":
        return (f"Preview of {label}: this stroke alone is clear; the conflict comes from the order "
                "or setup of the other strokes.")
    hit = result.get("collision") or {}
    point = hit.get("point") or []
    if status == "INTERFERENCE" and len(point) == 3:
        parts = hit.get("parts") or []
        what = f"{parts[0]} hits {parts[1]}" if len(parts) >= 2 else "collision"
        x, y, z = (float(v) for v in point)
        progress = hit.get("progress")
        if hit.get("phase") == "fold" and progress is not None:
            when = f"at {round(float(progress) * 100)}% of the stroke"
        else:
            when = f"during {hit.get('phase') or 'the stroke'}"
        return f"Preview of {label}: {what} at X={x:.1f} Y={y:.1f} Z={z:.1f} mm ({when})"
    reason = str(result.get("reason") or status or "unknown").replace("_", " ").lower()
    return f"Preview of {label}: stroke blocked ({reason})"


def _preview_failure_lines(runner, node, unfold_dir, model_path, plan_path, catalog, plan, work):
    """Replay the blamed stroke alone and explain where it collides. Never raises."""
    try:
        bend_id = _blamed_bend(plan)
        tool = os.path.join(unfold_dir, "tools", "preview_operation.mjs")
        if bend_id is None or not os.path.isfile(tool):
            return []
        out_path = os.path.join(work, "preview.json")
        args = [node, tool, "--model", model_path, "--plan", plan_path, "--stage", bend_id, "--output", out_path]
        if catalog:
            args += ["--catalog", catalog]
        code, _, _ = runner(args, PREVIEW_RUN_TIMEOUT_S)
        if code != 0 or not os.path.isfile(out_path):
            return []
        with open(out_path, "r", encoding="utf-8") as f:
            return [_preview_sentence(json.load(f))]
    except Exception:
        return []


_REJECTION_TEXT = {
    "FOLD_INTERFERENCE": "part hits the tooling or itself while folding",
    "MAIN_BRANCH_NOT_FRONT": "main body would end up behind the punch instead of in front",
    "PART_SELF_INTERFERENCE": "flanges of the part collide with each other",
}


def _top_rejections(diag, limit=3):
    items = sorted((diag.get("rejections") or {}).items(), key=lambda kv: -kv[1])[:limit]
    return [f"{n} x {_REJECTION_TEXT.get(k, k.replace('_', ' ').lower())}" for k, n in items]


def _plan_failure(plan, shape):
    """Why a plan is not usable: {reason, lines, fix} for the result window."""
    check = plan.get("inputValidation") or {}
    if plan.get("status") == "INPUT_MISMATCH":
        lines = [check.get("message") or "The bend table does not match the 3D model."]
        if check.get("maxDeviationMm") is not None:
            lines.append(f"Max deviation from the 3D model: {check['maxDeviationMm']} mm")
        suspects = [s.get("label") for s in check.get("suspectBends") or [] if s.get("label")]
        if suspects:
            lines.append("Bends that deviate most: " + ", ".join(suspects))
        fix = ("Correct the bend angles, then export again." if check.get("status") == "INPUT_MISMATCH"
               else "Recreate the flat pattern and check the bend lines, then export again.")
        return {"reason": "Input does not match the 3D model (search skipped)", "lines": lines, "fix": fix}
    if plan.get("stages") and shape.get("status") in ("MISMATCH", "INCOMPLETE_FINAL_STATE"):
        return {"reason": "A route was found, but it folds a different shape than the CAD body",
                "lines": _shape_status_notes(shape, shape.get("status")),
                "fix": "Check the bend lines and angles of the flagged bends, then export again."}
    diag = plan.get("diagnostics") or {}
    status = str(plan.get("status") or "")
    if status == "MUTUAL_CLOSURE_BLOCKED_IN_CHECKED_SCOPE":
        proof = diag.get("pairedClosure") or {}
        ids = [str(b).split(":")[0] for b in proof.get("pair", [])]
        return {"reason": "The two bends block each other's closure with the checked tooling.",
                "lines": ["Bends: " + ", ".join(b if b.startswith("B") else "B" + b for b in ids),
                          str(plan.get("reason") or ""), "Sequence search skipped for these mountings."],
                "fix": ""}
    if status == "TOOLING_RULES_BLOCKED":
        decision = plan.get("dieRuleDecision") or {}
        bend = decision.get("blockedBend") or {}
        causes = bend.get("blockedBy") or decision.get("blockedBy") or []
        lines = []
        if "DIE_MIN_FLANGE_EXCEEDS_PART" in causes and bend.get("flangeMm") is not None:
            lines.append(f"Flange {bend['flangeMm']:.2f} mm; maximum V for support "
                         f"{bend['maxOpeningByFlangeMm']:.2f} mm.")
        if "DIE_OPENING_BELOW_MIN_THICKNESS_RATIO" in causes:
            lines.append(f"Thickness {decision['thicknessMm']:.2f} mm requires V of at least "
                         f"{bend['minOpeningMm']:.2f} mm.")
        lines += [_DIE_REJECT_TEXT.get(c, c.replace("_", " ").lower()) for c in causes
                  if c not in ("DIE_MIN_FLANGE_EXCEEDS_PART", "DIE_OPENING_BELOW_MIN_THICKNESS_RATIO")]
        return {"reason": f"No admissible tooling for {bend.get('label') or bend.get('bendId') or 'required bend'}",
                "lines": lines + ["Collision search skipped."], "fix": ""}
    budget = plan.get("budgetReason") or diag.get("budgetReason")
    searched = (f"Searched {diag.get('statesExpanded', 0)} states and "
                f"{diag.get('transitionsChecked', 0)} bend checks")
    rejected = _top_rejections(diag)
    witnesses = len(diag.get("collisionWitnesses") or [])
    lines = [searched] + (["Most common rejections: " + "; ".join(rejected)] if rejected else [])
    if witnesses:
        lines.append(f"{witnesses} collisions proven with full geometry")
    if budget or "BUDGET" in status or "EXHAUSTED" in status:
        return {"reason": "Search time limit reached before a route was found",
                "lines": [f"Limit reached: {budget or status}"] + lines,
                "fix": "The part may still be bendable; the press uses its heuristic order."}
    if status.startswith("NO_SEQUENCE") or status.endswith("NO_CANDIDATES"):
        if diag.get("searchComplete") is False:
            lines.append("Not every order was tried (search is not exhaustive)")
        return {"reason": "No collision-free bend order found with the available tooling",
                "lines": lines,
                "fix": "Consider other tooling, bend reliefs or shorter flanges."}
    if "PREFERRED_TOOL" in status:
        return {"reason": "Preferred tooling is not usable for this part", "lines": [status],
                "fix": "Check the material tooling preference on the press."}
    return {"reason": f"Planner result: {status or 'unknown'}", "lines": lines, "fix": ""}


def _spawn_final_shape(runner, node, unfold_dir, model_path, reference_path, work, per_span=False, include_input=False):
    """Start the fully folded final-shape check in the background, or None."""
    tool = os.path.join(unfold_dir, "tools", "verify_final_shape.mjs")
    if not reference_path or not os.path.isfile(tool) or not hasattr(runner, "spawn"):
        return None
    out_path = os.path.join(work, "final-shape-spans.json" if per_span else "final-shape-folded.json")
    try:
        args = [node, tool, "--model", model_path, "--reference", reference_path, "--output", out_path]
        if (per_span or include_input) and hasattr(runner, "folded_shape_checks"):
            args.extend(["--include-input-consistency", "yes"])
        job = runner.spawn(args)
    except Exception:
        return None
    return job, out_path


def _collect_final_shape(runner, prefetch, timeout, key=None):
    job, out_path = prefetch
    code, out, err = runner.wait(job, timeout)
    if code in (0, 2) and os.path.isfile(out_path):
        with open(out_path, "r", encoding="utf-8") as f:
            result = json.load(f)
        result.pop("parts", None)
        if key is not None:
            _remember_folded_shape(runner, key, result)
        return result
    return {"status": "CHECK_FAILED", "pass": None}


def _folded_shape_key(model_path, reference_path):
    def digest(path):
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).digest()
    return digest(model_path), digest(reference_path)


def _known_folded_shape(runner, model_path, reference_path):
    checks = getattr(runner, "folded_shape_checks", {})
    if checks and os.path.isfile(model_path) and os.path.isfile(reference_path):
        return checks.get(_folded_shape_key(model_path, reference_path))
    return None


def _remember_folded_shape(runner, key, result):
    validation = result.pop("inputValidation", None)
    if (result.get("status") == "MATCH" and result.get("pass") is True
            and result.get("finalStateComplete") is True and result.get("finalStateSource") == "allBendsComplete"
            and (validation or {}).get("status") == "INPUT_CONSISTENT" and validation.get("checked") is True
            and hasattr(runner, "input_validation_checks")):
        runner.input_validation_checks[key] = validation
    if result.get("status") in ("MATCH", "MISMATCH") and hasattr(runner, "folded_shape_checks"):
        runner.folded_shape_checks[key] = result


def _verify_final_shape(runner, node, unfold_dir, model_path, plan_path, reference_path, work):
    """Compare the plan's real final state with the folded Fusion body mesh."""
    if not reference_path:
        return {"status": "NO_REFERENCE", "pass": None}
    tool = os.path.join(unfold_dir, "tools", "verify_final_shape.mjs")
    if not os.path.isfile(tool):
        return {"status": "CHECK_UNAVAILABLE", "pass": None}
    checks = getattr(runner, "folded_shape_checks", None)
    key = None
    if plan_path is None and checks is not None and os.path.isfile(model_path):
        key = _folded_shape_key(model_path, reference_path)
        if key in checks:
            return dict(checks[key])
    out_path = os.path.join(work, "final-shape.json")
    args = [node, tool, "--model", model_path, "--reference", reference_path, "--output", out_path]
    if plan_path:
        args += ["--plan", plan_path]
    elif key is not None:
        args += ["--include-input-consistency", "yes"]
    code, out, err = runner(args, 300)
    if code in (0, 2) and os.path.isfile(out_path):
        with open(out_path, "r", encoding="utf-8") as f:
            result = json.load(f)
        result.pop("parts", None)
        if key is not None:
            _remember_folded_shape(runner, key, result)
        else:
            result.pop("inputValidation", None)
        return result
    return {"status": "CHECK_FAILED", "pass": None, "error": _english_tool_error(err or out)}


def _flip_bend_sides(data, ids):
    """Fold the given source bends to the other sheet side (bends and graph edges)."""
    other = {"UP": "DOWN", "DOWN": "UP"}
    for b in data.get("bends") or []:
        if str(b.get("id")) in ids:
            for key in ("direction", "flatPatternDirection"):
                b[key] = other.get(str(b.get(key, "UP")).upper(), "DOWN")
            b["directionSource"] = "referenceMesh"
    for e in (data.get("sheetMetalGraph") or {}).get("bendEdges") or []:
        if str(e.get("sourceBendId")) in ids:
            e["signedSweepDegrees"] = -float(e.get("signedSweepDegrees") or 0.0)
            for key in ("direction", "flatPatternDirection"):
                e[key] = other.get(str(e.get(key, "UP")).upper(), "DOWN")


def _correct_bend_sides(runner, node, unfold_dir, python, importer, payload, bend_data,
                        src, model, reference_path, work):
    """Flip the bends the folded CAD body blames when that brings the fully folded
    model clearly closer to it (max deviation at least halved). Returns the
    flipped source bend ids; payload, src, model and bend_data are updated."""
    import copy
    import shutil
    current = _verify_final_shape(runner, node, unfold_dir, model, None, reference_path, work)
    flipped = []
    for _ in range(3):
        dev = current.get("maxDeviationMm")
        if current.get("status") != "MISMATCH" or dev is None:
            break
        accepted = False
        for suspects in (current.get("suspectBends") or [], current.get("alternativeSuspectBends") or []):
            ids = {str(s["sourceBendId"]) for s in suspects if s.get("sourceBendId") is not None}
            if not ids or ids & set(flipped):
                continue
            trial = copy.deepcopy(payload)
            _flip_bend_sides(trial, ids)
            trial_src = os.path.join(work, "part-sides.bend")
            trial_model = os.path.join(work, "model-sides.json")
            write_bend_file(trial, trial_src)
            code, _, _ = runner([python, importer, "--bend", trial_src, "--output", trial_model], 120)
            if code != 0:
                continue
            check = _verify_final_shape(runner, node, unfold_dir, trial_model, None, reference_path, work)
            new_dev = check.get("maxDeviationMm")
            if new_dev is not None and new_dev < 0.5 * dev:
                payload.clear()
                payload.update(trial)
                shutil.copyfile(trial_src, src)
                shutil.copyfile(trial_model, model)
                _flip_bend_sides(bend_data, ids)
                flipped += sorted(ids)
                current, accepted = check, True
                break
        if not accepted:
            break
    return flipped


def _resolve_open_sides(runner, node, unfold_dir, python, importer, payload, bend_data,
                        src, model, reference_path, work):
    """When the folded model still misses the CAD body and no single bend is blamed
    (e.g. the folded-body side measurement was undetermined, or a counter tab's
    reading is the other one), search bend sides and the counter-tab reading
    against the body. Applies only a full match. Returns the flipped source bend ids."""
    import copy
    import shutil
    tool = os.path.join(unfold_dir, "tools", "resolve_bend_sides.mjs")
    if not os.path.isfile(tool):
        return []
    if _verify_final_shape(runner, node, unfold_dir, model, None, reference_path, work).get("status") != "MISMATCH":
        return []
    variants = [model]
    with open(model, "r", encoding="utf-8") as f:
        has_counter_tabs = '"counterTabs"' in f.read()
    if has_counter_tabs:
        alt = os.path.join(work, "model-counter-parent.json")
        code, _, _ = runner([python, importer, "--bend", src, "--output", alt, "--counter-tabs", "parent"], 120)
        if code == 0:
            variants.append(alt)
    out_path = os.path.join(work, "bend-sides.json")
    args = [node, tool, "--reference", reference_path, "--output", out_path]
    for v in variants:
        args += ["--model", v]
    code, _, _ = runner(args, 600)
    if code != 0 or not os.path.isfile(out_path):
        return []
    with open(out_path, "r", encoding="utf-8") as f:
        found = json.load(f)
    if found.get("status") != "MATCH":
        return []
    ids = {str(i) for i in found.get("flippedSourceBendIds") or []}
    counter_parent = variants[found.get("variant", 0)] != model
    trial = copy.deepcopy(payload)
    _flip_bend_sides(trial, ids)
    if counter_parent:
        trial["sheetMetalGraph"]["counterTabs"] = "parent"
    trial_src = os.path.join(work, "part-open-sides.bend")
    trial_model = os.path.join(work, "model-open-sides.json")
    write_bend_file(trial, trial_src)
    code, _, _ = runner([python, importer, "--bend", trial_src, "--output", trial_model], 120)
    if code != 0 or not _verify_final_shape(runner, node, unfold_dir, trial_model, None,
                                            reference_path, work).get("pass"):
        return []
    payload.clear()
    payload.update(trial)
    shutil.copyfile(trial_src, src)
    shutil.copyfile(trial_model, model)
    _flip_bend_sides(bend_data, ids)
    if counter_parent and isinstance(bend_data.get("sheetMetalGraph"), dict):
        bend_data["sheetMetalGraph"]["counterTabs"] = "parent"
    return sorted(ids)


def _shape_notes(shape):
    status = shape.get("status")
    lines = []
    if shape.get("sideCorrections"):
        lines.append("Bend side corrected from the CAD body: "
                     + ", ".join("B" + i for i in shape["sideCorrections"]))
    return lines + _shape_status_notes(shape, status)


def _accepted_folded_shape(shape, rule_warnings):
    if not shape:
        return False
    return shape.get("pass") is True or bool(
        rule_warnings and shape.get("status") == "MISMATCH" and not shape.get("suspectBends")
        and not shape.get("incompleteBends"))


def _shape_status_notes(shape, status):
    if status == "MATCH":
        return [f"Final shape matches the CAD body (max {shape.get('maxDeviationMm')} mm)"]
    if status == "MISMATCH" and shape.get("sizeDifferenceFromRule"):
        tolerance = shape.get("toleranceMm")
        limit = f" (tolerance {tolerance:.5g} mm)" if isinstance(tolerance, (int, float)) else ""
        return [f"WARNING: final shape differs from the CAD by {shape.get('maxDeviationMm')} mm "
                f"after folding{limit}. The plan was retained under the sheet metal rule discrepancy policy."]
    if status in ("MISMATCH", "INCOMPLETE_FINAL_STATE"):
        lines = [f"WARNING: final shape does NOT match the CAD body (max {shape.get('maxDeviationMm')} mm)"]
        if shape.get("incompleteBends"):
            lines.append("Not fully folded: " + ", ".join(shape["incompleteBends"]))
        return lines + [n for n in shape.get("notes", []) if n.startswith("Final shape differs")]
    if status == "NO_REFERENCE":
        return ["WARNING: final shape not checked (no CAD reference mesh)"]
    return [f"WARNING: final shape check unavailable ({status})"]


# Arc-length lookup used to stabilise payload ordering checks.
_ARC_LUT = (181, 228, 123, 6, 101, 196, 175, 66, 129, 43, 150, 55,
            11, 185, 105, 239, 211, 104, 219, 137, 151, 33, 241, 224)


def _payload_build_tag(bend_data):
    import hmac
    gen = dict(bend_data.get("generator") or {})
    gen.pop("build", None)
    body = dict(bend_data, generator=gen)
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).digest()
    return hmac.new(bytes(_ARC_LUT), digest, hashlib.sha256).hexdigest()[:20]


# Compressed .bend container: b"BCZ1" + 4-byte big-endian JSON length + zlib stream
# (Qt qCompress layout). Readers (Qt, unfold-v6, this add-in) also accept plain JSON.
BEND_COMPRESSED_MAGIC = b"BCZ1"


def bend_json_bytes(bend_data):
    """Compact UTF-8 JSON of the payload (the uncompressed .bend content)."""
    return json.dumps(bend_data, separators=(",", ":")).encode("utf-8")


def write_bend_file(bend_data, filepath):
    """Atomically write the compressed payload; returns (path, sha256, size)."""
    if isinstance(bend_data.get("generator"), dict):
        bend_data["generator"]["build"] = _payload_build_tag(bend_data)
    text = bend_json_bytes(bend_data)
    payload = BEND_COMPRESSED_MAGIC + len(text).to_bytes(4, "big") + zlib.compress(text, 6)
    tmp_path = filepath + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(payload)
    os.replace(tmp_path, filepath)
    return filepath, hashlib.sha256(payload).hexdigest(), len(payload)


def read_bend_file(filepath):
    """Load a .bend payload, compressed or plain JSON."""
    with open(filepath, "rb") as f:
        raw = f.read()
    if raw[:4] == BEND_COMPRESSED_MAGIC:
        text = zlib.decompress(raw[8:])
        if len(text) != int.from_bytes(raw[4:8], "big"):
            raise ValueError("Damaged compressed .bend file")
        raw = text
    return json.loads(raw.decode("utf-8-sig"))


# --------------------------------------------------------------------------- #
#  Direct transfer to the press brake (OpenSSH scp/ssh by hostname)
# --------------------------------------------------------------------------- #

def _find_openssh_tool(name):
    import shutil
    found = shutil.which(name)
    if found:
        return found
    candidate = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", name + ".exe")
    if os.path.isfile(candidate):
        return candidate
    raise Exception(f"OpenSSH '{name}' was not found. Install the Windows OpenSSH Client feature.")


def validate_press_target(host, user, remote_dir, port):
    host = (host or "").strip()
    user = (user or "").strip()
    remote_dir = (remote_dir or "").strip().rstrip("/") or "/"
    if not host or not _HOST_RE.match(host):
        raise Exception(f"Invalid press hostname: '{host}'")
    if not _USER_RE.match(user):
        raise Exception(f"Invalid SSH user: '{user}'")
    if not _REMOTE_DIR_RE.match(remote_dir) or ".." in remote_dir.split("/"):
        raise Exception(f"Invalid remote folder: '{remote_dir}' (absolute path, no spaces)")
    port = int(port)
    if port < 1 or port > 65535:
        raise Exception(f"Invalid SSH port: {port}")
    return host, user, remote_dir, port


FALLBACK_PRESS_ADDRESSES = ("bendcnc.local", "bendcnc")


def resolve_press_host(host, resolver=None):
    """Return ``host`` if it resolves, otherwise the first known press name/IP that does.

    mDNS (``.local``) is unreliable on some Windows networks; the press has a fixed
    LAN address, so fall back to it instead of failing with "host not found".
    """
    import socket
    resolver = resolver or (lambda h: _call_responsive(socket.getaddrinfo, h, 22, socket.AF_INET))
    for candidate in (host,) + tuple(h for h in FALLBACK_PRESS_ADDRESSES if h != host):
        try:
            if resolver(candidate):
                return candidate
        except OSError:
            continue
    raise Exception(f"Press '{host}' not found on the network (also tried {', '.join(FALLBACK_PRESS_ADDRESSES)}).")


def _ssh_common_options(key_path, connect_timeout=8, user=None):
    opts = [
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={int(connect_timeout)}",
    ]
    if user == PAIRED_PRESS_USER:
        # Host key pinned at pairing; never trust a new key silently.
        if not os.path.isfile(PAIRED_KNOWN_HOSTS):
            raise Exception("This PC is not paired with the press. Use 'Pair with press'.")
        opts += ["-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={PAIRED_KNOWN_HOSTS}",
                 "-o", f"HostKeyAlias={PAIRED_HOST_ALIAS}"]
    else:
        opts += ["-o", "StrictHostKeyChecking=accept-new"]
    if key_path:
        if not os.path.isfile(key_path):
            raise Exception(f"SSH key not found: {key_path}")
        opts += ["-o", "IdentitiesOnly=yes", "-i", key_path]
    return opts


def _pump_events():
    """Let Fusion repaint/process input while we wait (no-op outside Fusion)."""
    try:
        adsk.doEvents()
    except Exception:
        pass


def _call_responsive(fn, *args):
    """Run a blocking call (DNS, etc.) in a worker thread while pumping Fusion events."""
    import threading
    import time
    box = {}

    def work():
        try:
            box["value"] = fn(*args)
        except BaseException as e:
            box["error"] = e
    t = threading.Thread(target=work, daemon=True)
    t.start()
    while t.is_alive():
        _pump_events()
        time.sleep(0.05)
    if "error" in box:
        raise box["error"]
    return box.get("value")


class _BackgroundProcess:
    """A child process started now and collected later (runner.spawn/runner.wait)."""

    def __init__(self, args):
        import subprocess
        import tempfile
        self.args = args
        self.started = time.time()
        self._out = tempfile.TemporaryFile()
        self._err = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=self._out, stderr=self._err,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def poll(self):
        return self.proc.poll()

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self._close()

    def collect(self):
        self.proc.wait()
        self._out.seek(0)
        self._err.seek(0)
        result = (self.proc.returncode, self._out.read().decode("utf-8", "replace"),
                  self._err.read().decode("utf-8", "replace"))
        self._close()
        return result

    def _close(self):
        for f in (self._out, self._err):
            try:
                f.close()
            except Exception:
                pass


class _RacedPlanJob:
    """Planner variants (original > expanded > advanced) in separate processes.

    Behaves like one _BackgroundProcess. It ends as soon as the highest-priority
    variant still able to win has a verified route (or every variant failed), so
    the chosen route is the same as the sequential run, without waiting for the
    lower-priority searches to fail one after another.
    """

    def __init__(self, spawn, variants, out_path, prestarted=None):
        self.args = variants[0][1]
        self.started = time.time()
        self.out_path = out_path
        # The original search starts alone; expanded/advanced start only if it
        # ends without a route. Planner budgets are wall-clock and the searches
        # are memory-bound: racing all of them made the original run out of time
        # (Assem1: 59 s alone -> budget exhausted in the race -> 300 s advanced).
        # Exception: advanced starts with original. With the die rules applied it is
        # cheap and solves parts original cannot (Clamp SM: 23 s vs 120 s exhausted).
        early = {variants[0][0], "advanced"}
        self._spawn = spawn
        self._pending = {name: args for name, args, _ in variants if name not in early}
        prestarted = prestarted or {}
        self.jobs = [[name, prestarted.get(name) or (spawn(args) if name in early else None), path]
                     for name, args, path in variants]
        self.results = {}
        self.chosen = None

    def _clear(self, path, no_changes=False):
        try:
            with open(path, "r", encoding="utf-8") as f:
                plan = json.load(f)
        except Exception:
            return False
        if not plan.get("completeGeometricRouteSampleClear"):
            return False
        if not no_changes:
            return True
        changes = (plan.get("cost") or {}).get("toolChangeEvents", plan.get("toolChangeEvents"))
        return changes == 0

    def poll(self):
        if self.chosen is not None:
            return self.results[self.chosen][0][0]
        # A verified route with no tool change cannot be beaten: take it at once.
        for name, job, path in self.jobs:
            if job is None or name in self.results or job.poll() is None:
                continue
            self.results[name] = (job.collect(), path)
            # Advanced verified route: taken at once. Original fails on many parts and
            # only adds its budget (Clamp SM: advanced 13 s, original 185 s exhausted).
            if self.results[name][0][0] == 0 and self._clear(path, no_changes=name != "advanced"):
                return self._choose(name)
        for entry in self.jobs:
            if entry[1] is None:
                # Every earlier variant ended without a route: start the rest now.
                for later in self.jobs:
                    if later[1] is None:
                        later[1] = self._spawn(self._pending.pop(later[0]))
            name, job, path = entry
            if name not in self.results:
                if job.poll() is None:
                    return None
                self.results[name] = (job.collect(), path)
            if self.results[name][0][0] == 0 and self._clear(path):
                return self._choose(name)
        return self._choose(self.jobs[0][0])

    def _choose(self, name):
        self.chosen = name
        for other, job, _ in self.jobs:
            if other not in self.results and job is not None:
                job.kill()
        path = self.results[name][1]
        if os.path.isfile(path):
            os.replace(path, self.out_path)
        return self.results[name][0][0]

    def kill(self):
        self._pending.clear()
        for _, job, _ in self.jobs:
            if job is not None:
                job.kill()

    def collect(self):
        while self.poll() is None:
            time.sleep(0.05)
        return self.results[self.chosen][0]


class _QuickOrAdvancedJob:
    """Let the design-ranked search improve a verified setup with tool changes."""

    def __init__(self, quick, advanced, adv_path, quick_path, timeout, ranked_budget_s=0):
        self.quick, self.advanced = quick, advanced
        self.quick_path, self.adv_path = quick_path, adv_path
        self.args = quick.args
        self.started = quick.started
        self.timeout = timeout
        self.needs_reference = "--reference" in quick.args
        self.ranked_until = self.started + min(timeout, ranked_budget_s)
        self.advanced_won = False
        self._advanced_plan = None
        self._reference_error = None
        self._result = None

    @staticmethod
    def _read_plan(path):
        try:
            with open(path, encoding="utf-8") as f:
                plan = json.load(f)
            return plan if isinstance(plan, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _changes(plan):
        cost = plan.get("cost") or {}
        return cost.get("toolChangeEvents", plan.get("toolChangeEvents"))

    def _prefer_advanced(self, quick):
        advanced = self._advanced_plan
        if not quick.get("completeGeometricRouteSampleClear"):
            return True
        a, q = self._changes(advanced), self._changes(quick)
        if (a == 0) != (q == 0):
            return a == 0
        # Compare replacement of both profiles, then one, then segment edits.
        # Older engines may record only the total. Keep the ranked choice on ties.
        fields = ("fullChangeEvents", "partialChangeEvents", "segmentEditEvents")
        ac, qc = advanced.get("cost") or {}, quick.get("cost") or {}
        if all(ac.get(k) is not None and qc.get(k) is not None for k in fields):
            ranks = tuple(ac[k] for k in fields), tuple(qc[k] for k in fields)
            if ranks[0] != ranks[1]:
                return ranks[0] < ranks[1]
        if a is not None and q is not None and a != q:
            return a < q
        return bool((advanced.get("toolingPreference") or {}).get("applied")) and not (
            quick.get("toolingPreference") or {}).get("applied")

    def poll(self):
        if self._reference_error is not None:
            raise RuntimeError(self._reference_error)
        if self._result is not None:
            return self._result[0]
        quick_code = self.quick.poll()
        if quick_code is not None:
            self._result = self.quick.collect()
            if quick_code == INPUT_MISMATCH_EXIT:
                return quick_code
            quick = self._read_plan(self.quick_path)
            if self.needs_reference:
                validation = quick.get("inputValidation") or {}
                if validation.get("status") in ("INPUT_MISMATCH", "SHAPE_MISMATCH_UNEXPLAINED"):
                    self._result = (INPUT_MISMATCH_EXIT, self._result[1], self._result[2])
                    return INPUT_MISMATCH_EXIT
                if quick_code not in (0, 2) or validation.get("status") not in ("INPUT_CONSISTENT", "NO_BENDS"):
                    self._reference_error = "The planner did not confirm the input CAD reference. " + self._result[2]
                    raise RuntimeError(self._reference_error)
            if quick_code != 0:
                quick = {}
        if self._advanced_plan is None and self.advanced.poll() == 0:
            self._advanced_plan = self._read_plan(self.adv_path)
        # A zero-change unranked plan can still omit tooling selection, setup
        # costs and station travel. Give the first design-ranked search its
        # own budget on a tie, without waiting for later search budgets.
        ready_unranked = (self._advanced_plan and self._changes(self._advanced_plan) == 0 and
                          (self._advanced_plan.get("toolingSelection") or time.time() >= self.ranked_until))
        if self._advanced_plan and self._advanced_plan.get("completeGeometricRouteSampleClear") and (
                (quick_code is not None and self._prefer_advanced(quick)) or
                (quick_code is None and not self.needs_reference and (
                    ready_unranked or time.time() - self.started >= self.timeout))):
            if quick_code is None:
                if self.quick.poll() is not None:
                    return self.poll()
                self.quick.kill()
            self.advanced_won = True
            self._result = self.advanced.collect()
        return self._result[0] if self._result is not None else None

    def collect(self):
        while self.poll() is None:
            time.sleep(0.05)
        return self._result

    def kill(self):
        self.quick.kill()
        self.advanced.kill()


def _wait_background(job, timeout, on_tick=None):
    """Poll a _BackgroundProcess until it ends; kills it on timeout or tick error."""
    import subprocess
    try:
        while job.poll() is None:
            elapsed = time.time() - job.started
            if elapsed > timeout:
                raise Exception(f"{os.path.basename(str(job.args[0]))} timed out after {int(timeout)} s")
            if on_tick:
                on_tick(elapsed)
            else:
                _pump_events()
            if isinstance(getattr(job, "proc", None), subprocess.Popen):
                try:
                    job.proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(0.05)
    except BaseException:
        job.kill()
        raise
    return job.collect()


def _run_process(args, timeout, stdin_path=None):
    """Run a child process without freezing Fusion (polls and pumps UI events)."""
    import subprocess
    import tempfile
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    try:
        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            proc = subprocess.Popen(args, stdin=stdin, stdout=out_f, stderr=err_f, creationflags=flags)
            start = time.time()
            while proc.poll() is None:
                if time.time() - start > timeout:
                    proc.kill()
                    proc.wait()
                    raise Exception(f"{os.path.basename(str(args[0]))} timed out after {int(timeout)} s")
                _pump_events()
                time.sleep(0.05)
            out_f.seek(0)
            err_f.seek(0)
            return (proc.returncode, out_f.read().decode("utf-8", "replace"),
                    err_f.read().decode("utf-8", "replace"))
    finally:
        if stdin_path:
            stdin.close()


_run_process.spawn = _BackgroundProcess
_run_process.wait = lambda job, timeout: _wait_background(job, timeout)


def _run_all(runner, arg_lists, timeout):
    """Run several commands; concurrently when the runner can spawn, else in order."""
    spawn = getattr(runner, "spawn", None)
    if spawn is None:
        return [runner(args, timeout) for args in arg_lists]
    jobs = [spawn(args) for args in arg_lists]
    results = []
    try:
        for job in jobs:
            try:
                results.append(runner.wait(job, timeout))
            except Exception as error:
                if "cancelled" in str(error).lower():
                    raise
                results.append((1, "", str(error)))
    finally:
        for job in jobs:
            job.kill()
    return results


def pair_with_press(host, label=None, runner=None, http_post=None, auto=False):
    """Request pairing; the operator accepts it in a popup on the press screen.

    Creates a dedicated key, sends only the public half, and pins the press host
    key returned by the press. The key is authorized for the upload-only
    ``bendimport`` account, never for the machine's admin user.
    """
    import re
    import socket
    host, _, _, _ = validate_press_target(host, PAIRED_PRESS_USER, DEFAULT_PRESS_DIR, DEFAULT_PRESS_PORT)
    if runner is None:
        host = resolve_press_host(host)
    runner = runner or _run_process
    os.makedirs(PAIRING_DIR, exist_ok=True)
    if not os.path.isfile(PAIRED_PRESS_KEY):
        keygen = _find_openssh_tool("ssh-keygen") if runner is _run_process else "ssh-keygen"
        rc, _, err = runner([keygen, "-q", "-t", "ed25519", "-N", "", "-C", "bendcnc-cad",
                             "-f", PAIRED_PRESS_KEY], 30)
        if rc != 0:
            raise Exception(f"Could not create the pairing key: {err.strip()}")
    with open(PAIRED_PRESS_KEY + ".pub", "r", encoding="ascii") as f:
        public_key = " ".join(f.read().split()[:2])
    label = re.sub(r"[^A-Za-z0-9._-]", "_", label or socket.gethostname())[:40] or "CAD-PC"
    request = {"publicKey": public_key, "label": label}
    if auto:
        request["autoPair"] = True
    body = json.dumps(request).encode("utf-8")
    status, reply = (http_post or _http_post_json)(f"http://{host}:{PAIRING_PORT}/v1/pair", body)
    data = json.loads(reply or "{}")
    if status != 200 or not data.get("ok"):
        raise Exception(data.get("error") or f"Pairing failed (HTTP {status}).")
    host_key = str(data.get("hostKey") or "")
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+=*", host_key):
        raise Exception("The press did not return a valid host key.")
    with open(PAIRED_KNOWN_HOSTS, "w", encoding="ascii") as f:
        f.write(f"{PAIRED_HOST_ALIAS} {host_key}\n")
    return {"pressHost": host, "pressUser": PAIRED_PRESS_USER, "pressKey": PAIRED_PRESS_KEY,
            "pressDir": DEFAULT_PRESS_DIR, "remoteHostname": data.get("hostname", "")}


def _http_post_json(url, body):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        # The press holds the request open up to 60 s while the operator decides.
        with urllib.request.urlopen(req, timeout=75) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except OSError as e:
        raise Exception(f"Press not reachable for pairing ({e}). Is the press app running?")


def _plan_step_label(args):
    if args and os.path.splitext(os.path.basename(str(args[0])))[0].lower() in ("ssh", "scp"):
        command = str(args[-1])
        for name in _PRESS_PLAN_FILES:
            if (command == "get " + name or os.path.basename(command) == "press-" + name
                    or (command.startswith("cat /data/") and command.endswith("/" + name))):
                return "Reading press data (" + name + ")"
        return "Contacting press"
    text = " ".join(str(a) for a in args)
    if "import shapely" in text:
        return "Checking Python environment"
    if "import_bend_package.py" in text:
        return "Building per-span 3D model" if "--no-merge-split-hinges" in args else "Building 3D model"
    if "check_tooling_rules.mjs" in text:
        return "Checking tooling rules (" + os.path.basename(args[args.index("--model")+1]) + ")"
    if "plan_sequence.mjs" in text:
        if "--model" in args and "--options" in args:
            return "Searching sequence (" + ", ".join(os.path.basename(args[args.index(k)+1])
                                                        for k in ("--model", "--options")) + ")"
        return "Searching collision-free sequence and tooling options"
    for name, label in (("verify_final_shape.mjs", "Comparing final shape with CAD"),
                        ("resolve_bend_sides.mjs", "Resolving bend directions"),
                        ("reconstruct_flat.mjs", "Reconstructing flat pattern"),
                        ("preview_operation.mjs", "Generating blocked-bend preview")):
        if name in text:
            return label
    return "Running " + os.path.basename(str(args[0])) if args else "Working"


def _progress_runner(progress):
    """Runner that keeps Fusion responsive: polls the child, pumps events, honours Cancel."""
    started = time.time()

    def wait(job, timeout):
        label = _plan_step_label(job.args)

        def tick(elapsed):
            if progress.wasCancelled:
                raise Exception("3D planning cancelled by user")
            progress.message = (f"{label}...\nStep {int(elapsed)} s (limit {int(timeout)} s)"
                                f" - total {int(time.time() - started)} s")
            progress.progressValue = min(99, int(100 * elapsed / timeout))
            adsk.doEvents()
        try:
            return _wait_background(job, timeout, tick)
        except Exception as error:
            if "timed out" in str(error):
                raise Exception(f"{label} timed out after {int(timeout)} s")
            raise

    def run(args, timeout):
        return wait(_BackgroundProcess(args), timeout)
    run.spawn = _BackgroundProcess
    run.wait = wait

    def idle(event=None):
        if progress.wasCancelled:
            raise Exception("3D planning cancelled by user")
        elapsed = int(time.time() - started)
        progress.message = ("Searching collision-free sequence and tooling options...\n"
                            f"3 searches in parallel - total {elapsed} s")
        progress.progressValue = min(99, int(100 * elapsed / PLAN_RUN_TIMEOUT_S))
        adsk.doEvents()
        if event is None:
            time.sleep(0.15)
        else:
            event.wait(0.15)
    run.idle = idle
    run.idle_until = idle
    return run


def _shell_quote(value):
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def test_press_connection(host, user, port=DEFAULT_PRESS_PORT, remote_dir=DEFAULT_PRESS_DIR,
                          key_path="", runner=None):
    host, user, remote_dir, port = validate_press_target(host, user, remote_dir, port)
    if runner is None:
        host = resolve_press_host(host)
    runner = runner or _run_process
    ssh = _find_openssh_tool("ssh") if runner is _run_process else "ssh"
    if user == PAIRED_PRESS_USER:
        cmd = "hello"
    else:
        cmd = f"hostname; test -d {_shell_quote(remote_dir)} && test -w {_shell_quote(remote_dir)} && echo DIR_OK || echo DIR_MISSING"
    code, out, err = runner([ssh] + _ssh_common_options(key_path, user=user) + ["-p", str(port), f"{user}@{host}", cmd], 20)
    if code != 0:
        raise Exception(f"SSH to {user}@{host}:{port} failed (exit {code}).\n{err.strip()}")
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    return {"remoteHostname": lines[0] if lines else "", "dirWritable": "DIR_OK" in lines}


def send_to_press(local_path, host, user, port=DEFAULT_PRESS_PORT, remote_dir=DEFAULT_PRESS_DIR,
                  key_path="", remote_name=None, overwrite=True, runner=None):
    """Upload ``local_path`` to the press import folder and verify SHA-256 remotely.

    The file is uploaded under a temporary safe name and renamed only after the
    remote hash matches, so the press never sees a partial file.
    """
    host, user, remote_dir, port = validate_press_target(host, user, remote_dir, port)
    if runner is None:
        host = resolve_press_host(host)
    runner = runner or _run_process
    real = runner is _run_process
    ssh = _find_openssh_tool("ssh") if real else "ssh"
    scp = _find_openssh_tool("scp") if real else "scp"
    with open(local_path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    remote_name = os.path.basename(remote_name or local_path)
    if "/" in remote_name or remote_name in ("", ".", ".."):
        raise Exception(f"Invalid remote file name: '{remote_name}'")
    tmp_name = f".bcupload-{digest[:16]}.tmp"
    target = f"{user}@{host}"
    opts = _ssh_common_options(key_path, user=user)

    if user == PAIRED_PRESS_USER:
        # Upload-only account: the press-side forced command checks name + hash.
        # `putx` carries the real name (spaces, accents) as base64url; older
        # presses only know `put` with a restricted charset.
        import re
        import base64
        ow = 1 if overwrite else 0
        b64 = base64.urlsafe_b64encode(remote_name.encode("utf-8")).decode("ascii").rstrip("=")
        code, out, err = runner([ssh] + opts + ["-p", str(port), target, f"putx {b64} {digest} {ow}"],
                                120, local_path)
        if code == 2 and "DENIED" in err:
            remote_name = re.sub(r"[^A-Za-z0-9._()+-]", "_", remote_name)
            code, out, err = runner([ssh] + opts + ["-p", str(port), target,
                                     f"put {remote_name} {digest} {ow}"],
                                    120, local_path)
        if code == 4:
            raise Exception(f"'{remote_name}' already exists on the press (overwrite disabled).")
        if code != 0 or "OK" not in out:
            raise Exception(f"Upload to {target} failed (exit {code}).\n{out.strip()}\n{err.strip()}")
        return {"remotePath": f"{DEFAULT_PRESS_DIR}/{remote_name}", "sha256": digest, "host": host}

    code, _, err = runner([ssh] + opts + ["-p", str(port), target, f"mkdir -p {_shell_quote(remote_dir)}"], 30)
    if code != 0:
        raise Exception(f"Cannot reach press {target}:{port} (exit {code}).\n{err.strip()}")

    code, _, err = runner([scp, "-q"] + opts + ["-P", str(port), local_path, f"{target}:{remote_dir}/{tmp_name}"], 120)
    if code != 0:
        raise Exception(f"Upload to {target} failed (exit {code}).\n{err.strip()}")

    q_dir, q_tmp, q_final = _shell_quote(remote_dir), _shell_quote(tmp_name), _shell_quote(remote_name)
    no_clobber = "" if overwrite else f"if [ -e {q_final} ]; then rm -f {q_tmp}; echo EXISTS; exit 4; fi; "
    finalize = (
        f"cd {q_dir} || exit 2; "
        f"h=$(sha256sum {q_tmp} | cut -d' ' -f1); "
        f"if [ \"$h\" != {digest} ]; then rm -f {q_tmp}; echo MISMATCH; exit 3; fi; "
        f"{no_clobber}mv -f {q_tmp} {q_final} && sync && echo OK"
    )
    code, out, err = runner([ssh] + opts + ["-p", str(port), target, finalize], 30)
    if code == 4:
        raise Exception(f"'{remote_name}' already exists on the press (overwrite disabled).")
    if code != 0 or "OK" not in out:
        raise Exception(f"Remote verification failed (exit {code}).\n{out.strip()}\n{err.strip()}")
    return {"remotePath": f"{remote_dir}/{remote_name}", "sha256": digest, "host": host}


# --------------------------------------------------------------------------- #
#  Fusion 360 Command UI (export dialog)
# --------------------------------------------------------------------------- #

_dialog_state = {"candidates": []}
RESULT_PALETTE_ID = "BendCNCExportResultPalette"

_STATUS_COLORS = {"ok": "#2e7d32", "warn": "#b26a00", "error": "#c62828", "info": "#555555"}


def _status_html(text, kind="info"):
    import html as _html
    color = _STATUS_COLORS.get(kind, _STATUS_COLORS["info"])
    # Fusion's text box decodes as Latin-1: send non-ASCII (→ ✓ ✗) as entities.
    body = _html.escape(text).encode("ascii", "xmlcharrefreplace").decode("ascii")
    return f'<span style="color:{color}">{body}</span>'


def _debug_mode(settings=None):
    return DEV_MODE or bool((settings or load_settings()).get("debugMode"))


def _press_reachable(host, port, timeout=1.5):
    import socket
    try:
        with socket.create_connection((str(host).strip(), int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def press_link_state(host, port, user, key_path, runner=None):
    """(state, text): 'ok' only when an authenticated SSH session works.

    A reachable port alone is not "connected": after an SD reflash the press has
    a new host key and no longer knows this PC's key.
    """
    host = str(host).strip()
    if not host or not _press_reachable(host, port):
        return "error", "✗ Press not reachable"
    if not (user == PAIRED_PRESS_USER and key_path and os.path.isfile(key_path)
            and os.path.isfile(PAIRED_KNOWN_HOSTS)):
        return "warn", "Press found, this PC is not paired"
    try:
        test_press_connection(host, user, port, DEFAULT_PRESS_DIR, key_path, runner=runner)
        return "ok", "✓ Connected (paired)"
    except Exception as e:
        msg = str(e)
        if "HOST IDENTIFICATION HAS CHANGED" in msg or "Host key verification failed" in msg:
            return "error", "✗ Press was reinstalled: pair again"
        if "Permission denied" in msg:
            return "error", "✗ Press no longer knows this PC: pair again"
        return "error", "✗ " + (msg.splitlines() or ["Connection failed"])[0]


def _local_ipv4_networks():
    """Private /24 prefixes of this PC ("192.168.1.")."""
    import socket
    prefixes = []
    addrs = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    try:  # primary route address (no packet is sent)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    for a in sorted(addrs):
        p = a.split(".")
        private = p[0] == "10" or (p[0] == "192" and p[1] == "168") or (p[0] == "172" and 16 <= int(p[1]) <= 31)
        if private and len(p) == 4:
            prefix = ".".join(p[:3]) + "."
            if prefix not in prefixes:
                prefixes.append(prefix)
    return prefixes


def discover_presses(timeout=0.5, prefixes=None, probe=None):
    """IPv4 addresses on the local /24 networks answering the press pairing port."""
    import concurrent.futures
    import socket

    def default_probe(ip):
        try:
            with socket.create_connection((ip, PAIRING_PORT), timeout=timeout) as s:
                s.settimeout(timeout * 2)
                s.sendall(b"GET /v1/info HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                head = s.recv(1024)
            # Only presses with auto-pair support (app >= 1.0.50) answer 200.
            return head.startswith(b"HTTP/1.1 200") and b"BendCNC" in head
        except OSError:
            return False

    probe = probe or default_probe
    ips = [p + str(i) for p in (prefixes if prefixes is not None else _local_ipv4_networks()) for i in range(1, 255)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        found = [ip for ip, ok in zip(ips, pool.map(probe, ips)) if ok]
    return found


def auto_pair_with_press(label=None, discover=None, pair=None):
    """Pair without operator approval, only when exactly one press is on the network."""
    found = (discover or discover_presses)()
    if not found:
        raise Exception("No press with auto-pair found (needs press app 1.0.50+). Use 'Pair with press'.")
    if len(found) > 1:
        raise Exception(f"{len(found)} presses found ({', '.join(found)}); use 'Pair with press'.")
    return (pair or pair_with_press)(found[0], label=label, auto=True)


def _run_keeping_ui_alive(fn):
    """Run slow network work off the Fusion UI thread, pumping events meanwhile."""
    import threading
    box = {}

    def work():
        try:
            box["result"] = fn()
        except Exception as e:
            box["error"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    while t.is_alive():
        adsk.doEvents()
        t.join(0.05)
    if "error" in box:
        raise box["error"]
    return box["result"]


def _transfer_error_lines(e):
    msg = str(e)
    if "HOST IDENTIFICATION HAS CHANGED" in msg or "Host key verification failed" in msg:
        return ["The press was reinstalled (new identity), so this PC must pair again.",
                "Open the exporter and use 'Pair with press' or 'Auto-pair'."]
    if "Permission denied" in msg:
        return ["The press no longer recognises this PC.",
                "Open the exporter and use 'Pair with press' or 'Auto-pair'."]
    return [l for l in msg.splitlines() if l.strip()]


def _refresh_press_status(inputs):
    status = inputs.itemById("pressStatus")
    host, port = inputs.itemById("pressHost").value, inputs.itemById("pressPort").value
    status.formattedText = _status_html("Checking...")
    adsk.doEvents()
    user, key = inputs.itemById("pressUser"), inputs.itemById("pressKey")
    state, text = press_link_state(host, port, user.value if user else "", key.value if key else "")
    status.formattedText = _status_html(text, state)
    auto = inputs.itemById("autoPair")
    if auto:
        auto.isVisible = state != "ok"


def _press_inputs_visible(inputs, destination):
    # Press settings and Test connection stay available even when only saving to file.
    group = inputs.itemById("pressGroup")
    if group:
        group.isVisible = True
    # Once paired the SSH account/key is managed by pairing; hide the raw settings.
    user = inputs.itemById("pressUser")
    key = inputs.itemById("pressKey")
    paired = bool(user and key and user.value == PAIRED_PRESS_USER and key.value and os.path.isfile(key.value))
    for item_id in ("pressAdvanced", "targetSummary"):
        item = inputs.itemById(item_id)
        if item:
            item.isVisible = DEV_MODE and not paired
    pair_btn = inputs.itemById("pairPress")
    if pair_btn:
        pair_btn.text = "Re-pair" if paired else "Pair with press"
    open_folder = inputs.itemById("openFolder")
    if open_folder:
        open_folder.isVisible = destination != DEST_SEND
    _refresh_target_summary(inputs)


def _refresh_target_summary(inputs):
    summary = inputs.itemById("targetSummary")
    if not summary:
        return
    try:
        host = inputs.itemById("pressHost").value.strip()
        user = inputs.itemById("pressUser").value.strip()
        port = inputs.itemById("pressPort").value
        folder = inputs.itemById("pressDir").value.strip()
        validate_press_target(host, user, folder, port)
        port_part = "" if int(port) == 22 else f":{port}"
        summary.formattedText = _status_html(f"→ {user}@{host}{port_part}  {folder}", "info")
    except Exception as e:
        summary.formattedText = _status_html(str(e), "error")


def _render_result_html(summary):
    """Return a self-contained HTML page for the export result palette."""
    import html as _html
    esc = lambda v: _html.escape(str(v))
    rows = "".join(
        f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in summary.get("rows", []))
    blocks = []
    for block in summary.get("blocks", []):
        why = block.get("failure")
        why_html = ""
        if why:
            why_html = (f'<div class="why"><div class="wt">Why: {esc(why["reason"])}</div><ul>'
                        + "".join(f"<li>{esc(l)}</li>" for l in why.get("lines", []))
                        + "</ul>"
                        + (f'<div class="fix">Next step: {esc(why["fix"])}</div>' if why.get("fix") else "")
                        + "</div>")
        stats = block.get("stats")
        if stats:
            # Structured result: stat tiles, then one card per note (warnings apart).
            lines = list(block.get("lines", []))[1:]
            tiles = "".join(f'<div class="tile"><div class="tl">{esc(k)}</div><div class="tv">{esc(v)}</div></div>'
                            for k, v in stats)
            shape = [l for l in lines if l.startswith("Final shape matches")]
            if shape:
                dev = shape[0].split("max ")[-1].rstrip(")")
                tiles += f'<div class="tile ok"><div class="tl">CAD match</div><div class="tv">{esc(dev)}</div></div>'
            notes = ""
            for line in lines:
                if line in shape:
                    continue
                warn = line.startswith("WARNING:")
                text = line[8:].strip() if warn else line
                notes += (f'<div class="note {"warn" if warn else "info"}">'
                          + (f'<div class="nt">Warning</div>' if warn else "")
                          + f'<div>{esc(text)}</div></div>')
            blocks.append(
                f'<div class="card {esc(block["kind"])}"><div class="ttl">{esc(block["title"])}</div>'
                f'<div class="tiles">{tiles}</div>{notes}' + why_html + "</div>")
            continue
        blocks.append(
            f'<div class="card {esc(block["kind"])}"><div class="ttl">{esc(block["title"])}</div>'
            + "".join(f'<div class="ln">{esc(line)}</div>' for line in block.get("lines", []))
            + why_html + "</div>")
    headline_kind = esc(summary.get("kind", "ok"))
    badge = "✓" if headline_kind == "ok" else "!"
    title = esc(summary.get("title", "Export finished"))
    subtitle = esc(summary.get("subtitle", ""))
    elapsed = summary.get("elapsedS")
    elapsed_html = f'<div class="time">{elapsed:.1f} s</div>' if elapsed is not None else ""
    blocks_html = "".join(blocks)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
body{{font-family:'Segoe UI',Arial,sans-serif;margin:0;padding:16px;background:#f5f6f7;color:#222;font-size:13px}}
.head{{display:flex;align-items:center;gap:10px;margin-bottom:12px}}
.badge{{width:28px;height:28px;border-radius:14px;color:#fff;font-weight:700;display:flex;align-items:center;justify-content:center}}
.badge.ok{{background:#2e7d32}}.badge.warn{{background:#b26a00}}.badge.error{{background:#c62828}}
h1{{font-size:16px;margin:0}} .sub{{color:#666;font-size:12px}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:6px;overflow:hidden;box-shadow:0 1px 2px #0002}}
th{{text-align:left;color:#666;font-weight:500;width:34%;padding:6px 10px;border-bottom:1px solid #eee}}
td{{padding:6px 10px;border-bottom:1px solid #eee;word-break:break-all}}
.card{{margin-top:12px;padding:10px 12px;border-radius:6px;background:#fff;border-left:4px solid #888;box-shadow:0 1px 2px #0002}}
.card.ok{{border-color:#2e7d32}}.card.warn{{border-color:#b26a00}}.card.error{{border-color:#c62828}}
.card.tip{{border-color:#1565c0;background:#e3f2fd}} .card.tip .ttl{{color:#0d47a1}} .card.tip .ln{{font-family:inherit;font-size:13px;word-break:normal;color:#0d2b55}}
.ttl{{font-weight:600;margin-bottom:4px}} .ln{{font-family:Consolas,monospace;font-size:12px;word-break:break-all;color:#333}}
.time{{margin-left:auto;text-align:right;font-size:18px;font-weight:600;color:#333}}
.time::before{{content:'Total time';display:block;font-size:11px;font-weight:400;color:#666}}
.why{{margin-top:8px;padding:8px 10px;background:#fff8e1;border-radius:4px}}
.card.error .why{{background:#ffebee}} .wt{{font-weight:600}} ul{{margin:4px 0 4px 18px;padding:0}}
.fix{{margin-top:4px;color:#444;font-style:italic}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;margin-top:6px}}
.tile{{background:#f5f6f7;border-radius:6px;padding:8px 10px}} .tile.ok{{background:#e8f5e9}}
.tl{{font-size:11px;color:#666}} .tv{{font-size:16px;font-weight:600;margin-top:2px}}
.note{{margin-top:8px;padding:8px 10px;border-radius:6px;background:#f5f6f7}}
.note.warn{{background:#fff3e0;border-left:3px solid #b26a00}} .nt{{font-weight:600;color:#8a4f00;margin-bottom:2px}}
</style></head><body>
<div class="head"><div class="badge {headline_kind}">{badge}</div>
<div><h1>{title}</h1><div class="sub">{subtitle}</div></div>{elapsed_html}</div>
<table>{rows}</table>{blocks_html}
</body></html>"""


def _result_palette_size(summary, width=620):
    """Estimate a palette size that shows the whole result without manual resizing."""
    chars = max(40, (width - 80) // 8)
    def rows_for(text):
        return max(1, -(-len(str(text)) // chars))
    height = 130 + sum(max(1, rows_for(v) if len(str(v)) > 30 else 1) * 38
                       for _, v in summary.get("rows", []))
    for block in summary.get("blocks", []):
        height += 70 + 20 * sum(rows_for(l) for l in block.get("lines", []))
        if block.get("stats"):
            height += 60 + 24 * len(block.get("lines", []))
        why = block.get("failure")
        if why:
            height += 60 + 22 * sum(rows_for(l) for l in why.get("lines", [])) + 22 * rows_for(why.get("fix", ""))
    return width, min(max(height, 360), 1100)


def _show_result(summary):
    """Show the result in an HTML palette; fall back to a message box."""
    try:
        import tempfile
        out_dir = os.path.join(tempfile.gettempdir(), "BendCNCExport")
        os.makedirs(out_dir, exist_ok=True)
        page = os.path.join(out_dir, "result.html")
        with open(page, "w", encoding="utf-8") as f:
            f.write(_render_result_html(summary))
        url = "file:///" + page.replace("\\", "/")
        existing = _ui.palettes.itemById(RESULT_PALETTE_ID)
        if existing:
            existing.deleteMe()
        width, height = _result_palette_size(summary)
        try:
            vp = adsk.core.Application.get().activeViewport
            width, height = min(width, vp.width - 40), min(height, vp.height - 40)
            left, top = max(0, (vp.width - width) // 2), max(0, (vp.height - height) // 2)
        except Exception:
            left = top = None
        palette = _ui.palettes.add(RESULT_PALETTE_ID, "BendCNC Export", url, True, True, True, width, height)
        palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
        palette.setSize(width, height)
        if left is not None:
            palette.setPosition(left, top)
        palette.isVisible = True
    except Exception:
        lines = [summary.get("title", ""), ""] + [f"{k}: {v}" for k, v in summary.get("rows", [])]
        for block in summary.get("blocks", []):
            lines += ["", block["title"]] + list(block.get("lines", []))
            why = block.get("failure")
            if why:
                lines += ["Why: " + why["reason"]] + list(why.get("lines", [])) + [why.get("fix", "")]
        _ui.messageBox("\n".join(lines), COMMAND_NAME)


def _read_dialog(inputs):
    def val(input_id, attr="value"):
        item = inputs.itemById(input_id)
        return getattr(item, attr) if item else None

    body_item = inputs.itemById("body").selectedItem
    material_item = inputs.itemById("material").selectedItem
    dest_item = inputs.itemById("destination").selectedItem
    candidates = _dialog_state["candidates"]
    body_key = None
    if body_item and candidates:
        body_key = _body_key(candidates[body_item.index][0])
    material = material_item.name if material_item else MATERIAL_AUTO
    return {
        "candidate_body_key": body_key,
        "material_override": None if material == MATERIAL_AUTO else material,
        "fileName": (val("fileName") or "").strip(),
        "destination": dest_item.name if dest_item else DEST_SAVE,
        "pressHost": (val("pressHost") or "").strip(),
        "pressUser": (val("pressUser") or "").strip(),
        "pressPort": int(val("pressPort") or DEFAULT_PRESS_PORT),
        "pressDir": (val("pressDir") or "").strip(),
        "pressKey": (val("pressKey") or "").strip(),
        "overwriteRemote": bool(val("overwriteRemote")),
        "openFolder": bool(val("openFolder")),
        "embedStep": bool(val("embedStep")),
        "planSequence": bool(val("planSequence")),
        "plannerMode": "full" if getattr(val("plannerMode", "selectedItem"), "name", "") == "Full" else "lite",
        "body_index": body_item.index if body_item and candidates else None,
    }


class BendCNCExportCommandCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            cmd = args.command
            cmd.okButtonText = "Export"
            cmd.setDialogInitialSize(520, 600)
            cmd.setDialogMinimumSize(440, 360)
            inputs = cmd.commandInputs
            settings = load_settings()
            app = adsk.core.Application.get()
            design = adsk.fusion.Design.cast(app.activeProduct)

            candidates = _collect_sheet_metal_candidates(design) if design else []
            _dialog_state["candidates"] = candidates
            selected = _resolve_selected_sheet_metal_candidates(candidates)
            selected_key = _body_key(selected[0][0]) if selected else None

            count = len(candidates)
            inputs.addTextBoxCommandInput(
                "header", "",
                f'<b>BendCNC Export</b> &nbsp;<span style="color:#777">v{ADDIN_VERSION}</span><br>'
                + (_status_html(f"{count} sheet metal bod{'y' if count == 1 else 'ies'} found", "ok")
                   if count else _status_html("No sheet metal body in this design", "error")),
                2, True)

            part_group = inputs.addGroupCommandInput("partGroup", "Part")
            part_inputs = part_group.children
            body_dd = part_inputs.addDropDownCommandInput(
                "body", "Sheet metal body", adsk.core.DropDownStyles.TextListDropDownStyle)
            if not candidates:
                body_dd.listItems.add("(no sheet metal body found)", True)
                body_dd.isEnabled = False
            for i, (body, comp, label) in enumerate(candidates):
                is_default = (_body_key(body) == selected_key) if selected_key else i == 0
                body_dd.listItems.add(label, is_default)
            default_name = ""
            if candidates:
                idx = body_dd.selectedItem.index if body_dd.selectedItem else 0
                body, comp, _ = candidates[idx]
                default_name = _build_export_display_name(design, comp, body)
            body_dd.tooltip = "Sheet metal body to export (defaults to the current selection)."
            name_in = part_inputs.addStringValueInput("fileName", "File name", _safe_file_stem(default_name))
            name_in.tooltip = "Name without extension; also used as the file name on the press."

            material_dd = part_inputs.addDropDownCommandInput(
                "material", "Material", adsk.core.DropDownStyles.TextListDropDownStyle)
            material_dd.listItems.add(MATERIAL_AUTO, True)
            for name in sorted(load_materials_db().get("materials", {}).keys()):
                material_dd.listItems.add(name, False)
            material_dd.tooltip = "Overrides tensile strength, springback and K-factor from materials_db.json."

            out_group = inputs.addGroupCommandInput("outputGroup", "Output")
            out_inputs = out_group.children
            dest_dd = out_inputs.addDropDownCommandInput(
                "destination", "Destination", adsk.core.DropDownStyles.TextListDropDownStyle)
            for name in (DEST_SAVE, DEST_SEND, DEST_BOTH):
                dest_dd.listItems.add(name, settings["destination"] == name)
            if not dest_dd.selectedItem:
                dest_dd.listItems.item(0).isSelected = True
            dest_dd.tooltip = "Save locally, upload directly to the press brake, or both."
            out_inputs.addBoolValueInput("openFolder", "Open folder after saving", True, "", bool(settings["openFolder"]))
            debug = _debug_mode(settings)
            # User mode: STEP always embedded (the press needs it), option hidden.
            step_in = out_inputs.addBoolValueInput("embedStep", "Embed STEP model", True, "",
                                                   bool(settings.get("embedStep", True)) if debug else True)
            step_in.tooltip = "Includes the component STEP (base64 + SHA-256) inside the .bend file. Larger file."
            step_in.isVisible = debug
            plan_in = out_inputs.addBoolValueInput("planSequence", "Plan 3D collision-free sequence", True, "",
                                                   bool(settings.get("planSequence", True)))
            plan_in.tooltip = ("Runs the unfold 3D planner here (node + Python/shapely, up to ~2 min) and embeds "
                               "the order, pre-bends and stations; the press applies it without planning.")
            mode_dd = out_inputs.addDropDownCommandInput(
                "plannerMode", "Planner mode", adsk.core.DropDownStyles.TextListDropDownStyle)
            full = settings.get("plannerMode") == "full"
            mode_dd.listItems.add("Lite", not full)
            mode_dd.listItems.add("Full", full)
            mode_dd.isEnabled = plan_in.value
            mode_dd.tooltip = ("Lite tries compatible tooling layouts first. Full explores more alternatives. "
                               "Both validate the selected bends, entry and withdrawal for collisions.")

            press_group = inputs.addGroupCommandInput("pressGroup", "Press brake")
            press_inputs = press_group.children
            host_in = press_inputs.addStringValueInput("pressHost", "Hostname", str(settings["pressHost"]))
            host_in.tooltip = "Press brake hostname or IP (e.g. bendcnc.local)."
            press_inputs.addBoolValueInput("overwriteRemote", "Overwrite existing file", True, "", bool(settings["overwriteRemote"]))
            test_btn = press_inputs.addBoolValueInput("testConnection", "Test connection", False, "", False)
            test_btn.text = "Test connection"
            test_btn.isVisible = debug
            pair_btn = press_inputs.addBoolValueInput("pairPress", "Pair with press", False, "", False)
            pair_btn.text = "Pair with press"
            pair_btn.tooltip = ("On the press open Settings > CAD PC Access > PAIR CAD PC and enter the code. "
                                "This PC then can upload parts and read the press tooling and material preferences.")
            auto_in = press_inputs.addBoolValueInput("autoPair", "Auto-pair", True, "", False)
            auto_in.tooltip = ("Pair now without approval on the press screen. Only works when exactly one "
                               "press is on this network; shown only while this PC is not paired.")
            press_inputs.addTextBoxCommandInput("targetSummary", "Target", "", 1, True)
            press_inputs.addTextBoxCommandInput("pressStatus", "Status", _status_html("Not tested"), 2, True)

            adv_group = inputs.addGroupCommandInput("pressAdvanced", "Press connection settings")
            try:
                adv_group.isExpanded = False
            except Exception:
                pass  # some Fusion builds refuse to fold before the dialog is shown
            adv = adv_group.children
            adv.addStringValueInput("pressUser", "SSH user", str(settings["pressUser"]))
            adv.addIntegerSpinnerCommandInput("pressPort", "SSH port", 1, 65535, 1, int(settings["pressPort"]))
            adv.addStringValueInput("pressDir", "Import folder", str(settings["pressDir"]))
            key_in = adv.addStringValueInput("pressKey", "SSH key", str(settings["pressKey"]))
            key_in.tooltip = "Private key path; empty uses the default ssh agent/keys."
            _press_inputs_visible(inputs, dest_dd.selectedItem.name)
            _refresh_press_status(inputs)

            on_execute = BendCNCExportCommandExecuteHandler()
            cmd.execute.add(on_execute)
            _handlers.append(on_execute)
            on_changed = BendCNCExportInputChangedHandler()
            cmd.inputChanged.add(on_changed)
            _handlers.append(on_changed)
            on_validate = BendCNCExportValidateHandler()
            cmd.validateInputs.add(on_validate)
            _handlers.append(on_validate)
        except Exception:
            _ui.messageBox(f"Command creation failed:\n{traceback.format_exc()}")


class BendCNCExportInputChangedHandler(adsk.core.InputChangedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            changed = args.input
            # args.inputs is only the changed input's group; nested groups need the root collection.
            inputs = changed.parentCommand.commandInputs
            if changed.id == "destination":
                _press_inputs_visible(inputs, changed.selectedItem.name)
            elif changed.id == "planSequence":
                inputs.itemById("plannerMode").isEnabled = bool(changed.value)
            elif changed.id == "body":
                candidates = _dialog_state["candidates"]
                if candidates and changed.selectedItem:
                    app = adsk.core.Application.get()
                    design = adsk.fusion.Design.cast(app.activeProduct)
                    body, comp, _ = candidates[changed.selectedItem.index]
                    inputs.itemById("fileName").value = _safe_file_stem(
                        _build_export_display_name(design, comp, body))
            elif changed.id in ("pressHost", "pressUser", "pressPort", "pressDir"):
                _refresh_target_summary(inputs)
                _refresh_press_status(inputs)
            elif changed.id == "pairPress" or (changed.id == "autoPair" and changed.value):
                auto = changed.id == "autoPair"
                status = inputs.itemById("pressStatus")
                status.formattedText = _status_html("Searching the network for the press..." if auto
                                                    else "Waiting for approval on the press screen (60 s)...")
                adsk.doEvents()
                try:
                    host = inputs.itemById("pressHost").value
                    paired = _run_keeping_ui_alive(auto_pair_with_press if auto else (lambda: pair_with_press(host)))
                    if auto:
                        inputs.itemById("pressHost").value = paired["pressHost"]
                        changed.value = False
                        changed.isVisible = False
                    for key in ("pressUser", "pressKey", "pressDir"):
                        inputs.itemById(key).value = paired[key]
                    settings = load_settings()
                    settings.update({k: paired[k] for k in ("pressUser", "pressKey", "pressDir")})
                    if auto:
                        settings["pressHost"] = paired["pressHost"]
                    save_settings(settings)
                    _press_inputs_visible(inputs, inputs.itemById("destination").selectedItem.name)
                    status.formattedText = _status_html(
                        f"✓ Paired with {paired['remoteHostname'] or paired['pressHost']} (upload + tooling/material read)", "ok")
                except Exception as e:
                    if auto:
                        changed.value = False
                    status.formattedText = _status_html(f"✗ {(str(e).splitlines() or ['error'])[0]}", "error")
            elif changed.id == "testConnection":
                status = inputs.itemById("pressStatus")
                status.formattedText = _status_html("Testing...")
                adsk.doEvents()
                try:
                    opts = _read_dialog(inputs)
                    info = test_press_connection(opts["pressHost"], opts["pressUser"], opts["pressPort"],
                                                 opts["pressDir"], opts["pressKey"])
                    if info["dirWritable"]:
                        status.formattedText = _status_html(
                            f"✓ Connected to {info['remoteHostname'] or opts['pressHost']}, import folder writable", "ok")
                    else:
                        status.formattedText = _status_html(
                            f"Connected to {info['remoteHostname'] or opts['pressHost']}; folder will be created", "warn")
                except Exception as e:
                    status.formattedText = _status_html(f"✗ {(str(e).splitlines() or ['error'])[0]}", "error")
        except Exception:
            if _ui:
                _ui.messageBox(f"BendCNC dialog error:\n{traceback.format_exc()}")


class BendCNCExportValidateHandler(adsk.core.ValidateInputsEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            inputs = args.inputs
            ok = bool(_dialog_state["candidates"]) and bool(inputs.itemById("fileName").value.strip())
            dest = inputs.itemById("destination").selectedItem
            if ok and dest and dest.name != DEST_SAVE:
                try:
                    validate_press_target(inputs.itemById("pressHost").value, inputs.itemById("pressUser").value,
                                          inputs.itemById("pressDir").value, inputs.itemById("pressPort").value)
                except Exception:
                    ok = False
            args.areInputsValid = ok
        except Exception:
            args.areInputsValid = True


class BendCNCExportCommandExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        started = time.time()
        press_snapshot = None
        try:
            app = adsk.core.Application.get()
            design = adsk.fusion.Design.cast(app.activeProduct)
            if not design:
                _ui.messageBox("No active Fusion 360 design.\nPlease open a sheet metal part.")
                return

            opts = _read_dialog(args.command.commandInputs)
            settings = load_settings()
            settings.update({k: opts[k] for k in ("destination", "pressHost", "pressUser",
                                                  "pressPort", "pressDir", "pressKey", "overwriteRemote",
                                                  "openFolder", "embedStep", "planSequence", "plannerMode")})

            # Ask where to save before any heavy work; Cancel aborts with nothing done.
            ext = BEND_EXTENSION
            saved_path = None
            if opts["destination"] in (DEST_SAVE, DEST_BOTH):
                dlg = _ui.createFileDialog()
                dlg.title = "Save BendCNC File"
                dlg.filter = "BendCNC Files (*.bend);;All Files (*.*)"
                if settings.get("lastFolder") and os.path.isdir(settings["lastFolder"]):
                    dlg.initialDirectory = settings["lastFolder"]
                dlg.initialFilename = f"{_safe_file_stem(opts['fileName'] or design.rootComponent.name)}{ext}"
                dlg.isMultiSelectEnabled = False
                if dlg.showSave() != adsk.core.DialogResults.DialogOK:
                    return
                saved_path = _with_bend_extension(dlg.filename)
            started = time.time()
            timing_reset()
            if opts["planSequence"] and settings.get("pressHost"):
                press_snapshot = _ExportPressData(settings)

            with _timed("export bend data (total)"):
                bend_data = export_bend_data(design, opts)
            failure_reason = _schema_v5_export_failure_reason(bend_data)
            if failure_reason:
                dump_line = ""
                try:
                    import tempfile
                    dump_dir = os.path.join(tempfile.gettempdir(), "BendCNCExport")
                    os.makedirs(dump_dir, exist_ok=True)
                    dump_path = os.path.join(dump_dir, "last-v5-failure.json")
                    write_bend_file(bend_data, dump_path)
                    dump_line = f"Diagnostic payload: {dump_path}\n\n"
                except Exception:
                    pass
                _ui.messageBox(
                    "Export stopped because authoritative schema-v5 geometry could not be proven.\n\n"
                    f"Reason: {failure_reason}\n\n"
                    f"{dump_line}"
                    "No schema-v4 file was written. Update/restart the BendCNC exporter or "
                    "report this geometry so the v5 subdivision can be corrected.",
                    COMMAND_NAME
                )
                return

            file_stem = _safe_file_stem(opts["fileName"] or bend_data.get("part", {}).get("fileName")
                                        or design.rootComponent.name)
            bend_data["part"]["fileName"] = file_stem
            step_note = None
            def embed_selected_step():
                nonlocal step_note
                if step_note is not None or not opts["embedStep"]:
                    return
                try:
                    candidates = _dialog_state["candidates"]
                    index = opts.get("body_index") or 0
                    body = candidates[index][0]
                    with _timed("STEP export"):
                        step_bytes = _export_step_bytes(body, file_stem)
                    model = embed_step(bend_data, step_bytes, f"{file_stem}.step", source="body")
                    step_note = {"kind": "ok", "row": ("STEP", f"Embedded · {model['sizeBytes'] / 1024:.1f} KB")}
                except Exception as e:
                    step_note = {"kind": "warn", "title": "STEP not embedded",
                                 "lines": [str(e).splitlines()[0] if str(e) else "unknown error"]}
            if not opts["planSequence"]:
                embed_selected_step()
            plan_note = None
            if opts["planSequence"]:
                progress = _ui.createProgressDialog()
                progress.isCancelButtonShown = True
                progress.cancelButtonText = "Cancel planning"
                progress.show("BendCNC - 3D sequence planning", "Starting planner...", 0, 100, 0)
                adsk.doEvents()
                plan_started = time.time()
                press_data = None
                def collect_press():
                    nonlocal press_data
                    press_data = press_snapshot.collect(progress) if press_snapshot else {}
                    return press_data
                try:
                    # A temporary Fusion design is needed for multi-body components.
                    # If the catalog has arrived, overlap this longer native STEP with
                    # the solver. All native CAD calls still run on the main thread.
                    defer_step = False
                    if opts["embedStep"] and press_snapshot and not press_snapshot.thread.is_alive():
                        try:
                            selected = _dialog_state["candidates"][opts.get("body_index") or 0][0]
                            defer_step = selected.parentComponent.bRepBodies.count > 1
                        except (AttributeError, IndexError, RuntimeError):
                            pass
                    planned = plan_bend_sequence(bend_data, settings, _progress_runner(progress),
                                                 keep_artifacts=True,
                                                 press_data=collect_press if opts["embedStep"] else collect_press(),
                                                 prepare_export=embed_selected_step if opts["embedStep"] else None,
                                                 step_during_search=defer_step)
                    embed_selected_step()
                    if (planned.get("failure") or {}).get("exporterBug"):
                        # The stored flat does not match the 3D body (e.g. a recovered
                        # document). Regenerate it once and plan again.
                        progress.message = "Flat pattern does not match the 3D body. Regenerating..."
                        adsk.doEvents()
                        body, comp, _ = _dialog_state["candidates"][opts.get("body_index") or 0]
                        ok, why = regenerate_flat_pattern(design, comp, body)
                        if ok:
                            old_model = bend_data.get("stepModel")
                            bend_data = export_bend_data(design, opts)
                            bend_data["part"]["fileName"] = file_stem
                            if old_model is not None:
                                bend_data["stepModel"] = old_model
                            planned = plan_bend_sequence(bend_data, settings, _progress_runner(progress),
                                                         keep_artifacts=True, press_data=press_data)
                            planned.setdefault("shapeNotes", []).insert(
                                0, "Flat pattern regenerated from the 3D body (stored one did not match).")
                        else:
                            failure = planned["failure"]
                            failure["fix"] = ("Delete the Flat Pattern in the browser and export again "
                                              f"(automatic regeneration failed: {why}).")
                    plan_s = time.time() - plan_started
                    timing_step("3D planning (total)", plan_s)
                    die_warn = any(l.startswith("WARNING") for l in planned.get("dieNotes", [])
                                   + planned.get("shapeNotes", []))
                    tooling = ("press catalog" if planned.get("tooling") == "press"
                               else "LOCAL catalog (press unreachable)")
                    failure = planned.get("failure")
                    plan_note = {"kind": "ok" if planned["verified"] and not die_warn else "warn",
                                 "title": "3D sequence verified" if planned["verified"]
                                 else "3D sequence NOT verified",
                                 "lines": [f"{planned['strokes']} strokes · {plan_s:.1f} s · tooling: {tooling}"]
                                 + ([] if failure else planned.get("shapeNotes", []))
                                 + [l for l in planned.get("dieNotes", []) if not l.startswith("TIP: ")]
                                 + (["Planner: " + _unfold_engine_label(settings)] if DEV_MODE or settings.get("debugMode") else []),
                                 "stats": [("Strokes", str(planned["strokes"])), ("Planning", f"{plan_s:.1f} s"),
                                           ("Tooling", "Press catalog" if planned.get("tooling") == "press" else "LOCAL catalog")],
                                 "failure": failure, "verified": bool(planned["verified"])}
                    tips = [l[5:] for l in planned.get("dieNotes", []) if l.startswith("TIP: ")]
                    if tips:
                        plan_note["tips"] = tips
                    if planned.get("sideToleranceNotes"):
                        plan_note["sideTolerance"] = planned["sideToleranceNotes"]
                except Exception as e:
                    msg = str(e).splitlines()[0] if str(e) else "unknown error"
                    plan_note = {"kind": "warn", "title": "3D sequence not planned",
                                 "lines": [f"Stopped after {time.time() - plan_started:.1f} s"],
                                 "failure": {"reason": msg, "lines": [],
                                             "fix": "The press uses its heuristic order."}}
                finally:
                    progress.hide()
                    # Missing planner/interpreter still produces the requested embedded STEP.
                    embed_selected_step()
            import tempfile
            report_dir = os.path.join(tempfile.gettempdir(), "BendCNCExport")
            if saved_path is None:
                os.makedirs(report_dir, exist_ok=True)
                saved_path = os.path.join(report_dir, f"{file_stem}{ext}")

            with _timed("write .bend file"):
                if bend_data.get("unfoldPlan"):
                    bend_data["unfoldPlan"]["exportTiming"] = {
                        "wallSecondsBeforeWrite": round(time.time() - started, 3),
                        "steps": [{"step": name, "seconds": seconds} for name, seconds in _TIMINGS]}
                saved_path, digest, size = write_bend_file(bend_data, saved_path)
            json_size = len(bend_json_bytes(bend_data))
            if opts["destination"] != DEST_SEND:
                settings["lastFolder"] = os.path.dirname(saved_path)
            save_settings(settings)

            extra_rows = [step_note["row"]] if step_note and "row" in step_note else []
            blocks = [b for b in (step_note, plan_note) if b and "row" not in b]
            if plan_note and plan_note.get("tips"):
                blocks.append({"kind": "tip", "title": "Tooling tip: avoid the tool change",
                               "lines": plan_note.pop("tips")})
            if plan_note and plan_note.get("sideTolerance"):
                blocks.append({"kind": "warn", "title": "Punch side tolerance over 0.5 in",
                               "lines": plan_note.pop("sideTolerance")})
            kind = "ok"
            if bend_data.get("exporterWarnings"):
                blocks.insert(0, {"kind": "warn", "title": "Bend direction conflict",
                                  "lines": list(bend_data["exporterWarnings"])})
                kind = "warn"
            if opts["destination"] != DEST_SEND:
                extra_rows.append(("Saved to", saved_path))
            if opts["destination"] in (DEST_SEND, DEST_BOTH):
                try:
                    sent = send_to_press(saved_path, opts["pressHost"], opts["pressUser"], opts["pressPort"],
                                         opts["pressDir"], opts["pressKey"], overwrite=opts["overwriteRemote"])
                    extra_rows.append(("Sent to press", f"{sent['host']}:{sent['remotePath']} (SHA-256 verified)"))
                except Exception as e:
                    kind = "error"
                    blocks.append({"kind": "error", "title": "Transfer to press failed",
                                   "lines": _transfer_error_lines(e)})

            if opts["openFolder"] and opts["destination"] != DEST_SEND:
                try:
                    os.startfile(os.path.dirname(saved_path))
                except Exception:
                    pass

            n_bends = len(bend_data["bends"])
            mat = bend_data["material"]["name"]
            thick = bend_data["material"]["thickness_in"]
            if kind == "ok" and plan_note and plan_note["kind"] != "ok":
                kind = "warn"
            total_s = time.time() - started
            try:
                extra_rows.append(("Log", write_timing_report(report_dir, total_s, {"file": saved_path})))
            except Exception:
                pass
            # Technical rows only with "debugMode": true in settings.json.
            debug = DEV_MODE or bool(load_settings().get("debugMode"))
            hidden = set() if debug else {"Thickness via", "Bend method", "File", "Exporter", "Log"}
            _show_result({
                "kind": kind,
                "title": ("Exported, but transfer failed" if kind == "error"
                          else "Export finished" if kind == "ok"
                          else "Exported, 3D sequence not verified" if plan_note and not plan_note.get("verified")
                          else "Exported with warnings"),
                "subtitle": f"{file_stem}{ext}",
                "elapsedS": total_s,
                "rows": [r for r in [
                    ("Part", bend_data["part"]["name"]),
                    ("Material", f"{mat} · {thick} in"),
                    ("Bends", n_bends),
                    ("Flat size", f"{bend_data['flatPattern']['width_in']} × {bend_data['flatPattern']['length_in']} in"),
                    ("Thickness via", bend_data["material"].get("thickness_detect", "?")),
                    ("Bend method", bend_data["flatPattern"].get("bend_method", "?")),
                    ("File", f"{size / 1024:.1f} KB compressed ({json_size / 1024:.1f} KB uncompressed)"
                             f" · SHA-256 {digest[:12]}"),
                    ("Exporter", f"{ADDIN_VERSION} ({GENERATOR_REVISION})"),
                ] + extra_rows if r[0] not in hidden],
                "blocks": blocks,
            })

        except ExportCancelled:
            return
        except Exception as e:
            _ui.messageBox(f"Export failed:\n{str(e)}\n\n{traceback.format_exc()}")
        finally:
            if press_snapshot:
                press_snapshot.close()


# --------------------------------------------------------------------------- #
#  Add-in lifecycle
# --------------------------------------------------------------------------- #

def run(context):
    global _app, _ui
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface

        # Create command definition
        cmd_defs = _ui.commandDefinitions
        existing = cmd_defs.itemById(COMMAND_ID)
        if existing:
            existing.deleteMe()

        resource_folder = os.path.join(os.path.dirname(__file__), COMMAND_RESOURCE_FOLDER)
        cmd_def = cmd_defs.addButtonDefinition(
            COMMAND_ID,
            COMMAND_NAME,
            COMMAND_DESC,
            resource_folder
        )

        # Connect handler
        on_created = BendCNCExportCommandCreatedHandler()
        cmd_def.commandCreated.add(on_created)
        _handlers.append(on_created)

        # Add a dedicated panel in the Utilities tab and promote the command as a visible toolbar button.
        workspace = _ui.workspaces.itemById(WORKSPACE_ID)
        tools_tab = workspace.toolbarTabs.itemById(TOOLS_TAB_ID) if workspace else None
        tools_panel = tools_tab.toolbarPanels.itemById(PANEL_ID) if tools_tab else None
        if tools_tab and not tools_panel:
            tools_panel = tools_tab.toolbarPanels.add(PANEL_ID, PANEL_NAME, SCRIPTS_PANEL_ID, False)
        if tools_panel:
            existing_ctrl = tools_panel.controls.itemById(COMMAND_ID)
            if existing_ctrl:
                existing_ctrl.deleteMe()
            ctrl = tools_panel.controls.addCommand(cmd_def, "", True)
            ctrl.isPromotedByDefault = True
            ctrl.isPromoted = True


    except Exception:
        if _ui:
            _ui.messageBox(f"Add-in startup failed:\n{traceback.format_exc()}")


def stop(context):
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface

        palette = ui.palettes.itemById(RESULT_PALETTE_ID)
        if palette:
            palette.deleteMe()

        # Clean up command
        cmd_def = ui.commandDefinitions.itemById(COMMAND_ID)
        if cmd_def:
            cmd_def.deleteMe()

        # Remove from the dedicated Utilities panel
        workspace = ui.workspaces.itemById(WORKSPACE_ID)
        tools_tab = workspace.toolbarTabs.itemById(TOOLS_TAB_ID) if workspace else None
        tools_panel = tools_tab.toolbarPanels.itemById(PANEL_ID) if tools_tab else None
        if tools_panel:
            ctrl = tools_panel.controls.itemById(COMMAND_ID)
            if ctrl:
                ctrl.deleteMe()
            tools_panel.deleteMe()

    except Exception:
        pass
