"""Cover around a cell: dense softwood (thermal and security cover) versus any closed forest.

Cd is the share of ground within `dense_radius_m` that is dense softwood; Cg is the share within
`closed_radius_m` that is closed forest. Cmix = max(Cd, scale * clip(Cg / closed_full)): dense softwood
is the best cover, but plain closed forest still counts for most of it where there is no softwood.
"""

from __future__ import annotations

import numpy as np
from scipy.signal import fftconvolve


def disk(radius_cells: float) -> np.ndarray:
    n = int(np.ceil(radius_cells))
    y, x = np.mgrid[-n:n + 1, -n:n + 1]
    return (x * x + y * y <= radius_cells * radius_cells).astype("float32")


def neighbourhood(mask: np.ndarray, radius_m: float, res: float) -> np.ndarray:
    """Share (0..1) of the cells within radius_m of each cell that are set. Near the grid edge only cells
    inside the grid are counted, so the edge is not read as bare ground."""
    k = disk(radius_m / res)
    num = fftconvolve(mask.astype("float32"), k, mode="same")
    den = fftconvolve(np.ones(mask.shape, "float32"), k, mode="same")
    return np.clip(num / np.maximum(den, 1e-6), 0, 1).astype("float32")


def mix(cd: np.ndarray, cg: np.ndarray, closed_full: float, scale: float) -> np.ndarray:
    return np.maximum(cd, scale * np.clip(cg / closed_full, 0, 1)).astype("float32")
