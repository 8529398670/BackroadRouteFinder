"""Maneuvers a driver needs told about beyond "turn left": roundabouts (and
which exit), ramps off and onto a highway, merging, and forks. They come from
our own map -- road classes, junction=roundabout, motorway_junction exit
numbers and destination signs -- at the nodes where the route passes from one
road segment to the next, so they hold whoever planned the line.

Each one is a Mark at the node where it happens. steps.build puts the marks
on the drawn line by position (the road list is folded and scaled, so its
lengths cannot place them) and turns them into steps.

A format-4 map has no junction or sign arrays: ramps, merges and forks still
come from the road classes, roundabouts and exit numbers do not.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from app.routing import classes
from app.routing.graph import Graph

# How far along a road its bearing at a junction is measured.
BEARING_M = 30.0
# Two roads both within this of straight on, and this far apart, are a fork.
FORK_MAX_DEG = 40.0
FORK_MIN_SPLIT_DEG = 8.0

HIGHWAY = frozenset(classes.CLASS_INDEX[c] for c in ("motorway", "trunk"))
HIGHWAY_LINK = frozenset(classes.CLASS_INDEX[c] for c in ("motorway_link", "trunk_link"))
LINK = frozenset(classes.CLASS_INDEX[c] for c in classes.CLASSES if c.endswith("_link"))
MINOR = frozenset((classes.SERVICE, classes.TRACK))


@dataclass
class Mark:
    kind: str              # roundabout, off_ramp, on_ramp, merge, fork
    lat: float             # the node where it happens (a roundabout: where it is entered)
    lon: float
    side: str = ""         # left or right (ramps, merges, forks)
    exit: int = 0          # roundabout: which exit is taken, counting from 1
    out_lat: float = 0.0   # roundabout: where it is left
    out_lon: float = 0.0
    ref: str = ""          # exit number on the sign ("12A")
    toward: str = ""       # route numbers and places on the sign ("I-71 N, Columbus")
    at_m: float = 0.0      # metres from the start of the route, for ordering


@dataclass
class Leg:
    seg: int
    forward: bool          # driven a -> b
    node_in: int           # -1: not known (a matched line's gap)
    node_out: int
    start_m: float


def _ends(graph: Graph, seg: int) -> tuple[int, int]:
    return int(graph.seg_a[seg]), int(graph.seg_b[seg])


def legs_from_pieces(graph: Graph, pieces) -> list[Leg]:
    """Router pieces (segment, from metres, to metres) as legs, one per run
    of the same segment driven the same way."""
    legs: list[Leg] = []
    along = 0.0
    for s, a, b in pieces:
        metres = abs(b - a)
        if metres < 0.01:
            continue
        seg, forward = int(s), b > a
        if legs and legs[-1].seg == seg and legs[-1].forward == forward:
            along += metres
            continue
        sa, sb = _ends(graph, seg)
        legs.append(Leg(seg, forward, sa if forward else sb, sb if forward else sa, along))
        along += metres
    return legs


def legs_from_samples(graph: Graph, segments: np.ndarray, on_map: np.ndarray, step_m: float) -> list[Leg]:
    """A matched line's samples (match.measure: a segment per point every
    step_m, -1 or off the map where none) as legs. Which way each segment is
    driven comes from the node it shares with its neighbour; two neighbours
    that share none (a mismatch, or a stretch off the map) leave a gap, and
    no maneuver is read across it."""
    runs: list[tuple[int, int]] = []  # (segment or -1, first sample)
    for i, (seg, ok) in enumerate(zip(np.asarray(segments).tolist(), np.asarray(on_map).tolist())):
        seg = int(seg) if ok else -1
        if not runs or runs[-1][0] != seg:
            runs.append((seg, i))
    legs: list[Leg] = []
    shared: list[int] = []  # node between run k and run k + 1, -1 for none
    for (s1, _), (s2, _) in zip(runs, runs[1:]):
        if s1 < 0 or s2 < 0:
            shared.append(-1)
            continue
        common = set(_ends(graph, s1)) & set(_ends(graph, s2))
        shared.append(common.pop() if len(common) == 1 else -1)
    for k, (seg, first) in enumerate(runs):
        if seg < 0:
            legs.append(Leg(-1, True, -1, -1, first * step_m))
            continue
        sa, sb = _ends(graph, seg)
        node_in = shared[k - 1] if k > 0 else -1
        node_out = shared[k] if k < len(shared) else -1
        if node_out >= 0:
            forward = node_out == sb
        elif node_in >= 0:
            forward = node_in == sa
        else:
            forward = True
        legs.append(Leg(seg, forward, node_in, node_out, first * step_m))
    return legs


class _Junctions:
    """What the map says about the moves at one node."""

    def __init__(self, graph: Graph):
        self.g = graph

    def edge(self, leg: Leg) -> int:
        return int(self.g.seg_fwd[leg.seg] if leg.forward else self.g.seg_rev[leg.seg])

    def point(self, node: int) -> tuple[float, float]:
        return float(self.g.node_lat[node]), float(self.g.node_lon[node])

    def _shape(self, seg: int) -> tuple[np.ndarray, np.ndarray]:
        g0, g1 = int(self.g.seg_g0[seg]), int(self.g.seg_g1[seg])
        return np.asarray(self.g.geom_lat[g0:g1 + 1], dtype=np.float64), np.asarray(self.g.geom_lon[g0:g1 + 1], dtype=np.float64)

    def bearing_from(self, seg: int, node: int) -> float:
        """The bearing leaving node along seg."""
        lat, lon = self._shape(seg)
        if node != int(self.g.seg_a[seg]):
            lat, lon = lat[::-1], lon[::-1]
        return _bearing_along(lat, lon)

    def bearing_into(self, seg: int, node: int) -> float:
        """The bearing arriving at node along seg."""
        return (self.bearing_from(seg, node) + 180.0) % 360.0

    def moves(self, edge_in: int, node: int) -> list[tuple[int, int]]:
        """The (edge, segment) the map allows next after edge_in at node."""
        if edge_in < 0:
            return []
        row = slice(int(self.g.turns.ptr[edge_in]), int(self.g.turns.ptr[edge_in + 1]))
        allowed = set(np.asarray(self.g.turns.to[row]).tolist())
        lo, hi = int(self.g.node_edge_ptr[node]), int(self.g.node_edge_ptr[node + 1])
        seg_in = int(self.g.edge_seg[edge_in])
        out = []
        for e in range(lo, hi):
            seg = int(self.g.edge_seg[e])
            if e in allowed and seg != seg_in:
                out.append((e, seg))
        return out


def _bearing_along(lat: np.ndarray, lon: np.ndarray) -> float:
    """Bearing from the first point to the point BEARING_M along (or the last)."""
    cos0 = math.cos(math.radians(float(lat[0])))
    x = (lon - lon[0]) * cos0 * 111_320.0
    y = (lat - lat[0]) * 111_320.0
    steps = np.hypot(np.diff(x), np.diff(y))
    along = np.concatenate(([0.0], np.cumsum(steps)))
    i = int(np.searchsorted(along, BEARING_M))
    i = min(max(i, 1), len(lat) - 1)
    return math.degrees(math.atan2(x[i], y[i])) % 360.0


def _delta(bearing_in: float, bearing_out: float) -> float:
    """Degrees turned, right positive."""
    return (bearing_out - bearing_in + 540.0) % 360.0 - 180.0


def _sign(graph: Graph, seg: int) -> tuple[str, str]:
    exit_ref, dest_ref, dest = graph.sign_of(seg)
    toward = ", ".join(p for p in (dest_ref, dest) if p)
    return exit_ref, toward


def marks(graph: Graph, legs: list[Leg]) -> list[Mark]:
    """The maneuvers along a route's legs, in order."""
    j = _Junctions(graph)
    out: list[Mark] = []
    roundabout = [leg.seg >= 0 and graph.junction_of(leg.seg) != 0 for leg in legs]
    k = 0
    while k < len(legs) - 1:
        here, then = legs[k], legs[k + 1]
        node = here.node_out
        if here.seg < 0 or then.seg < 0 or node < 0 or node != then.node_in:
            k += 1
            continue
        if roundabout[k + 1] and not roundabout[k]:
            mark, k = _roundabout(graph, j, legs, roundabout, k + 1)
            if mark is not None:
                out.append(mark)
            continue
        mark = _between(graph, j, here, then, node)
        if mark is not None:
            out.append(mark)
        k += 1
    return out


def _roundabout(graph: Graph, j: _Junctions, legs: list[Leg], roundabout: list[bool], first: int) -> tuple[Mark | None, int]:
    """The roundabout entered at legs[first]: which exit leaves it. Returns
    the mark (None when the route ends inside it or the line has a gap) and
    the leg to go on from."""
    last = first
    while last + 1 < len(legs) and roundabout[last + 1]:
        last += 1
    leave = last + 1
    if leave >= len(legs):
        return None, leave
    exits = 0
    for k in range(first, last + 1):
        leg, after = legs[k], legs[k + 1]
        node = leg.node_out
        if node < 0 or node != after.node_in:
            return None, leave
        if k == last:
            break
        # A node inside the roundabout: an exit is passed if the map allows
        # leaving it there onto a road that is not the roundabout.
        if any(graph.junction_of(seg) == 0 for _e, seg in j.moves(j.edge(leg), node)):
            exits += 1
    entry, exit_node = legs[first].node_in, legs[last].node_out
    lat, lon = j.point(entry)
    out_lat, out_lon = j.point(exit_node)
    return Mark("roundabout", lat, lon, exit=exits + 1, out_lat=out_lat, out_lon=out_lon,
                at_m=legs[first].start_m), leave


def _between(graph: Graph, j: _Junctions, here: Leg, then: Leg, node: int) -> Mark | None:
    """A ramp, merge or fork where the route goes from here onto then."""
    c_in, c_out = int(graph.seg_class[here.seg]), int(graph.seg_class[then.seg])
    lat, lon = j.point(node)
    at = then.start_m
    b_in = j.bearing_into(here.seg, node)
    turned = _delta(b_in, j.bearing_from(then.seg, node))
    others = [(seg, _delta(b_in, j.bearing_from(seg, node))) for e, seg in j.moves(j.edge(here), node)
              if seg != then.seg]

    if c_in in HIGHWAY and c_out in LINK:
        main = [d for seg, d in others if int(graph.seg_class[seg]) in HIGHWAY]
        ahead = min(main, key=abs) if main else 0.0
        ref, toward = _sign(graph, then.seg)
        return Mark("off_ramp", lat, lon, side="right" if turned >= ahead else "left", ref=ref, toward=toward, at_m=at)
    if c_in not in LINK and c_in not in HIGHWAY and c_out in HIGHWAY_LINK:
        ref, toward = _sign(graph, then.seg)
        return Mark("on_ramp", lat, lon, side="right" if turned >= 0 else "left", toward=toward, at_m=at)
    if c_in in LINK and c_out in HIGHWAY:
        # A ramp joining from the right meets the highway heading a little
        # left of it, so its last bend is to the right: the driver merges left.
        return Mark("merge", lat, lon, side="left" if turned >= 0 else "right", at_m=at)

    # A fork: another road also near straight on, clearly to one side.
    if abs(turned) >= FORK_MAX_DEG:
        return None
    near = [(seg, d) for seg, d in others if abs(d) < FORK_MAX_DEG and abs(d - turned) >= FORK_MIN_SPLIT_DEG
            and int(graph.seg_class[seg]) not in MINOR]
    if not near:
        return None
    highway_in = c_in in HIGHWAY or c_in in LINK
    if highway_in:
        # Both branches the same kind of road: a highway splitting, or a ramp
        # splitting. A ramp leaving a highway the route stays on is not a fork.
        same_kind = [(seg, d) for seg, d in near if (int(graph.seg_class[seg]) in LINK) == (c_out in LINK)]
        if not same_kind:
            return None
        near = same_kind
    elif int(graph.seg_name[here.seg]) == int(graph.seg_name[then.seg]):
        return None
    other = min(near, key=lambda item: abs(item[1] - turned))[1]
    ref, toward = _sign(graph, then.seg) if c_out in LINK or c_out in HIGHWAY else ("", "")
    return Mark("fork", lat, lon, side="left" if turned < other else "right", ref=ref, toward=toward, at_m=at)
