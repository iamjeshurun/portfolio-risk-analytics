"""A report issued before a price correction must reproduce byte-for-byte later; a revision must
explain every changed metric by the observations that changed. The latest-prices comparison shows
what goes wrong without knowledge dates."""
import json
from datetime import date, datetime

import pandas as pd
import pytest
from sqlalchemy.orm import Session

from app import point_in_time as pit
from app.database import init_db, make_engine

T1 = datetime(2026, 3, 1, 21, 0)   # first load
T2 = datetime(2026, 3, 9, 21, 0)   # vendor correction arrives
REQUEST = {"holdings": [{"symbol": "AAA", "weight": 0.6}, {"symbol": "BBB", "weight": 0.4}],
           "start": "2026-01-02", "end": "2026-02-27", "risk_free_rate": 0.02}


@pytest.fixture
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'pit.db'}")
    init_db(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def series(start_value, step):
    days = pd.bdate_range("2026-01-02", "2026-02-27")
    return pd.Series([start_value + step * i + (3 if i % 7 == 0 else 0) for i in range(len(days))], index=days, dtype=float)


def load(db):
    pit.record_observations(db, "AAA", series(100, 0.5), T1)
    pit.record_observations(db, "BBB", series(50, -0.1), T1)
    # The vendor later corrects one bad AAA print (a drawdown that never happened).
    corrected = series(100, 0.5)
    bad_day = corrected.index[20]
    return bad_day


def test_issued_report_reproduces_after_a_correction_and_latest_prices_do_not(db):
    load(db)
    aaa = series(100, 0.5)
    aaa.iloc[20] = aaa.iloc[20] * 0.7  # the original feed had a bad print
    pit.record_observations(db, "AAA", aaa, T1 + pd.Timedelta(minutes=1).to_pytimedelta())
    v1 = pit.issue(db, REQUEST, known_at=datetime(2026, 3, 2))
    pit.record_observations(db, "AAA", series(100, 0.5), T2)  # correction: the bad print is fixed

    assert pit.reproduce(db, v1) == v1.body, "as-of replay is byte-identical"
    latest = pit.latest_prices_body(db, v1)
    assert latest != v1.body, "latest-prices replay silently changes the historical report"
    assert json.loads(latest)["metrics"]["max_drawdown"] != json.loads(v1.body)["metrics"]["max_drawdown"]

    v2, why = pit.revise(db, v1, known_at=datetime(2026, 3, 10))
    assert v2.supersedes_id == v1.id and v2.body != v1.body
    assert why["changed_inputs"] == [{"symbol": "AAA", "date": aaa.index[20].date().isoformat(),
                                      "was": aaa.iloc[20], "now": series(100, 0.5).iloc[20]}]
    assert "max_drawdown" in why["changed_metrics"] and why["explained"]
    assert pit.reproduce(db, v1) == v1.body, "v1 still reproduces after the revision"


def test_unchanged_observations_are_not_duplicated(db):
    assert pit.record_observations(db, "AAA", series(100, 0.5), T1) > 0
    assert pit.record_observations(db, "AAA", series(100, 0.5), T2) == 0


def test_revision_without_new_information_changes_nothing(db):
    load(db)
    v1 = pit.issue(db, REQUEST, known_at=datetime(2026, 3, 2))
    v2, why = pit.revise(db, v1, known_at=datetime(2026, 3, 3))
    assert v2.body.replace("2026-03-03", "2026-03-02") == v1.body
    assert why["changed_metrics"] == {} and why["changed_inputs"] == []


def test_split_and_distribution_adjusted_prices_match_independent_metrics(db):
    # Pre-split prices are divided by two. The ex-distribution adjusted level
    # includes the cash distribution, so a fall from 55 to 54 is flat at 55.
    from statistics import mean, stdev
    from math import sqrt

    days = pd.bdate_range("2026-01-02", periods=23)
    adjusted = [50.0] * 19 + [55.0, 55.0, 49.5, 54.45]
    raw = [100.0] * 19 + [110.0, 54.0, 48.6, 53.46]
    pit.record_observations(db, "AAA", pd.Series(raw, index=days), T1)
    request = {**REQUEST, "holdings": [{"symbol": "AAA", "weight": 1.0}],
               "end": days[-1].date().isoformat(), "risk_free_rate": 0.0}
    v1 = pit.issue(db, request, T1)
    pit.record_observations(db, "AAA", pd.Series(adjusted, index=days), T2)
    v2, changes = pit.revise(db, v1, T2)
    daily = [0.0] * 18 + [0.1, 0.0, -0.1, 0.1]
    expected = {
        "total_return": 0.089,
        "annualized_return": 1.089 ** (252 / 22) - 1,
        "annualized_volatility": stdev(daily) * sqrt(252),
        "max_drawdown": -0.1,
        "sharpe_ratio": mean(daily) / stdev(daily) * sqrt(252),
    }
    assert json.loads(v2.body)["metrics"] == pytest.approx(expected)
    assert pit.reproduce(db, v1) == v1.body
    assert set(changes["changed_metrics"]) == set(expected)
    assert all(change["inputs"] == changes["changed_inputs"] for change in changes["changed_metrics"].values())


def test_point_in_time_report_rejects_missing_interior_price(db):
    from app.errors import AppError

    load(db)
    days = series(50, -0.1).index
    clean_later = series(50, -0.1).drop(days[10])
    pit.record_observations(db, "CCC", clean_later, T1)
    request = {**REQUEST, "holdings": [{"symbol": "AAA", "weight": .6},
                                     {"symbol": "CCC", "weight": .4}]}
    with pytest.raises(AppError) as error:
        pit.issue(db, request, T1)
    assert error.value.code == "MISSING_DATA"
