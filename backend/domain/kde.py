from math import ceil, log

import numpy as np
from sklearn.neighbors import KernelDensity

from core.errors import DomainError
from domain.conditioning import MIN_EFFECTIVE, local_observations


def _fitted_distribution(rows, weight_g, humidity_pct):
    weights, effective, digest = local_observations(rows, weight_g, humidity_pct)
    durations = np.log(np.array([row["duration_minutes"] for row in rows], dtype=float))
    mean = float(np.average(durations, weights=weights))
    deviation = float(np.sqrt(np.average((durations - mean) ** 2, weights=weights)))
    bandwidth = max(0.08, 1.06 * deviation * effective ** -0.2)
    model = KernelDensity(kernel="gaussian", bandwidth=bandwidth).fit(
        durations.reshape(-1, 1), sample_weight=weights
    )
    grid = np.linspace(
        min(float(durations.min()), mean) - 6 * bandwidth,
        max(float(durations.max()), mean) + 6 * bandwidth,
        2048,
    )
    density = np.exp(model.score_samples(grid.reshape(-1, 1)))
    cdf = np.concatenate(([0], np.cumsum((density[:-1] + density[1:]) / 2)))
    cdf /= cdf[-1]
    return {
        "weights": weights,
        "effective": effective,
        "digest": digest,
        "durations": durations,
        "grid": grid,
        "cdf": cdf,
        "bandwidth": bandwidth,
    }


def estimate_window(rows, weight_g, humidity_pct):
    distribution = _fitted_distribution(rows, weight_g, humidity_pct)
    grid = distribution["grid"]
    cdf = distribution["cdf"]
    effective = distribution["effective"]
    bandwidth = distribution["bandwidth"]
    digest = distribution["digest"]
    p50, p90 = (max(5, ceil(value)) for value in np.exp(np.interp([0.5, 0.9], cdf, grid)))
    return {
        "algorithm": "conditional_gaussian_kde_log_minutes",
        "p50_minutes": p50,
        "p90_minutes": p90,
        "history_rows": len(rows),
        "effective_rows": round(effective, 2),
        "bandwidth_log_minutes": round(bandwidth, 6),
        "observation_digest": digest,
    }


def estimate_remaining_window(rows, weight_g, humidity_pct, elapsed_minutes):
    """Estimate the P50/P90 remaining minutes conditional on not being dry yet.

    The KDE is the same weighted log-minute model used for new slips.  Conditioning
    on a wet check at ``elapsed_minutes`` means using D | D > elapsed and then
    subtracting that elapsed time.
    """
    if hasattr(elapsed_minutes, "total_seconds"):
        elapsed_minutes = elapsed_minutes.total_seconds() / 60
    elapsed_minutes = max(0.0, float(elapsed_minutes))
    long_rows = [row for row in rows if float(row["duration_minutes"]) > elapsed_minutes]
    if len(long_rows) < MIN_EFFECTIVE:
        raise DomainError(409, "too few long-duration observations for a remaining-time estimate")

    distribution = _fitted_distribution(rows, weight_g, humidity_pct)
    grid = distribution["grid"]
    cdf = distribution["cdf"]
    x0 = log(max(5.0, elapsed_minutes))
    cdf_at_elapsed = float(np.interp(x0, grid, cdf, left=0.0, right=1.0))
    survival = 1.0 - cdf_at_elapsed

    # Effective weighted support in the observed long tail, after renormalizing
    # the original feature weights.
    weights = np.asarray(distribution["weights"], dtype=float)
    long_mask = np.asarray(
        [float(row["duration_minutes"]) > elapsed_minutes for row in rows], dtype=bool
    )
    long_weights = weights[long_mask]
    long_weight_sum = float(long_weights.sum())
    long_effective = (
        float(1.0 / np.sum((long_weights / long_weight_sum) ** 2))
        if long_weight_sum > 0 else 0.0
    )
    if survival <= 0.02:
        raise DomainError(409, "long-duration sample tail is too thin for a remaining-time estimate")

    # For conditional quantile q_p of D | D > e:
    # (F(q_p)-F(e))/(1-F(e)) = p  =>  F(q_p) = p + (1-p)F(e).
    total_p50_value, total_p90_value = np.exp(np.interp(
        [0.5 + 0.5 * cdf_at_elapsed, 0.9 + 0.1 * cdf_at_elapsed], cdf, grid
    ))
    remaining_p50 = max(1, ceil(float(total_p50_value) - elapsed_minutes))
    remaining_p90 = max(1, ceil(float(total_p90_value) - elapsed_minutes))
    return {
        "algorithm": "conditional_gaussian_kde_log_minutes",
        "remaining_algorithm": "survival_conditional_gaussian_kde_log_minutes",
        "conditioning": "duration_greater_than_elapsed_wet_check",
        "elapsed_minutes": round(elapsed_minutes, 2),
        "remaining_p50_minutes": remaining_p50,
        "remaining_p90_minutes": remaining_p90,
        # Convenience aliases for clients/tests using quantile-first naming.
        "p50_remaining_minutes": remaining_p50,
        "p90_remaining_minutes": remaining_p90,
        "conditional_total_p50_minutes": max(5, ceil(float(total_p50_value))),
        "conditional_total_p90_minutes": max(5, ceil(float(total_p90_value))),
        "history_rows": len(rows),
        "long_history_rows": len(long_rows),
        "long_effective_rows": round(long_effective, 2),
        "effective_rows": round(distribution["effective"], 2),
        "bandwidth_log_minutes": round(distribution["bandwidth"], 6),
        "cdf_at_wet_check": round(cdf_at_elapsed, 6),
        "survival_at_wet_check": round(survival, 6),
        "observation_digest": distribution["digest"],
    }
