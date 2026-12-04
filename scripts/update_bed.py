#!/usr/bin/env python3
"""Fetch fundamentals via Yahoo Finance and compute BED fair value into data/bed-auto.json."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yfinance as yf

ROOT = Path(__file__).resolve().parents[1]
WATCHLIST = Path(__file__).resolve().parent / "bed_watchlist.json"
OUT = ROOT / "data" / "bed-auto.json"
REQ_DEFAULT = 8.0


def discount_r(div_yield_pct: float, req: float) -> float:
    if div_yield_pct < 1:
        return req
    if div_yield_pct < 2:
        return req - 0.2
    if div_yield_pct < 3:
        return req - 0.4
    if div_yield_pct < 4:
        return req - 0.6
    if div_yield_pct < 5:
        return req - 0.8
    return req - 1.0


def calc_bed(price: float, bps: float, eps: float, dps: float, roe: float, req: float) -> dict:
    div_yield = (dps / price * 100) if price else float("nan")
    r = discount_r(div_yield, req) if math.isfinite(div_yield) else req
    roe_over_r = (roe / r) if r else float("nan")
    fair = round(bps * roe_over_r / 10) * 10 if math.isfinite(roe_over_r) else None
    parity = (price / fair) if fair else None
    expected = ((fair - price) / price) if fair and price else None
    per = (price / eps) if eps else None
    pbr = (price / bps) if bps else None
    return {
        "divYield": round(div_yield, 4) if math.isfinite(div_yield) else None,
        "r": round(r, 4),
        "roeOverR": round(roe_over_r, 4) if math.isfinite(roe_over_r) else None,
        "earnYield": round(eps / price * 100, 4) if price else None,
        "capitalMult": round(bps / price, 4) if price else None,
        "per": round(per, 4) if per is not None else None,
        "pbr": round(pbr, 4) if pbr is not None else None,
        "perr": round(per / roe, 4) if per is not None and roe else None,
        "pbrr": round(pbr / (roe / 10), 4) if pbr is not None and roe else None,
        "fair": fair,
        "parity": round(parity, 4) if parity is not None else None,
        "expected": round(expected, 4) if expected is not None else None,
    }


def _num(v):
    try:
        if v is None:
            return None
        n = float(v)
        if math.isnan(n) or math.isinf(n):
            return None
        return n
    except (TypeError, ValueError):
        return None


def fetch_one(symbol: str, name: str, req: float, market: str = "", rank: Optional[int] = None) -> dict:
    base = {"symbol": symbol, "name": name, "market": market or None, "rank": rank}
    t = yf.Ticker(symbol)
    info = {}
    try:
        info = t.info or {}
    except Exception as e:  # noqa: BLE001
        return {**base, "ok": False, "error": f"info: {e}"}

    price = _num(info.get("currentPrice")) or _num(info.get("regularMarketPrice"))
    if price is None:
        try:
            hist = t.history(period="5d")
            if hist is not None and not hist.empty:
                price = _num(hist["Close"].iloc[-1])
        except Exception:
            pass

    bps = _num(info.get("bookValue"))
    eps = _num(info.get("trailingEps")) or _num(info.get("epsTrailingTwelveMonths"))
    dps = _num(info.get("dividendRate"))
    if dps is None:
        dps = 0.0
    roe_raw = _num(info.get("returnOnEquity"))
    roe = (roe_raw * 100) if roe_raw is not None and abs(roe_raw) <= 2 else roe_raw

    # KR (and some) tickers often omit bookValue/EPS in .info — derive from statements
    shares = _num(info.get("sharesOutstanding"))
    if (bps is None or eps is None) and shares and shares > 0:
        try:
            bs = t.balance_sheet
            if bps is None and bs is not None and not bs.empty:
                for key in ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"):
                    if key in bs.index:
                        equity = _num(bs.loc[key].iloc[0])
                        if equity is not None:
                            bps = equity / shares
                            break
            inc = t.income_stmt
            if eps is None and inc is not None and not inc.empty:
                for key in ("Net Income", "Net Income Common Stockholders"):
                    if key in inc.index:
                        ni = _num(inc.loc[key].iloc[0])
                        if ni is not None:
                            eps = ni / shares
                            break
        except Exception:
            pass
    if roe is None and bps and eps and bps != 0:
        roe = (eps / bps) * 100

    missing = [k for k, v in (("price", price), ("bps", bps), ("eps", eps), ("roe", roe)) if v is None]
    disp_name = name or info.get("shortName") or symbol
    if missing:
        return {
            **base,
            "name": disp_name,
            "ok": False,
            "error": "missing: " + ", ".join(missing),
            "price": price,
            "bps": bps,
            "eps": eps,
            "dps": dps,
            "roe": roe,
        }

    # Skip clearly broken loss-making BED inputs
    if eps < 0 or roe < 0 or bps <= 0:
        return {
            **base,
            "name": disp_name,
            "ok": False,
            "error": "EPS/ROE/BPS not suitable for BED",
            "price": price,
            "bps": bps,
            "eps": eps,
            "dps": dps,
            "roe": roe,
        }

    metrics = calc_bed(price, bps, eps, dps, roe, req)
    return {
        **base,
        "name": disp_name,
        "ok": True,
        "currency": info.get("currency"),
        "price": round(price, 4),
        "bps": round(bps, 4),
        "eps": round(eps, 4),
        "dps": round(dps, 4),
        "roe": round(roe, 4),
        "req": req,
        **metrics,
    }


def main() -> None:
    watch = json.loads(WATCHLIST.read_text(encoding="utf-8"))
    stocks = []
    for row in watch:
        symbol = (row.get("symbol") or "").strip()
        if not symbol:
            continue
        name = (row.get("name") or "").strip()
        market = (row.get("market") or "").strip().lower()
        rank = row.get("rank")
        try:
            rank = int(rank) if rank is not None else None
        except (TypeError, ValueError):
            rank = None
        req = _num(row.get("req")) or REQ_DEFAULT
        print("fetch", market, rank, symbol, flush=True)
        stocks.append(fetch_one(symbol, name, req, market, rank))

    payload = {
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "source": "Yahoo Finance (yfinance) + BED formula",
        "rankNote": "KR: KOSPI 시총 상위(2026-12-04 부근) · US: 상장 시총 상위(비상장 SpaceX·Anthropic 제외)",
        "reqDefault": REQ_DEFAULT,
        "disclaimer": "자동 수집·계산 참고 자료이며 투자 판단과 책임은 본인에게 있습니다.",
        "stocks": stocks,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ok = sum(1 for s in stocks if s.get("ok"))
    print(f"DONE {OUT} ok={ok}/{len(stocks)}", flush=True)


if __name__ == "__main__":
    main()
