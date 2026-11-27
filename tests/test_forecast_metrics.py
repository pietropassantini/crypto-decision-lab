"""E06: metrics and statistical tests, including the edge cases required before preregistration."""
from __future__ import annotations

import importlib.util
import math

import numpy as np
import pytest

from crypto_decision_lab import forecast_metrics as fm

HAS_SCIPY = importlib.util.find_spec("scipy") is not None


# ----------------------------------------------------------------- distributions

@pytest.mark.parametrize("t,df,expected", [(2.0, 10, 0.0366940), (0.0, 5, 0.5), (1.96, 1_000_000, 0.0249979),
                                            (-1.0, 3, 0.8044989), (3.5, 30, 0.000737)])
def test_t_survival_function(t, df, expected):
    assert fm.t_sf(t, df) == pytest.approx(expected, abs=2e-6)


@pytest.mark.skipif(not HAS_SCIPY, reason="scipy not installed")
def test_t_and_beta_against_scipy():
    from scipy import special, stats

    for t in (-4.2, -0.3, 0.0, 0.7, 1.645, 2.9, 8.0):
        for df in (1, 4, 29, 243, 355):
            assert fm.t_sf(t, df) == pytest.approx(stats.t.sf(t, df), rel=1e-9, abs=1e-14)
    for a, b, x in ((2.5, 0.5, 0.3), (120.0, 0.5, 0.97), (0.5, 3.0, 0.01)):
        assert fm.betainc(a, b, x) == pytest.approx(special.betainc(a, b, x), rel=1e-10)


def test_normal_quantile():
    assert fm.norm_ppf(0.975) == pytest.approx(1.959964, abs=1e-6)
    assert fm.norm_ppf(0.8) == pytest.approx(0.841621, abs=1e-6)
    assert fm.norm_ppf(0.001) == pytest.approx(-3.090232, abs=1e-6)


# ----------------------------------------------------------------- point metrics and skill

def test_mae_skill_and_zero_denominator():
    assert fm.mae_skill([0.5, -0.5], [1.0, -1.0]) == pytest.approx(0.5)
    assert fm.mae_skill([0.1, 0.1], [0.0, 0.0]) is None  # reference MAE zero -> undefined, not a number
    with pytest.raises(fm.InsufficientSample):
        fm.mae([])
    with pytest.raises(fm.StatisticsError):
        fm.mae_skill([0.1], [0.1, 0.2])
    with pytest.raises(fm.StatisticsError):
        fm.mae([np.nan])


def test_directional_accuracy_excludes_zeros():
    out = fm.directional_accuracy([0.1, -0.1, 0.0, 0.2], [0.2, 0.3, 0.1, 0.0])
    assert out == {"accuracy": 0.5, "n": 2, "excluded_zero": 2}
    assert fm.directional_accuracy([0.0], [0.1])["accuracy"] is None


# ----------------------------------------------------------------- probabilistic metrics

def test_pinball_known_values():
    levels = [0.1, 0.5, 0.9]
    assert fm.pinball([[1.0, 1.0, 1.0]], [1.0], levels) == 0.0
    # y = 2, all quantiles 1: losses 0.1, 0.5, 0.9 -> mean 0.5
    assert fm.pinball([[1.0, 1.0, 1.0]], [2.0], levels) == pytest.approx(0.5)
    with pytest.raises(fm.StatisticsError):
        fm.pinball([[1.0, 1.0]], [2.0], levels)


def test_crps_fair_estimator_matches_brute_force():
    rng = np.random.default_rng(0)
    x, y = rng.normal(size=(5, 17)), rng.normal(size=5)
    brute = [np.mean(np.abs(x[i] - y[i])) - np.abs(x[i][:, None] - x[i][None, :]).sum() / (2 * 17 * 16)
             for i in range(5)]
    assert np.allclose(fm.crps_samples(x, y), brute)
    with pytest.raises(fm.StatisticsError):
        fm.crps_samples(x[:, :1], y)


def test_coverage_brier_pit_reliability():
    cov = fm.coverage([0, 0, 0], [1, 1, 1], [0.5, 2.0, 1.0])
    assert cov["coverage"] == pytest.approx(2 / 3) and cov["mean_width"] == 1.0
    with pytest.raises(fm.StatisticsError):
        fm.coverage([1], [0], [0.5])
    assert fm.brier([1.0, 0.0, 0.5], [1, 0, 1]) == pytest.approx(0.25 / 3)
    with pytest.raises(fm.StatisticsError):
        fm.brier([1.2], [1])
    pit = fm.pit_histogram(np.tile(np.arange(10.0), (3, 1)), [4.5, 9.5, -1])
    assert sum(pit["counts"]) == 3
    rel = fm.reliability([0.05, 0.95, 0.95], [0, 1, 0])
    assert rel["bins"][9]["observed_frequency"] == 0.5


# ----------------------------------------------------------------- HAC and Diebold-Mariano

def test_hac_lag_zero_is_the_plain_variance_and_autocorrelation_inflates_it():
    rng = np.random.default_rng(1)
    white = rng.normal(size=400)
    assert fm.hac_variance(white, lag=0) == pytest.approx(np.var(white))
    ar = np.empty(400)
    ar[0] = 0
    for t in range(1, 400):
        ar[t] = 0.7 * ar[t - 1] + rng.normal()
    assert fm.hac_variance(ar) > 2.0 * np.var(ar)
    assert fm.newey_west_lag(245) == 4 and fm.newey_west_lag(356) == 5


def test_dm_detects_a_clear_improvement_and_respects_direction():
    rng = np.random.default_rng(2)
    ref = np.abs(rng.normal(0, 1.0, 300))
    better = ref * 0.8
    res = fm.diebold_mariano(ref, better)
    assert res.status == "OK" and res.p_value < 1e-6 and res.lag == fm.newey_west_lag(300)
    worse = fm.diebold_mariano(ref, ref * 1.2)
    assert worse.p_value > 0.999
    two = fm.diebold_mariano(ref, ref * 1.2, alternative="two-sided")
    assert two.p_value < 1e-6


def test_dm_zero_hac_variance_is_degenerate_and_conservative():
    same = np.full(50, 0.3)
    res = fm.diebold_mariano(same, same)
    assert res.status == "DEGENERATE" and res.p_value == 1.0 and res.statistic is None
    constant_gain = fm.diebold_mariano(np.full(50, 0.3), np.full(50, 0.2))
    assert constant_gain.status == "DEGENERATE" and constant_gain.p_value == 1.0


def test_dm_insufficient_sample_and_mismatch():
    with pytest.raises(fm.InsufficientSample):
        fm.diebold_mariano([1.0] * 5, [0.5] * 5)
    with pytest.raises(fm.StatisticsError):
        fm.diebold_mariano([1.0] * 20, [0.5] * 19)


def test_dm_on_autocorrelated_differential_is_less_significant_than_iid():
    rng = np.random.default_rng(3)
    n = 300
    noise = np.empty(n)
    noise[0] = 0
    for t in range(1, n):
        noise[t] = 0.8 * noise[t - 1] + rng.normal(0, 0.3)
    ref = np.full(n, 1.0) + 0.05
    model_ar = 1.0 + noise * 0.1
    shuffled = rng.permutation(model_ar)
    assert fm.diebold_mariano(ref, model_ar).p_value > fm.diebold_mariano(ref, shuffled).p_value


def test_dm_type_one_error_close_to_nominal():
    rng = np.random.default_rng(4)
    rejections = 0
    for _ in range(600):
        a, b = np.abs(rng.normal(size=245)), np.abs(rng.normal(size=245))
        rejections += fm.diebold_mariano(a, b).p_value < 0.05
    assert 0.025 < rejections / 600 < 0.08


# ----------------------------------------------------------------- bootstrap, Holm, MDE

def test_stationary_bootstrap_reproducible_with_expected_block_length():
    a = fm.stationary_bootstrap_indices(300, 7.0, 200, seed=5)
    b = fm.stationary_bootstrap_indices(300, 7.0, 200, seed=5)
    assert np.array_equal(a, b) and a.min() >= 0 and a.max() < 300
    continues = (a[:, 1:] == (a[:, :-1] + 1) % 300).mean()
    assert continues == pytest.approx(6 / 7, abs=0.02)


def test_bootstrap_bounds_bracket_the_estimate_and_handle_undefined():
    rng = np.random.default_rng(6)
    ref = rng.normal(0, 1, 300)
    model = ref * 0.9 + rng.normal(0, 0.05, 300)
    point = fm.mae_skill(model, ref)
    bounds = fm.bootstrap_skill_bounds(model, ref, reps=2000)
    assert bounds["lower"] < point < bounds["upper"] and bounds["status"] == "OK"
    zero = fm.bootstrap_skill_bounds([0.1, 0.2, 0.3], [0.0, 0.0, 0.0], reps=50)
    assert zero["status"] == "UNDEFINED" and zero["lower"] is None


def test_holm_adjustment():
    adj = fm.holm({"a": 0.01, "b": 0.04, "c": 0.03})
    assert adj == pytest.approx({"a": 0.03, "c": 0.06, "b": 0.06})
    assert fm.holm({"x": 0.6, "y": 0.9}) == {"x": 1.0, "y": 1.0}
    assert fm.holm({}) == {}


def test_minimum_detectable_skill():
    rng = np.random.default_rng(7)
    d = rng.normal(0.0, 0.01, 243)
    small = fm.minimum_detectable_skill(d, 0.02, 356)
    large = fm.minimum_detectable_skill(d, 0.02, 89)
    assert small == pytest.approx(large / 2, rel=1e-9) and small > 0
    assert fm.minimum_detectable_skill(d, 0.0, 356) is None
    z = fm.norm_ppf(0.95) + fm.norm_ppf(0.8)
    assert small == pytest.approx(z * math.sqrt(fm.hac_variance(d) / 356) / 0.02)
