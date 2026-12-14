"""Internal exact road search caches; no world or scan I/O."""
from __future__ import annotations

import heapq
import json
import math

from array import array
from collections import OrderedDict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from sys import float_info
from types import MappingProxyType

import route as _route


_NATIVE_CORRIDOR = _route.Corridor
_NATIVE_STEP = _route.Corridor._step_cost
_NATIVE_SEARCH = _route.Corridor.search
_NATIVE_SEARCH_IMPL = _route.Corridor._search
_NATIVE_ASTAR = _route.Corridor._astar
_NATIVE_REACH = _route.Corridor.reach_terminals
_NATIVE_PIECES = _route.Corridor.pieces
_NATIVE_BLOCKED = _route.Corridor.blocked
_NATIVE_CELL_WORLD = _route.Corridor.cell_world
_NATIVE_CODES = (_NATIVE_STEP.__code__, _NATIVE_BLOCKED.__code__)
_EDGE_ARRAYS = ("water", "water_forbidden", "S", "rough", "soft", "Bi", "fillable",
                "guidance")
_EDGE_VALUES = ("m", "cell_m", "x0", "z0", "grade_max", "grade_weight",
                "roughness_weight", "poi_weight", "bridge_per_m_cost",
                "bridge_entry_cost_m", "forbid_all_water", "shore_cost_mult")


def _edge_policy():
    if (_route.Corridor is not _NATIVE_CORRIDOR
            or _route.Corridor._step_cost is not _NATIVE_STEP
            or _route.Corridor.blocked is not _NATIVE_BLOCKED
            or (_NATIVE_STEP.__code__, _NATIVE_BLOCKED.__code__) != _NATIVE_CODES):
        return None
    return (_route.GRADE_CEILING, tuple(sorted(_route.BIOME_NAMES.items())))


def _water_policy():
    functions = (_route.water_standoff_forbid, _route._water_edt_tiles,
                 _route._water_edt_halo, _route.ndimage.label,
                 _route.ndimage.binary_dilation, _route.ndimage.distance_transform_edt)
    return tuple((fn, getattr(fn, "__code__", None)) for fn in functions)


_native_water_policy = _water_policy()


def _bank_water_standoff(trees, corr, seeds, *, half_m, grade, reach_m):
    """Reuse the complete wet mask only inside one immutable bank search."""
    from crossing_route_catalog import native_frame_binding

    transform = _route.water_standoff_forbid
    if trees is None or type(corr) is not _NATIVE_CORRIDOR or not seeds:
        return transform(corr, seeds, half_m=half_m, grade=grade, reach_m=reach_m)
    capacity = min(64, (32 * 1024 * 1024) // (corr.m * corr.m)) if corr.m > 0 else 0
    binding = None
    if capacity and _water_policy() == _native_water_policy:
        binding = native_frame_binding((corr.fld,), policy_token=(
            corr.m, corr.cell_m, corr.x0, corr.z0, half_m, grade, reach_m,
            _route.WATER_LEVEL, _route.WATER_STANDOFF_SIMPLIFY_M))
    if binding is None:
        trees.pop("_bank_water", None)
        return transform(corr, seeds, half_m=half_m, grade=grade, reach_m=reach_m)
    entry = trees.get("_bank_water")
    if entry is None or entry[0] != binding:
        entry = trees["_bank_water"] = (binding, OrderedDict())
    masks = entry[1]
    key = tuple(seeds)
    try:
        mask = masks[key]
    except KeyError:
        mask = transform(corr, seeds, half_m=half_m, grade=grade, reach_m=reach_m)
        mask.flags.writeable = False
        masks[key] = mask
        if len(masks) > capacity:
            masks.popitem(last=False)
    else:
        masks.move_to_end(key)
    return mask


class EdgeCosts:
    """One bank's immutable native edge data, shared by mask-only tree copies.

    Construct once, then shallow-copy ``corr`` for every base/masked search.
    Only ``forbid`` may change. The caller's original mutable arrays are NOT
    admitted: owning copies prevents undetectable in-place terrain changes.
    Incompatible trees use their real predicate, never a cached refusal.

    Eight directed slots per source node retain binary64 costs exactly. Pages
    of 256 nodes are allocated only when first visited (18 KiB/page), with a
    separate status byte for unknown/refused/value. No cost precomputation,
    tuple-key edge dictionary, candidate cap, or unknown-as-refused sentinel.
    This pool and its trees have one sequential owner; do not mutate ``corr``
    or its owned arrays/policy, and discard the pool with its bank snapshot.
    """
    def __init__(self, base_corr, *, unpriced=False):
        import copy
        import numpy as np
        policy = _edge_policy()
        if (policy is None or type(base_corr) is not _NATIVE_CORRIDOR
                or any(name in vars(base_corr) for name in ("_step_cost", "blocked"))):
            raise ValueError("edge sharing requires the unmodified native Corridor policy")
        values = tuple(getattr(base_corr, name) for name in _EDGE_VALUES)
        if any(type(value) not in (int, float, bool) for value in values):
            raise ValueError("edge sharing requires native scalar cost inputs")
        penalties = base_corr.biome_penalty
        if (type(penalties) not in (dict, MappingProxyType)
                or any(type(key) is not str or type(value) not in (int, float)
                       for key, value in penalties.items())):
            raise ValueError("edge sharing requires native biome multipliers")
        self.corr = copy.copy(base_corr)
        self._unpriced = unpriced
        for name in _EDGE_ARRAYS:
            if unpriced and name == "guidance":
                self.corr.guidance = None
                continue
            value = getattr(base_corr, name)
            if name in ("soft", "guidance") and value is None:
                continue
            if (type(value) is not np.ndarray or value.shape != (base_corr.m, base_corr.m)
                    or name == "S" and value.dtype != np.dtype("float64")):
                raise ValueError("edge sharing requires native corridor arrays")
            # Immutable bytes backing also prevents re-enabling WRITEABLE on
            # an exposed owning ndarray and silently poisoning cached costs.
            owned = np.frombuffer(value.tobytes(), dtype=value.dtype).reshape(value.shape)
            setattr(self.corr, name, owned)
        self.corr.biome_penalty = MappingProxyType(dict(penalties))
        self.corr.forbid = None if base_corr.forbid is None else base_corr.forbid.copy()
        if self.corr.forbid is not None:
            self.corr.forbid.flags.writeable = False
        self._arrays = tuple(getattr(self.corr, name) for name in _EDGE_ARRAYS)
        self._values = values
        self._penalties = self.corr.biome_penalty
        self._policy = policy
        # Masks are tested by the tree, not learned as geometric refusals.
        self._native = copy.copy(self.corr)
        self._native.forbid = None
        self._pages = {}
        self.evaluated = 0

    def compatible(self, corr):
        """O(number of native inputs), not an O(grid) hash for every goal."""
        return (type(corr) is _NATIVE_CORRIDOR and _edge_policy() == self._policy
                and not any(name in vars(corr) for name in ("_step_cost", "blocked"))
                and tuple(getattr(corr, name) for name in _EDGE_VALUES) == self._values
                and corr.biome_penalty is self._penalties
                and all(getattr(corr, name) is value
                        for name, value in zip(_EDGE_ARRAYS, self._arrays)))

    def matches_costs(self, corr):
        """Check borrowed inputs for the quantities actually priced by this pool."""
        import numpy as np

        if (tuple(getattr(corr, name) for name in _EDGE_VALUES) != self._values
                or corr.biome_penalty != self._penalties
                or _edge_policy() != self._policy):
            return False
        for name, saved in zip(_EDGE_ARRAYS, self._arrays):
            if self._unpriced and name == "guidance":
                continue
            current = getattr(corr, name)
            if current is saved:
                continue
            if (type(current) is not np.ndarray or saved is None
                    or current.dtype != saved.dtype or not np.array_equal(current, saved)):
                return False
        return True

    def _new_page(self, page_id):
        page = (bytearray(256*8), array("d", [0.0])*(256*8))
        self._pages[page_id] = page
        return page

    def _fill(self, states, costs, slot, a, b, distance):
        value = self._native._step_cost(a, b, distance)
        self.evaluated += 1
        if value is None:
            states[slot] = 1
        else:
            costs[slot] = value
            states[slot] = 2
        return value

    def _cost(self, current, direction, a, b, distance):
        page_id, local = divmod(current, 256)
        states, costs = self._pages.get(page_id) or self._new_page(page_id)
        slot = local*8+direction
        state = states[slot]
        if not state:
            return self._fill(states, costs, slot, a, b, distance)
        return None if state == 1 else costs[slot]


class TerminalSearch:
    """Reuse native search work within one leg's contact retries.

    Keep the first search cheap. Retries share directed edge prices, plus
    exact A* results and weak-component labels. Terminal snapping, selection
    and unread-rim checks remain live. A new price pool clears both caches.
    """

    def __init__(self):
        self._searched = False
        self._pool = None
        self._paths = deque(maxlen=4)
        self._components = deque(maxlen=4)

    def _terminal_pieces(self, mask):
        import numpy as np

        pieces = self._pool.corr.pieces
        if mask is not None and (type(mask) is not np.ndarray
                                 or mask.dtype != np.bool_
                                 or mask.shape != (self._pool.corr.m,) * 2):
            return pieces(mask)
        for saved, labels in self._components:
            if mask is saved or (mask is not None and saved is not None
                                 and np.array_equal(mask, saved)):
                return labels
        labels = pieces(mask)
        # Retain at most four small graphs; masks may be edited in place.
        if labels.nbytes + (0 if mask is None else mask.nbytes) <= 8 * 1024 * 1024:
            self._components.appendleft((None if mask is None else mask.copy(), labels))
        return labels

    def __call__(self, corr, start, goal):
        search = corr.search
        if (type(corr) is not _NATIVE_CORRIDOR
                or getattr(search, "__func__", None) is not _NATIVE_SEARCH
                or getattr(corr._search, "__func__", None) is not _NATIVE_SEARCH_IMPL
                or getattr(corr._astar, "__func__", None) is not _NATIVE_ASTAR
                or getattr(corr.cell_world, "__func__", None) is not _NATIVE_CELL_WORLD
                or any(name in vars(corr) for name in
                       ("search", "_search", "_astar", "_step_cost", "blocked"))
                or _edge_policy() is None):
            return search(start, goal)
        if not self._searched:
            self._searched = True
            return search(start, goal)
        pool = self._pool
        if pool is None or not pool.matches_costs(corr):
            self._pool = None
            self._paths.clear()
            self._components.clear()
            try:
                self._pool = pool = EdgeCosts(corr, unpriced=True)
            except (ValueError, OverflowError):
                return search(start, goal)

        forbid = corr.forbid
        cost = pool._cost
        guide = corr.guidance
        max_cost = float_info.max

        def step(current, direction, a, b, distance):
            if forbid is not None and forbid[b]:
                return None
            base = cost(current, direction, a, b, distance)
            if base is None or guide is None:
                return base
            # Same operation order and overflow contract as Corridor._step_cost.
            extra = distance * float(guide[b])
            if not math.isfinite(extra) or not math.isfinite(base) or extra > max_cost - float(base):
                raise OverflowError("guided edge exceeds finite route-cost range")
            return base + extra

        def astar(a, b):
            return corr._astar(a, b, edge_cost=step)

        import numpy as np
        pieces = None
        if (getattr(corr.reach_terminals, "__func__", None) is _NATIVE_REACH
                and getattr(corr.pieces, "__func__", None) is _NATIVE_PIECES):
            pieces = self._terminal_pieces

        inputs = (forbid, guide)
        arrays = tuple(data for data in inputs if data is not None)
        if (any(type(data) is not np.ndarray or data.shape != (corr.m, corr.m)
                for data in arrays)
                or sum(data.nbytes for data in arrays) > 2 * 1024 * 1024):
            return corr._search(start, goal, astar, _pieces=pieces)

        def retained_astar(a, b):
            for s, g, saved, path in reversed(self._paths):
                if a == s and b == g and all(
                    live is old or (live is not None and old is not None
                                    and live.dtype == old.dtype and np.array_equal(live, old))
                    for live, old in zip(inputs, saved)
                ):
                    return None if path is None else list(path)
            path = astar(a, b)
            saved = tuple(data.copy() if data is not None else None for data in inputs)
            self._paths.append((a, b, saved, None if path is None else tuple(path)))
            return path

        return corr._search(start, goal, retained_astar, _pieces=pieces)


def approach_tree(trees, corr, start, *, base):
    """Select a bank-owned exact-mask tree, retaining eight masked searches.

    ``trees["edge_costs"]`` is the optional immutable EdgeCosts owner. Its
    compatible base tree stays in ``trees["base"] = (key, tree)`` for exhaustion
    consumers; masked trees have a separate bounded LRU. Neither eviction nor
    unsupported data is a refusal: either creates a real, fresh ApproachTree.
    ``base`` only selects the bucket; both buckets key the complete mask.
    """
    import numpy as np
    pool = trees.get("edge_costs")
    supported = isinstance(pool, EdgeCosts) and pool.compatible(corr)
    mask = corr.forbid
    if mask is not None:
        supported = (supported and type(mask) is np.ndarray
                     and mask.shape == (corr.m, corr.m) and mask.dtype == np.dtype("bool"))
    owner = pool if supported else None
    if not supported or trees.get("_edge_tree_owner") is not owner:
        for name in ("base", "masked", "masked_lru"):
            trees.pop(name, None)
        trees["_edge_tree_owner"] = owner
    if not supported:
        # Without an immutable owner there is no safe cheap identity for
        # changed terrain or custom policy. Keep native evaluation, not stale
        # closed sets/refusals from a previous unknown snapshot.
        tree = ApproachTree(corr, start)
        trees["base" if base else "masked"] = ((start, None), tree)
        return tree
    # The owner fixes the shape. Pack all logical cells into an exact key
    # instead of hashing a full byte per cell on every repeated goal.
    key = (start, None if mask is None else np.packbits(mask).tobytes())
    if base:
        entry = trees.get("base")
        tree = None if entry is None or entry[0] != key else entry[1]
    else:
        masked = trees.setdefault("masked_lru", OrderedDict())
        tree = masked.pop(key, None)
    if tree is not None:
        saved = tree.corr.forbid
        if not ((saved is None and mask is None)
                or saved is not None and mask is not None and np.array_equal(saved, mask)):
            # The key describes the original mask; reject a changed tree copy.
            tree = None
    if tree is None:
        tree = ApproachTree(corr, start, edge_costs=pool)
    if base:
        trees["base"] = (key, tree)
    else:
        masked[key] = tree
        while len(masked) > 8:
            masked.popitem(last=False)
    return tree


def dry_mask_disconnects(corr, start, goal):
    """Prove no dry path in the native graph, without pricing any steps.

    Eight-neighbour cell connectivity deliberately ignores grade, cost and
    clearance. Its graph contains every native dry edge, so a split can reject
    a search, but a shared component still needs the original search.
    """
    if (start == goal or type(corr) is not _NATIVE_CORRIDOR
            or not corr.forbid_all_water or corr.guidance is not None
            or _edge_policy() is None
            or any(name in vars(corr) for name in ("_step_cost", "blocked"))):
        return False
    import numpy as np
    from scipy.ndimage import label

    blocked = np.logical_or(corr.water, corr.water_forbidden)
    np.logical_or(blocked, corr.forbid, out=blocked)
    # Edge admissibility tests the destination cell. Do not use the
    # component proof when a caller starts on a cell which cannot be entered.
    if blocked[start]:
        return False
    if blocked[goal]:
        return True
    np.logical_not(blocked, out=blocked)
    pieces, _ = label(blocked, structure=np.ones((3, 3), dtype=bool))
    return bool(pieces[start] != pieces[goal])


def empty_bank_key(graph, corr, bank, minimum_run):
    """Identity of routing inputs, not rendered wet/compiled-road refusals."""
    import hashlib
    import numpy as np
    import route
    if type(corr) is not route.Corridor:
        return None
    digest = hashlib.sha256()
    for name, value in sorted(vars(corr).items()):
        if name == "fld":
            # The canonical edge predicate reads derived corridor arrays.
            continue
        if isinstance(value, np.ndarray):
            digest.update(repr((name, value.dtype.str, value.shape)).encode())
            digest.update(value.tobytes())
        elif value is None or isinstance(value, (bool, int, float, str, dict)):
            digest.update(repr((name, value)).encode())
        else:
            return None
    for name in ("lab", "land_lab"):
        value = getattr(graph, name)
        digest.update(repr((name, value.dtype.str, value.shape)).encode())
        digest.update(value.tobytes())
    policy = (route.GRADE_CEILING, tuple(sorted(route.BIOME_NAMES.items())),
              graph.network_id, tuple(map(float, bank["xz"])), minimum_run)
    return (digest.digest(), policy,
            route.Corridor._step_cost, route.Corridor.blocked,
            route.Corridor.nearest_allowed, route.Corridor.cell_of,
            route.Corridor.cell_world)


_APPROACH_NEIGHBOURS = ((-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
                        (-1, -1, math.sqrt(2)), (-1, 1, math.sqrt(2)),
                        (1, -1, math.sqrt(2)), (1, 1, math.sqrt(2)))


def short_dry_component(corr, start, *, max_cells=128):
    """Decide scheduling only: is the native start component small to exhaust?"""
    if (type(corr) is not _NATIVE_CORRIDOR or corr.forbid_all_water is not True
            or _edge_policy() is None
            or any(name in vars(corr) for name in ("_step_cost", "blocked"))):
        return False
    seen, pending = {start}, [start]
    try:
        while pending:
            a = pending.pop()
            i, j = a
            for di, dj, scale in _APPROACH_NEIGHBOURS:
                ni, nj = i + di, j + dj
                if not (0 <= ni < corr.m and 0 <= nj < corr.m):
                    continue
                b = ni, nj
                if b in seen or corr._step_cost(a, b, scale * corr.cell_m) is None:
                    continue
                if len(seen) == max_cells:
                    return False
                seen.add(b)
                pending.append(b)
    except (ArithmeticError, IndexError, TypeError, ValueError):
        return False
    return True


class ApproachTree:
    """Incremental single-source search using Corridor's actual edge predicate.

    The caller owns an immutable corridor/mask snapshot for this tree. A changed
    water-feedback mask requires a different tree, never an update in place.
    Goal settlement uses Dijkstra, so all returned paths minimise exactly the
    same directed edge cost as Corridor._astar (including diagonal steps).
    """
    def __init__(self, corr, start, edge_costs=None):
        import copy
        self.corr = copy.copy(corr)
        self.corr.forbid = None if corr.forbid is None else corr.forbid.copy()
        self.edge_costs = (edge_costs if edge_costs is not None
                           and edge_costs.compatible(self.corr) else None)
        self.start = start[0]*corr.m+start[1]
        self.cost = {self.start: 0.0}
        self.parent = {}
        self.closed = set()
        self.queue = [(0.0, self.start)]
        self.expanded = 0

    def path_to(self, goal):
        corr, m = self.corr, self.corr.m
        edge_costs = self.edge_costs
        if edge_costs is not None and not edge_costs.compatible(corr):
            # New policy/data must use native evaluation. As with uncached
            # trees, callers must create a fresh tree after changing inputs.
            edge_costs = None
        target = goal[0]*m+goal[1]
        neighbours = _APPROACH_NEIGHBOURS
        cell_m, forbid = corr.cell_m, corr.forbid
        pages = None if edge_costs is None else edge_costs._pages
        while target not in self.closed and self.queue:
            cost, current = heapq.heappop(self.queue)
            if current in self.closed:
                continue
            self.closed.add(current)
            self.expanded += 1
            i, j = divmod(current, m)
            if pages is not None:
                page_id, local = divmod(current, 256)
                states, costs = pages.get(page_id) or edge_costs._new_page(page_id)
                first = local*8
            for direction, (di, dj, scale) in enumerate(neighbours):
                ni, nj = i+di, j+dj
                if not (0 <= ni < m and 0 <= nj < m):
                    continue
                node = ni*m+nj
                if node in self.closed:
                    continue
                if edge_costs is None:
                    edge = corr._step_cost((i,j), (ni,nj), scale*cell_m)
                elif forbid is not None and bool(forbid[ni, nj]):
                    continue
                else:
                    slot = first+direction
                    state = states[slot]
                    if state == 1:
                        continue
                    edge = (costs[slot] if state else
                            edge_costs._fill(states, costs, slot, (i,j), (ni,nj),
                                             scale*cell_m))
                if edge is None:
                    continue
                proposed = cost+edge
                if proposed < self.cost.get(node, math.inf):
                    self.cost[node] = proposed
                    self.parent[node] = current
                    heapq.heappush(self.queue, (proposed, node))
        if target not in self.closed:
            return None
        path = [target]
        while path[-1] != self.start:
            path.append(self.parent[path[-1]])
        return [corr.cell_world(*divmod(node, m)) for node in reversed(path)]


def _fresh_dry_path(corr, start, goal):
    if _dry_goal_isolated(corr, start, goal):
        return None
    return ApproachTree(corr, start).path_to(goal)


def _dry_goal_isolated(corr, start, goal):
    """Prove a small goal component cannot be entered from the bank.

    A reverse walk follows the exact directed native edge predicate. Hitting
    its work bound is not proof: the caller still runs the same forward tree.
    """
    if (start == goal or type(corr) is not _NATIVE_CORRIDOR
            or corr.forbid_all_water is not True or corr.guidance is not None
            or _edge_policy() is None
            or any(name in vars(corr) for name in ("_step_cost", "blocked"))):
        return False
    seen = {goal}
    pending = [goal]
    step = corr._step_cost
    m, cell_m = corr.m, corr.cell_m
    try:
        while pending:
            current = pending.pop()
            i, j = current
            for di, dj, scale in _APPROACH_NEIGHBOURS:
                a, b = i+di, j+dj
                if not (0 <= a < m and 0 <= b < m):
                    continue
                previous = a, b
                if previous in seen or step(previous, current, scale*cell_m) is None:
                    continue
                # An unenterable cell can still be the forward search origin.
                if previous == start or len(seen) == 128:
                    return False
                seen.add(previous)
                pending.append(previous)
    except (ArithmeticError, IndexError, TypeError, ValueError):
        # A reverse-only edge may not be read by the forward search.
        return False
    return True


_DRY_CACHE_BYTES = 128 * 1024 * 1024
_DRY_CACHE_ENTRIES = 32
_DRY_STABLE_ARRAYS = tuple(name for name in _EDGE_ARRAYS if name != "guidance")


class _DryApproachAnswers:
    """Completed dry paths for one shore contact; no resumable tree state."""

    def __init__(self):
        self.static = None
        self.answers = OrderedDict()
        self.dynamic_bytes = 0

    def path(self, corr, start, goal):
        import numpy as np

        policy = _edge_policy()
        if (policy is None or type(corr) is not _NATIVE_CORRIDOR
                or corr.forbid_all_water is not True
                or _route.Corridor.cell_world is not _NATIVE_CELL_WORLD
                or any(name in vars(corr) for name in ("_step_cost", "blocked", "cell_world"))):
            return ApproachTree(corr, start).path_to(goal)
        scalars = tuple(getattr(corr, name) for name in _EDGE_VALUES)
        penalties = corr.biome_penalty
        if (any(type(value) not in (int, float, bool) for value in scalars)
                or type(penalties) not in (dict, MappingProxyType)
                or any(type(key) is not str or type(value) not in (int, float)
                       for key, value in penalties.items())):
            return ApproachTree(corr, start).path_to(goal)

        stable = tuple(getattr(corr, name) for name in _DRY_STABLE_ARRAYS)
        changing = (corr.guidance, corr.forbid)
        arrays = (*stable, *changing)
        if any(a is not None and (type(a) is not np.ndarray
               or a.shape != (corr.m, corr.m) or a.dtype.kind not in "bifu") for a in arrays):
            return ApproachTree(corr, start).path_to(goal)
        static_bytes = sum(a.nbytes for a in stable if a is not None)
        dynamic_bytes = sum(a.nbytes for a in changing if a is not None)
        if static_bytes + dynamic_bytes > _DRY_CACHE_BYTES:
            return ApproachTree(corr, start).path_to(goal)

        def pack(a):
            return None if a is None else (a.dtype.str, a.tobytes(order="C"))

        # Own the exact inputs. Identity of a borrowed ndarray cannot prove
        # equality after a caller mutates the mask, terrain or guidance.
        static = scalars, policy, tuple(sorted(penalties.items())), tuple(map(pack, stable))
        if static != self.static:
            self.static = static
            self.answers.clear()
            self.dynamic_bytes = 0
        key = start, goal, tuple(map(pack, changing))
        entry = self.answers.pop(key, None)
        if entry is not None:
            self.answers[key] = entry
            answer, _ = entry
            return None if answer is None else list(answer)

        # Never retain an interrupted search or any higher-level physical
        # refusal. Footprint, water feedback and writer guards run again.
        answer = _fresh_dry_path(corr, start, goal)
        while self.answers and (len(self.answers) >= _DRY_CACHE_ENTRIES
                or static_bytes + self.dynamic_bytes + dynamic_bytes > _DRY_CACHE_BYTES):
            _, (_, evicted_bytes) = self.answers.popitem(last=False)
            self.dynamic_bytes -= evicted_bytes
        self.answers[key] = (None if answer is None else tuple(answer), dynamic_bytes)
        self.dynamic_bytes += dynamic_bytes
        return answer


_dry_approach_answers = ContextVar("_dry_approach_answers", default=None)


@contextmanager
def reuse_dry_approach_paths():
    token = _dry_approach_answers.set(_DryApproachAnswers())
    try:
        yield
    finally:
        _dry_approach_answers.reset(token)


def fresh_dry_approach_path(corr, start, goal):
    answers = _dry_approach_answers.get()
    if answers is None:
        return _fresh_dry_path(corr, start, goal)
    return answers.path(corr, start, goal)


class SeatingRefusals:
    """ONLY land_seated_deck_stations failures, never prepare_geometry failures.

    Scope is NONTERMINAL declared crossings only. The concrete callee's
    assembly/existing-carrier/bent-spacing helper is called ONLY inside its
    terminal-bank branch, which this cache rejects. In the admitted branch,
    routes/support/existing bodies are not consumed. Refusals require identical
    span/datum/policy and EVERY observed terrain value; all later assembly,
    support, abutment and route-dependent guards still run independently.
    """
    def __init__(self, span, datum):
        if span.get("terminal_banks"):
            raise ValueError("seating refusal reuse is scoped to nonterminal declared crossings")
        self.span, self.datum = span, datum
        self.failures = []
        self.hits = 0

    def token(self):
        import boardwalk as bw
        if self.span.get("terminal_banks"):
            raise ValueError("terminal seating depends on assembly/carriers; no terrain-only reuse")
        facts = bw.asm.facts()
        primitives, functions = [], []
        for module in (bw, bw.asm, bw.routemod):
            values = [(key, value) for key, value in vars(module).items()
                      if isinstance(value, (bool, int, float, str, type(None)))]
            codes = [(key, value.__code__) for key, value in vars(module).items()
                     if hasattr(value, '__code__')]
            primitives.append((module.__name__, tuple(sorted(values))))
            functions.append((module.__name__, tuple(sorted(codes))))
        geometry = tuple(sorted((key, tuple(value.lo), tuple(value.hi))
                                for key, value in facts.items()))
        return (json.dumps(self.span, sort_keys=True), self.datum,
            bw.land_seated_deck_stations.__code__, tuple(primitives),
            tuple(functions), geometry, bw.road_instruments.STEP_LIMIT_PER_M,
            bw.asm.min_bay_m())

    def blocked(self, finished, *, token=None):
        token = self.token() if token is None else token
        for failure in self.failures:
            if failure['token'] == token and all(
                    finished(x,z) == height for x,z,height in failure['reads']):
                self.hits += 1
                return failure
        return None

    def probe(self, finished):
        import boardwalk as bw
        token = self.token()
        cached = self.blocked(finished, token=token)
        if cached is not None:
            return cached
        reads = {}
        def measured(x,z):
            value = finished(x,z)
            reads[(float(x),float(z))] = value
            return value
        bed = bw.asm.Bed.applied(measured,
            'PLANNED physical-query surface, exact canonical seating dependencies')
        try:
            bw.land_seated_deck_stations(self.span, bed, self.datum, report={})
        except SystemExit as error:
            vertices = set()
            for x,z in reads:
                x0,z0 = math.floor(x),math.floor(z)
                for sx in ((x0,) if x == x0 else (x0,x0+1)):
                    for sz in ((z0,) if z == z0 else (z0,z0+1)):
                        vertices.add((sx,sz))
            failure = dict(token=token, why=str(error), reads=tuple(
                (x,z,height) for (x,z),height in reads.items()),
                vertices=tuple(sorted(vertices)))
            self.failures.append(failure)
            return failure
        return None

    def summary(self):
        return dict(canonical_callee='boardwalk.land_seated_deck_stations',
            certificates=len(self.failures), equivalent_pairs_reused=self.hits,
            refusals=[dict(why=f['why'], terrain_queries=len(f['reads']),
                           bound_vertices=len(f['vertices'])) for f in self.failures])
