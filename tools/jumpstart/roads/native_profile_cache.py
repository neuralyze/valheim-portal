"""Reuse pure native fits within one candidate, never search or writer verdicts."""
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
import struct

import numpy as np


class NativeProfileFits:
    """One preview's unchanged solver policy, with no reuse across candidates.

    The constraints and geometry are keyed by exact bytes. The caller can
    change or retain the returned draft without affecting a later retry.
    """

    def __init__(self, fit: Callable[..., dict], *, capacity: int = 32) -> None:
        self._fit = fit
        self._capacity = capacity
        self._results = OrderedDict()

    def __call__(self, t, s, lo, hi, free, ladder, *, pts, width_m, grade,
                 batter_m, lattice_m, held=None, terminal_caps=(True, True)) -> dict:
        basis = []
        for value in (t, s, lo, hi, free, pts, held):
            if value is None:
                basis.append(None)
            else:
                array = np.asarray(value)
                basis.append((array.shape, array.dtype.str, array.tobytes()))
        scalars = (*ladder, width_m, grade, batter_m, lattice_m)
        key = (tuple(basis), struct.pack(f"={len(scalars)}d", *scalars), terminal_caps)
        cached = self._results.get(key)
        if cached is not None:
            self._results.move_to_end(key)
            return deepcopy(cached)

        result = self._fit(t, s, lo, hi, free, ladder, pts=pts, width_m=width_m,
                           grade=grade, batter_m=batter_m, lattice_m=lattice_m,
                           held=held, terminal_caps=terminal_caps)
        self._results[key] = deepcopy(result)
        if len(self._results) > self._capacity:
            self._results.popitem(last=False)
        return result
