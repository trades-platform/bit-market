"""Endpoint-anchored, cycle-spun hard-threshold wavelet denoising of short price paths.

Ported from ``quant-strategies/backtest/strategies/etf_momentum/wavelet.py``
(``anchored_wavelet_path`` with the orthonormal Daubechies bases, ``periodic_hard_threshold``),
operation for operation so the paths match the source bit for bit. The source's separate Haar
kernel (``anchored_haar_path``) is not ported: no preset uses it. Every call works on the caller's
visible window only; reflection and cycle spinning are boundary conventions, not observations of
the future, and both real endpoints stay anchored.
"""

from __future__ import annotations

import numpy as np

# Orthonormal Daubechies scaling filters (sum = sqrt(2), unit energy).
_SQ3 = np.sqrt(3.)
_S10 = np.sqrt(10.)
_R3 = np.sqrt(5 + 2 * _S10)
DAUBECHIES = {
    "db2": np.array([1 + _SQ3, 3 + _SQ3, 3 - _SQ3, 1 - _SQ3]) / (4 * np.sqrt(2.)),
    "db3": np.sqrt(2.) / 32 * np.array([1 + _S10 + _R3, 5 + _S10 + 3 * _R3, 10 - 2 * _S10 + 2 * _R3,
                                         10 - 2 * _S10 - 2 * _R3, 5 + _S10 - 3 * _R3, 1 + _S10 - _R3]),
}
WAVELET_BASES = tuple(DAUBECHIES)


def _filters(basis: str):
    if basis not in DAUBECHIES:
        raise ValueError(f"unknown wavelet basis {basis!r}; expected one of {WAVELET_BASES}")
    low = DAUBECHIES[basis]
    high = low[::-1] * (-1.) ** np.arange(len(low))
    return low, high


def _analysis(x: np.ndarray, low: np.ndarray, high: np.ndarray):
    n = x.shape[-1]
    idx = (2 * np.arange(n // 2)[:, None] + np.arange(len(low))[None, :]) % n
    window = x[..., idx]
    return window @ low, window @ high


def periodic_hard_threshold(values: np.ndarray, threshold: np.ndarray, levels: int, basis: str) -> np.ndarray:
    """Periodic orthogonal DWT, hard threshold of details, then synthesis."""
    low, high = _filters(basis)
    approx = np.asarray(values, dtype=float).copy()
    details = []
    for _ in range(levels):
        if approx.shape[-1] < len(low):
            raise ValueError("decomposition level shorter than the wavelet filter")
        approx, detail = _analysis(approx, low, high)
        details.append(np.where(np.abs(detail) < np.asarray(threshold)[..., None], 0., detail))
    for detail in reversed(details):
        half = approx.shape[-1]
        restored = np.zeros((*approx.shape[:-1], 2 * half))
        base = 2 * np.arange(half)
        for k in range(len(low)):
            restored[..., (base + k) % (2 * half)] += approx * low[k] + detail * high[k]
        approx = restored
    return approx


def anchored_wavelet_path(prices: np.ndarray, threshold_scale: float = 1., levels: int = 3,
                          basis: str = "db2") -> np.ndarray:
    """Denoise complete positive price paths (time on the last axis).

    Remove each path's endpoint chord in log space, reflect to twice the window, average the
    hard-threshold reconstructions over every cyclic phase, restore the chord and both real
    endpoints. The threshold is ``threshold_scale * sigma * sqrt(2 ln window)`` with sigma from
    the finest level's median absolute detail.
    """
    low, high = _filters(basis)
    prices = np.asarray(prices, dtype=float)
    window = prices.shape[-1]
    if (window < 2 or not isinstance(levels, int) or isinstance(levels, bool) or levels < 1
            or (2 * window) % (2 ** levels) != 0 or (2 * window) // 2 ** (levels - 1) < len(low)):
        raise ValueError("reflected window must be divisible by 2 ** levels and cover the filter")
    if not np.isfinite(prices).all() or (prices <= 0).any():
        raise ValueError("anchored wavelet needs complete positive price paths")
    if not np.isfinite(threshold_scale) or threshold_scale < 0:
        raise ValueError("threshold_scale must be finite and non-negative")
    if threshold_scale == 0:
        return prices.copy()
    logs = np.log(prices)
    chord = logs[..., :1] + (logs[..., -1:] - logs[..., :1]) * np.linspace(0., 1., window)
    residual = logs - chord
    reflected = np.concatenate((residual, residual[..., ::-1]), axis=-1)
    phase = np.arange(2 * window)[:, None]
    time = np.arange(2 * window)[None, :]
    shifted = reflected[..., (time - phase) % (2 * window)]
    _, finest = _analysis(shifted, low, high)
    sigma = np.median(np.abs(finest), axis=-1) / .6744897501960817
    threshold = threshold_scale * sigma * np.sqrt(2. * np.log(float(window)))
    restored = periodic_hard_threshold(shifted, threshold, levels, basis)
    undo = np.broadcast_to((time + phase) % (2 * window), restored.shape)
    unshifted = np.take_along_axis(restored, undo, axis=-1)
    averaged = unshifted.mean(axis=-2)[..., :window]
    result = np.exp(chord + averaged)
    result[..., 0], result[..., -1] = prices[..., 0], prices[..., -1]
    return result
