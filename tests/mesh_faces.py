"""Offline stand-in for _folded_body_faces: split an exported folded reference mesh
(Fusion meshCalculator, one vertex set per BRep face) into planes and cylinders."""

import math

MM_PER_IN = 25.4


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _unit(a):
    n = math.sqrt(_dot(a, a))
    return (a[0] / n, a[1] / n, a[2] / n)


def _smallest_eigvec(m):
    # Inverse power iteration on a symmetric 3x3 (shifted to stay invertible).
    a = [[m[i][j] + (1e-9 if i == j else 0.0) for j in range(3)] for i in range(3)]
    det = (a[0][0] * (a[1][1] * a[2][2] - a[1][2] * a[2][1]) - a[0][1] * (a[1][0] * a[2][2] - a[1][2] * a[2][0])
           + a[0][2] * (a[1][0] * a[2][1] - a[1][1] * a[2][0]))
    inv = [[(a[(j + 1) % 3][(i + 1) % 3] * a[(j + 2) % 3][(i + 2) % 3]
             - a[(j + 1) % 3][(i + 2) % 3] * a[(j + 2) % 3][(i + 1) % 3]) / det for j in range(3)] for i in range(3)]
    v = (0.577, 0.577, 0.577)
    for _ in range(60):
        v = _unit(tuple(sum(inv[i][j] * v[j] for j in range(3)) for i in range(3)))
    return v


def mesh_faces(mesh):
    scale = 1.0 / MM_PER_IN if mesh.get("units", "mm") == "mm" else 1.0
    pos = mesh["positions"]
    pts = [(pos[i] * scale, pos[i + 1] * scale, pos[i + 2] * scale) for i in range(0, len(pos), 3)]
    tris = [tuple(mesh["triangles"][i:i + 3]) for i in range(0, len(mesh["triangles"]), 3)]
    parent = list(range(len(pts)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, c in tris:
        parent[find(b)] = find(a)
        parent[find(c)] = find(a)
    comps = {}
    for t in tris:
        comps.setdefault(find(t[0]), []).append(t)
    faces, boundary_keys = {}, {}
    for cid, ctris in comps.items():
        area, normals, cent = 0.0, [], [0.0, 0.0, 0.0]
        for a, b, c in ctris:
            n = _cross(_sub(pts[b], pts[a]), _sub(pts[c], pts[a]))
            ar = math.sqrt(_dot(n, n)) / 2.0
            if ar <= 0:
                continue
            area += ar
            normals.append((_unit(n), ar))
            for k in range(3):
                cent[k] += ar * (pts[a][k] + pts[b][k] + pts[c][k]) / 3.0
        if area <= 0:
            continue
        cent = tuple(x / area for x in cent)
        edge_count = {}
        for a, b, c in ctris:
            for e in ((a, b), (b, c), (c, a)):
                key = (min(e), max(e))
                edge_count[key] = edge_count.get(key, 0) + 1
        boundary = [e for e, n in edge_count.items() if n == 1]
        keys = set()
        for e in boundary:
            for v in e:
                keys.add(tuple(round(x * MM_PER_IN, 2) for x in pts[v]))
        boundary_keys[cid] = keys
        mean = _unit(tuple(sum(n[k] * w for n, w in normals) for k in range(3))) \
            if any(abs(sum(n[k] * w for n, w in normals)) > 1e-12 for k in range(3)) else (0.0, 0.0, 1.0)
        if all(_dot(n, mean) > 0.9999 for n, _ in normals):
            faces[cid] = {"type": "plane", "normal": mean, "centroid": cent, "area": area,
                          "outline": [[pts[a], pts[b]] for a, b in boundary]}
            continue
        scatter = [[sum(n[i] * n[j] * w for n, w in normals) for j in range(3)] for i in range(3)]
        axis = _smallest_eigvec(scatter)
        if max(abs(_dot(n, axis)) for n, _ in normals) > 0.01:
            continue
        u = _unit(_cross(axis, (1.0, 0.0, 0.0) if abs(axis[0]) < 0.9 else (0.0, 1.0, 0.0)))
        v = _cross(axis, u)
        verts = sorted({v_ for t in ctris for v_ in t})
        xy = [(_dot(pts[i], u), _dot(pts[i], v)) for i in verts]
        # Kasa circle fit.
        sx = sum(p[0] for p in xy); sy = sum(p[1] for p in xy); n_ = len(xy)
        sxx = sum(p[0] ** 2 for p in xy); syy = sum(p[1] ** 2 for p in xy); sxy = sum(p[0] * p[1] for p in xy)
        sz = [p[0] ** 2 + p[1] ** 2 for p in xy]
        bx = sum(z * p[0] for z, p in zip(sz, xy)); by = sum(z * p[1] for z, p in zip(sz, xy)); bz = sum(sz)
        m = [[sxx, sxy, sx], [sxy, syy, sy], [sx, sy, n_]]
        rhs = [bx, by, bz]
        det = lambda q: (q[0][0] * (q[1][1] * q[2][2] - q[1][2] * q[2][1]) - q[0][1] * (q[1][0] * q[2][2] - q[1][2] * q[2][0])
                         + q[0][2] * (q[1][0] * q[2][1] - q[1][1] * q[2][0]))
        d0 = det(m)
        if abs(d0) < 1e-18:
            continue
        sol = []
        for col in range(3):
            mc = [row[:] for row in m]
            for r in range(3):
                mc[r][col] = rhs[r]
            sol.append(det(mc) / d0)
        cx, cy = sol[0] / 2.0, sol[1] / 2.0
        radius = math.sqrt(max(0.0, sol[2] + cx * cx + cy * cy))
        h = _dot(pts[verts[0]], axis)
        origin = tuple(cx * u[k] + cy * v[k] + h * axis[k] for k in range(3))
        proj = [_dot(_sub(pts[i], origin), axis) for i in verts]
        faces[cid] = {"type": "cylinder", "axis": axis, "origin": origin, "radius": radius,
                      "axialMin": min(proj), "axialMax": max(proj)}
    # Faces are tessellated independently; snap shared boundary vertices within 0.02 mm.
    cell = 0.05
    grid = {}
    for cid, keys in boundary_keys.items():
        for k in keys:
            grid.setdefault(tuple(int(math.floor(x / cell)) for x in k), []).append((k, cid))
    shared = {}
    for cid, keys in boundary_keys.items():
        hits = {}
        for k in keys:
            g = tuple(int(math.floor(x / cell)) for x in k)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for k2, other in grid.get((g[0] + dx, g[1] + dy, g[2] + dz), ()):
                            if other != cid and max(abs(a - b) for a, b in zip(k, k2)) <= 0.02:
                                hits.setdefault(other, set()).add(k)
        for other, ks in hits.items():
            shared[(cid, other)] = len(ks)
    neighbors = {cid: set() for cid in faces}
    for (a, b), n in shared.items():
        if n >= 2 and a in faces and b in faces:
            neighbors[a].add(b)
    return faces, neighbors
