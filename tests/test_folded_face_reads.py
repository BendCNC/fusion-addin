from types import SimpleNamespace as S
from unittest.mock import patch
from test_export_geometry import EXPORTER as addin


def test_flat_lines_share_one_bounding_box_and_keep_their_individual_offsets():
    calls = []
    def point(x, y):
        return S(x=x, y=y, z=0.)
    class Body:
        @property
        def boundingBox(self):
            calls.append(1)
            return S(minPoint=point(0., 0.), maxPoint=point(25.4, 25.4))
    def edge(x1, y1, x2, y2):
        return S(startVertex=S(geometry=point(x1, y1)), endVertex=S(geometry=point(x2, y2)),
                 geometry=S(objectType='line'))
    pattern = S(flatBody=Body(), bendLinesBody=S(edges=[edge(0., 2.54, 25.4, 2.54),
                                                        edge(20.32, 0., 20.32, 25.4)]))
    with patch.object(addin.adsk.core, 'Line3D', S(classType=lambda: 'line'), create=True):
        lines = addin._extract_flat_pattern_line_candidates(pattern)
    assert len(calls) == 1
    assert sorted((line['axis'], line['distanceFromEdge_in'], line['closest_side']) for line in lines) == [
        ('X', 1., 'NEG'), ('Y', 2., 'POS')]


def test_folded_skins_read_each_face_and_token_once_and_reuse_neighbors():
    reads = {'geometry': 0, 'token': 0, 'neighbors': 0}
    point = S(x=0., y=0., z=0., distanceTo=lambda end: 10.)
    def geom(kind, radius=0.):
        return S(objectType=kind, radius=radius, axis=S(x=0., y=1., z=0.), origin=point)
    class Face:
        def __init__(self, i, shape):
            self.tempId, self.shape, self.edges, self.area = i, shape, [], 80.
        @property
        def geometry(self):
            reads['geometry'] += 1
            return self.shape
        @property
        def entityToken(self):
            reads['token'] += 1
            return str(self.tempId)
    class Edge:
        geometry = geom('line')
        startVertex = endVertex = S(geometry=point)
        length = 10.
        def __init__(self, a, b):
            self.adjacent = (a, b)
            a.edges.append(self)
            b.edges.append(self)
        @property
        def faces(self):
            reads['neighbors'] += 1
            return self.adjacent
    faces = []
    for offset, radius in ((0, .1), (3, .2)):
        a, b, c = Face(offset, geom('plane')), Face(offset+1, geom('cylinder', radius)), Face(offset+2, geom('plane'))
        Edge(a, b)
        Edge(b, c)
        faces.extend([a, b, c])
    body = S(faces=S(count=len(faces), item=faces.__getitem__), revisionId='v1')
    def interface(name):
        return S(classType=lambda: name, cast=lambda value: value)
    members={'Plane':interface('plane'), 'Line3D':interface('line'), 'Cylinder':interface('cylinder')}
    with patch.multiple(addin.adsk.core, create=True, **members), patch.object(addin,'_feature_order_by_face_token',return_value={}):
        snapshot = {}
        result = addin._folded_bend_inner_skins(body, .1, snapshot)
        assert result == [{'length_in': addin.cm_to_inches(10.), 'skin': 0, 'featureOrder': 10**6, 'adjacent': []}]
        assert reads == {'geometry': 6, 'token': 6, 'neighbors': 8}
        assert snapshot['revision'] == 'v1' and snapshot['tokens'] == list('012345')
        assert addin._folded_bend_inner_skins(body, None) == result

def test_both_faces_keep_shared_edge_samples_and_adjacency_at_original_tolerance():
    reads = {'strokes': 0, 'neighbors': 0}
    p = S(x=2.54, y=0., z=0.)
    def strokes(start, end, tolerance):
        assert (start, end, tolerance) == (0., 1., .005)
        reads['strokes'] += 1
        return True, [p]
    class Edge:
        tempId = 3
        evaluator = S(getParameterExtents=lambda: (True, 0., 1.), getStrokes=strokes)
        @property
        def faces(self):
            reads['neighbors'] += 1
            return (a, b)
    edge = Edge()
    def face(i):
        return S(tempId=10, entityToken=str(i), geometry=S(objectType='plane'), pointOnFace=p,
                 evaluator=S(getNormalAtPoint=lambda point: (True, S(x=0., y=0., z=1.))),
                 centroid=p, area=2., edges=[edge])
    a, b = face(1), face(2)
    with patch.object(addin.adsk.core,'Plane',S(classType=lambda:'plane'),create=True):
        faces, neighbors = addin._folded_body_faces(S(faces=[a, b]))
    assert neighbors == {'1': {'2'}, '2': {'1'}}
    for f in faces.values():
        assert f['normal'] == (0., 0., 1.)
        assert f['outline'] == [[(1., 0., 0.)]]
    assert reads == {'strokes': 1, 'neighbors': 1}
    # Converted bodies may repeat a tempId on distinct edges and faces.
    class OtherEdge(Edge):
        evaluator = S(getParameterExtents=lambda: (True, 0., 1.),
                      getStrokes=lambda s,e,t: (True,[S(x=5.08, y=0., z=0.)]))
        faces = (b,)
    b.edges = [OtherEdge()]
    with patch.object(addin.adsk.core,'Plane',S(classType=lambda:'plane'),create=True):
        faces, neighbors = addin._folded_body_faces(S(faces=[a, b]))
    assert faces['1']['outline'] == [[(1.,0.,0.)]]
    assert faces['2']['outline'] == [[(2.,0.,0.)]]
    assert neighbors == {'1': {'2'}, '2': set()}


def test_body_snapshot_is_used_only_for_the_same_body_revision():
    reads = {'token': 0, 'geometry': 0}
    other = S(objectType='other')
    class Face:
        tempId = 1
        @property
        def entityToken(self):
            reads['token'] += 1
            return 'one'
        @property
        def geometry(self):
            reads['geometry'] += 1
            return other
    body = S(faces=[Face()], revisionId='v1')
    snapshot = dict(revision='v1', body=body, faces=body.faces, geometry=[other], tokens=['one'], indices={1: 0})
    with patch.multiple(addin.adsk.core, create=True, Plane=S(classType=lambda: 'plane'),
                        Cylinder=S(classType=lambda: 'cylinder')):
        assert addin._folded_body_faces(body, snapshot) == ({}, {})
        assert reads == {'token': 0, 'geometry': 0}
        body.revisionId = 'v2'
        assert addin._folded_body_faces(body, snapshot) == ({}, {})
        assert reads == {'token': 1, 'geometry': 1}
        del body.revisionId
        assert addin._folded_body_faces(body, snapshot) == ({}, {})
        assert reads == {'token': 2, 'geometry': 2}
