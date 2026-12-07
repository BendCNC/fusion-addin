"""Synthetic folded sheet-metal parts as face/adjacency graphs (inches).

Each part is a tree of rectangular panels. A bend folds its child panel through
``turn_deg`` toward the flat +Z side (UP) or -Z side (DOWN) around a hinge line of
the parent; the inner cylinder (radius R) is tangent to the inside skin and the
outer cylinder (R + T) to the outside skin, exactly like a Fusion B-rep. The
returned faces/neighbors use the format of BendCNC._folded_body_faces, the flat
graph that of sheetMetalGraph, and the anchor that of flatPattern.foldedTopAnchor.
"""
import math

T = 0.06
R = 0.03
K = 0.44


def _add(p, q):
    return tuple(a + b for a, b in zip(p, q))


def _scale(p, s):
    return tuple(a * s for a in p)


def _sub(p, q):
    return tuple(a - b for a, b in zip(p, q))


def _hinge_fold(h0, d, a, turn_deg, up):
    """Affine fold (flat coords -> coords of the parent's flat frame) of the region
    beyond the hinge line through h0 (direction d, outward a, both in XY)."""
    th = math.radians(turn_deg)
    ba = th * (R + K * T)
    s_, c_ = math.sin(th), math.cos(th)

    def f(p):
        rel = (p[0] - h0[0], p[1] - h0[1])
        along = rel[0] * d[0] + rel[1] * d[1]
        s = rel[0] * a[0] + rel[1] * a[1] - ba
        h = p[2]
        if up:
            ca, cz = 0.0, T + R
            rho = R + T - h
            u = ca + rho * s_ + s * c_
            z = cz - rho * c_ + s * s_
        else:
            ca, cz = 0.0, -R
            rho = R + h
            u = ca + rho * s_ + s * c_
            z = cz + rho * c_ - s * s_
        return (h0[0] + along * d[0] + u * a[0], h0[1] + along * d[1] + u * a[1], z)

    return f, ba


def _compose(outer, inner):
    return lambda p: outer(inner(p))


def _lin(f, v):
    o = f((0.0, 0.0, 0.0))
    return _sub(f(v), o)


def _unit(v):
    n = math.sqrt(sum(x * x for x in v))
    return tuple(x / n for x in v)


def build_part(spec, flip=False):
    """spec: {"root": (x0, y0, x1, y1), "bends": [(id, parent, edge, turn, dir,
    flange_len, (a0, a1) or None)]}; edge in {"+x", "-x", "+y", "-y"}; parent is
    "ROOT" or a bend id (the child panel of that bend). Returns dict with graph,
    faces, neighbors, anchor, expected."""
    ident = lambda p: tuple(p)
    x0, y0, x1, y1 = spec["root"]
    panels = {"ROOT": {"poly": [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], "fold": ident,
                       "rect": (x0, y0, x1, y1)}}
    cylinders, expected, edges = {}, {}, []
    for bid, parent, edge, turn, direction, flen, span in spec["bends"]:
        pp = panels["ROOT" if parent == "ROOT" else "P" + parent]
        px0, py0, px1, py1 = pp["rect"]
        if edge == "+x":
            h0, d, a, hi = (px1, py0), (0.0, 1.0), (1.0, 0.0), py1 - py0
        elif edge == "-x":
            h0, d, a, hi = (px0, py1), (0.0, -1.0), (-1.0, 0.0), py1 - py0
        elif edge == "+y":
            h0, d, a, hi = (px1, py1), (-1.0, 0.0), (0.0, 1.0), px1 - px0
        else:
            h0, d, a, hi = (px0, py0), (1.0, 0.0), (0.0, -1.0), px1 - px0
        a0, a1 = span if span else (0.0, hi)
        local, ba = _hinge_fold(h0, d, a, turn, direction == "UP")
        fold = _compose(pp["fold"], local)
        corners = [_add(_add(h0, _scale(d, al)), _scale(a, s))
                   for al, s in ((a0, ba), (a1, ba), (a1, ba + flen), (a0, ba + flen))]
        xs, ys = [c[0] for c in corners], [c[1] for c in corners]
        panels["P" + bid] = {"poly": corners, "fold": fold, "rect": (min(xs), min(ys), max(xs), max(ys))}
        # cylinders: centre line in the parent's flat frame, mapped by the parent fold
        cz = T + R if direction == "UP" else -R
        pf = pp["fold"]
        p_a = pf((h0[0] + d[0] * a0, h0[1] + d[1] * a0, cz))
        p_b = pf((h0[0] + d[0] * a1, h0[1] + d[1] * a1, cz))
        axis = _unit(_sub(p_b, p_a))
        length = math.sqrt(sum(x * x for x in _sub(p_b, p_a)))
        inner_skin, outer_skin = ("top", "bot") if direction == "UP" else ("bot", "top")
        pkey = "ROOT" if parent == "ROOT" else "P" + parent
        for name, radius, skin in (("in", R, inner_skin), ("out", R + T, outer_skin)):
            cylinders["b%s_%s" % (bid, name)] = ({"type": "cylinder", "axis": axis, "origin": p_a,
                                                   "radius": radius, "axialMin": 0.0, "axialMax": length},
                                                  [pkey + "_" + skin, "P" + bid + "_" + skin])
        expected[bid] = direction
        edges.append({"sourceBendId": bid, "parentPanelId": pkey, "childPanelId": "P" + bid})

    faces, neighbors = {}, {}
    for pid, p in panels.items():
        f = p["fold"]
        up_n = _unit(_lin(f, (0.0, 0.0, 1.0)))
        poly = p["poly"]
        area = abs(sum(u[0] * v[1] - v[0] * u[1] for u, v in zip(poly, poly[1:] + poly[:1]))) / 2.0
        for skin, h, n in (("top", T, up_n), ("bot", 0.0, _scale(up_n, -1.0))):
            pts = [f((x, y, h)) for x, y in poly]
            c = tuple(sum(q[k] for q in pts) / len(pts) for k in range(3))
            faces[pid + "_" + skin] = {"type": "plane", "normal": n, "centroid": c, "area": area,
                                       "outline": [pts + pts[:1]]}
            neighbors[pid + "_" + skin] = set()
    for cid, (cyl, planes) in cylinders.items():
        faces[cid] = cyl
        neighbors[cid] = set(planes)
        for pl in planes:
            neighbors[pl].add(cid)
    anchor = {"normal": (0.0, 0.0, 1.0), "point": (0.0, 0.0, T), "source": "synthetic.rootTop"}
    if flip:  # 180 deg about X: the part lies upside down in world space
        rot = lambda v: (v[0], -v[1], -v[2])
        for fd in faces.values():
            for key in ("normal", "centroid", "axis", "origin"):
                if key in fd:
                    fd[key] = rot(fd[key])
            if "outline" in fd:
                fd["outline"] = [[rot(q) for q in loop] for loop in fd["outline"]]
        anchor = {"normal": rot(anchor["normal"]), "point": rot(anchor["point"]), "source": anchor["source"]}
    graph = {"rootPanelId": "ROOT",
             "panels": [{"panelId": pid, "outerLoop": [{"x_in": x, "y_in": y} for x, y in p["poly"]],
                         "holeLoops": []} for pid, p in panels.items()],
             "bendEdges": edges}
    return {"graph": graph, "faces": faces, "neighbors": neighbors, "anchor": anchor, "expected": expected}


PARTS = {
    "L bracket": {"root": (0.0, 0.0, 3.0, 2.0),
                  "bends": [("1", "ROOT", "+x", 90.0, "UP", 1.0, None)]},
    "U channel": {"root": (0.0, 0.0, 3.0, 2.0),
                  "bends": [("1", "ROOT", "+x", 90.0, "UP", 1.0, None),
                            ("2", "ROOT", "-x", 90.0, "UP", 0.8, None)]},
    "Z bracket": {"root": (0.0, 0.0, 3.0, 2.0),
                  "bends": [("1", "ROOT", "+x", 90.0, "UP", 1.0, None),
                            ("2", "ROOT", "-x", 90.0, "DOWN", 0.8, None)]},
    "open box": {"root": (0.0, 0.0, 3.0, 2.0),
                 "bends": [("1", "ROOT", "+x", 90.0, "UP", 0.7, (0.1, 1.9)),
                           ("2", "ROOT", "-x", 90.0, "UP", 0.7, (0.1, 1.9)),
                           ("3", "ROOT", "+y", 90.0, "UP", 0.7, (0.1, 2.9)),
                           ("4", "ROOT", "-y", 90.0, "UP", 0.7, (0.1, 2.9))]},
    "symmetric hat": {"root": (0.0, 0.0, 2.0, 2.0),
                      "bends": [("1", "ROOT", "+x", 90.0, "UP", 1.0, None),
                                ("2", "ROOT", "-x", 90.0, "UP", 1.0, None),
                                ("3", "1", "+x", 90.0, "DOWN", 0.8, None),
                                ("4", "2", "-x", 90.0, "DOWN", 0.8, None)]},
    "all DOWN": {"root": (0.0, 0.0, 3.0, 2.0),
                 "bends": [("1", "ROOT", "+x", 90.0, "DOWN", 0.9, (0.1, 1.9)),
                           ("2", "ROOT", "-x", 135.0, "DOWN", 0.6, (0.1, 1.9)),
                           ("3", "ROOT", "+y", 45.0, "DOWN", 0.5, (0.1, 2.9))]},
}
