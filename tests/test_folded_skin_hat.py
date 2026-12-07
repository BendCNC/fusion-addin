from test_export_geometry import EXPORTER


def test_symmetric_hat_equal_lengths_keeps_reported_directions():
    bends = [
        {"id": 1, "length_in": 1.378, "chainDepth": 0, "sequenceHint": 1, "direction": "UP"},
        {"id": 2, "length_in": 1.378, "chainDepth": 0, "sequenceHint": 2, "direction": "UP"},
        {"id": 3, "length_in": 1.378, "chainDepth": 1, "sequenceHint": 3, "direction": "DOWN", "parentBendId": 1},
        {"id": 4, "length_in": 1.378, "chainDepth": 1, "sequenceHint": 4, "direction": "DOWN", "parentBendId": 2},
    ]
    skins = [
        {"length_in": 1.378, "skin": 0, "featureOrder": 1},
        {"length_in": 1.378, "skin": 1, "featureOrder": 2},
        {"length_in": 1.378, "skin": 0, "featureOrder": 3},
        {"length_in": 1.378, "skin": 1, "featureOrder": 4},
    ]
    out = EXPORTER._apply_folded_skin_directions(bends, skins)
    dirs = {b["id"]: b["direction"] for b in out}
    assert dirs[1] == dirs[2] == "UP"
    assert dirs[3] == dirs[4] == "DOWN"
    assert all(b.get("directionSource") != "foldedSkin" for b in out)


def _hat(dir2):
    xs = {1: 0.8134, 3: 2.5401, 4: 10.5389, 2: 12.2656}
    parents = {1: None, 2: None, 3: 1, 4: 2}
    reported = {1: "UP", 2: dir2, 3: "DOWN", 4: "DOWN"}
    bends = [{"id": i, "length_in": 1.378, "chainDepth": 0 if parents[i] is None else 1,
              "sequenceHint": i, "parentBendId": parents[i], "direction": reported[i],
              "hinge_start_x_in": xs[i], "hinge_start_y_in": 0.0,
              "hinge_end_x_in": xs[i], "hinge_end_y_in": 1.378} for i in (1, 2, 3, 4)]
    # Folded cylinders in timeline order: bend1, bend2, bend3, bend4.
    skins = [
        {"length_in": 1.378, "skin": 0, "featureOrder": 1, "adjacent": [2]},
        {"length_in": 1.378, "skin": 0, "featureOrder": 2, "adjacent": [3]},
        {"length_in": 1.378, "skin": 1, "featureOrder": 3, "adjacent": [0, 3]},
        {"length_in": 1.378, "skin": 1, "featureOrder": 4, "adjacent": [1, 2]},
    ]
    return bends, skins


def test_topology_matches_symmetric_hat():
    bends, skins = _hat("UP")
    out = EXPORTER._apply_folded_skin_directions(bends, skins)
    assert {b["id"]: b["direction"] for b in out} == {1: "UP", 2: "UP", 3: "DOWN", 4: "DOWN"}


def test_topology_corrects_wrong_reported_root():
    bends, skins = _hat("DOWN")
    out = EXPORTER._apply_folded_skin_directions(bends, skins)
    dirs = {b["id"]: b["direction"] for b in out}
    assert dirs[1] == dirs[2]
    assert dirs[3] == dirs[4] != dirs[1]
