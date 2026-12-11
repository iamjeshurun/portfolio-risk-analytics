"""Point-in-time reporting: reproduce a report exactly as it was issued, then revise it when a
price correction arrives, tracing every changed metric to the observations that changed.

Prices are kept bitemporally in `price_observations` (effective date + knowledge date). A report
issued "as of" a knowledge date only sees observations known by then, so re-running it later gives
the same bytes. `latest_prices` is the comparison: it uses whatever is known now, as the live
cache does, and silently changes historical reports after a correction.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis import analyze_prices
from app.database import IssuedReport, PriceObservation

SOURCE = "observations"


def record_observations(db: Session, symbol: str, prices: pd.Series, observed_at: datetime, source: str = SOURCE) -> int:
    """Append observations that are new or differ from the latest known value for that date."""
    current = {d: v for d, v in _latest(db, [symbol], None, source).get(symbol, {}).items()}
    added = 0
    for ts, value in prices.dropna().items():
        day = ts.date() if hasattr(ts, "date") else ts
        if current.get(day) != float(value):
            db.add(PriceObservation(symbol=symbol, date=day, adjusted_close=float(value), source=source, observed_at=observed_at))
            added += 1
    db.commit()
    return added


def _latest(db: Session, symbols: list[str], known_at: datetime | None, source: str = SOURCE) -> dict[str, dict[date, float]]:
    query = select(PriceObservation).where(PriceObservation.symbol.in_(symbols), PriceObservation.source == source)
    if known_at is not None:
        query = query.where(PriceObservation.observed_at <= known_at)
    out: dict[str, dict[date, tuple[datetime, float]]] = {}
    for row in db.scalars(query.order_by(PriceObservation.observed_at, PriceObservation.id)):
        out.setdefault(row.symbol, {})[row.date] = (row.observed_at, row.adjusted_close)
    return {s: {d: v for d, (_, v) in days.items()} for s, days in out.items()}


def prices_frame(db: Session, symbols: list[str], start: date, end: date, known_at: datetime | None) -> pd.DataFrame:
    data = _latest(db, symbols, known_at)
    cols = {}
    for s in symbols:
        days = {d: v for d, v in data.get(s, {}).items() if start <= d <= end}
        cols[s] = pd.Series(list(days.values()), index=pd.DatetimeIndex(list(days.keys()), name="date"), dtype=float)
    return pd.concat([cols[s].rename(s) for s in symbols], axis=1).sort_index()


def _body(request: dict, known_at: datetime | None, prices: pd.DataFrame) -> str:
    weights = pd.Series({h["symbol"]: h["weight"] for h in request["holdings"]}, dtype=float)
    result = analyze_prices(prices, weights, request["risk_free_rate"], date.fromisoformat(request["start"]),
                            date.fromisoformat(request["end"]))
    payload = {"request": request, "known_at": known_at.isoformat() if known_at else None,
               "metrics": result.metrics.model_dump(), "observations": result.observations,
               "window": [result.start_date.isoformat(), result.end_date.isoformat()]}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def issue(db: Session, request: dict, known_at: datetime, supersedes: IssuedReport | None = None) -> IssuedReport:
    symbols = [h["symbol"] for h in request["holdings"]]
    body = _body(request, known_at, prices_frame(db, symbols, date.fromisoformat(request["start"]),
                                                 date.fromisoformat(request["end"]), known_at))
    report = IssuedReport(request=request, known_at=known_at, body=body,
                          body_sha256=hashlib.sha256(body.encode()).hexdigest(),
                          supersedes_id=supersedes.id if supersedes else None,
                          issued_at=datetime.now(UTC).replace(tzinfo=None))
    db.add(report)
    db.commit()
    return report


def reproduce(db: Session, report: IssuedReport) -> str:
    """Recompute an issued report from the observations known at its knowledge date."""
    symbols = [h["symbol"] for h in report.request["holdings"]]
    r = report.request
    return _body(r, report.known_at, prices_frame(db, symbols, date.fromisoformat(r["start"]), date.fromisoformat(r["end"]), report.known_at))


def latest_prices_body(db: Session, report: IssuedReport) -> str:
    """The comparison: the same request computed from the latest known prices."""
    symbols = [h["symbol"] for h in report.request["holdings"]]
    r = report.request
    body = json.loads(_body(r, None, prices_frame(db, symbols, date.fromisoformat(r["start"]), date.fromisoformat(r["end"]), None)))
    body["known_at"] = report.known_at.isoformat()
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def revise(db: Session, report: IssuedReport, known_at: datetime) -> tuple[IssuedReport, dict]:
    """Issue a revision as of `known_at` and explain it: every metric that changed, plus every
    observation in the window whose value changed between the two knowledge dates."""
    new = issue(db, report.request, known_at, supersedes=report)
    old_m, new_m = json.loads(report.body)["metrics"], json.loads(new.body)["metrics"]
    symbols = [h["symbol"] for h in report.request["holdings"]]
    start, end = date.fromisoformat(report.request["start"]), date.fromisoformat(report.request["end"])
    before, after = _latest(db, symbols, report.known_at), _latest(db, symbols, known_at)
    changed_inputs = [{"symbol": s, "date": d.isoformat(), "was": before.get(s, {}).get(d), "now": v}
                      for s in symbols for d, v in sorted(after.get(s, {}).items())
                      if start <= d <= end and before.get(s, {}).get(d) != v]
    changed_metrics = {k: {"was": old_m[k], "now": new_m[k], "inputs": changed_inputs} for k in old_m if old_m[k] != new_m[k]}
    return new, {"supersedes": report.id, "changed_metrics": changed_metrics, "changed_inputs": changed_inputs,
                 "explained": bool(changed_inputs) or not changed_metrics}
