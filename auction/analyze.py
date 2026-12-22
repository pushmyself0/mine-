#!/usr/bin/env python3
"""
auction.db 기반 경매·공매 시장 패턴 분석기 (auction_data_strategy.pdf 1·2·6·8장).

출력: auction/public/auction_analytics.json
- overview: 전체 건수, 경매 시장 유동성(낙찰 ÷ 진행), 평균 유찰 횟수, 평균 낙찰가율
- by_yuchal: 입찰 시점 기준 유찰 횟수(mae_giil_cnt)별 낙찰 확률 & 평균/중앙 낙찰가율
- by_usage: 용도별 매각/유찰 건수 & 평균 낙찰가율
- by_sigungu: 서울·경기 주요 시군구별 매각/유찰 & 평균 낙찰가율
- by_court: 법원별 매각률 & 평균 낙찰가율
- by_price_band: 감정가 구간별 매각률 & 평균 낙찰가율
- land_share_top: 서울 아파트·빌라 대지지분 평당 최저가 낮은 순 TOP 50 (대지 5평 이상)
"""

import datetime as dt
import json
import sqlite3
import statistics
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "auction.db"
OUT_PATH = BASE_DIR / "public" / "auction_analytics.json"


def summarize_group(rows):
    total = len(rows)
    sold = [r for r in rows if r["status_code"] == "04"]
    failed = [r for r in rows if r["status_code"] == "03"]
    rates = [r["winning_rate_pct"] for r in sold if r["winning_rate_pct"] is not None]
    return {
        "total": total,
        "sold": len(sold),
        "failed": len(failed),
        "sold_rate_pct": round(len(sold) / total * 100, 1) if total else 0.0,
        "avg_win_rate_pct": round(sum(rates) / len(rates), 1) if rates else None,
        "median_win_rate_pct": round(statistics.median(rates), 1) if rates else None,
    }


def price_band(amt: int) -> str:
    if amt <= 0:
        return "미상"
    eok = amt / 1e8
    if eok < 1:
        return "1억 미만"
    if eok < 3:
        return "1~3억"
    if eok < 5:
        return "3~5억"
    if eok < 10:
        return "5~10억"
    if eok < 20:
        return "10~20억"
    return "20억 이상"


def run_analysis():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    results = [dict(r) for r in cur.execute("SELECT * FROM sale_results")]
    upcoming_cnt = cur.execute("SELECT COUNT(DISTINCT item_uid) FROM upcoming_listings").fetchone()[0]
    detail_cnt = cur.execute("SELECT COUNT(*) FROM item_details").fetchone()[0]

    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    onbid_up_cnt = cur.execute("SELECT COUNT(*) FROM onbid_upcoming").fetchone()[0] if "onbid_upcoming" in tables else 0
    onbid_rs_cnt = cur.execute("SELECT COUNT(*) FROM onbid_results").fetchone()[0] if "onbid_results" in tables else 0

    dates = sorted({r["sale_date"] for r in results if r["sale_date"]})
    overall = summarize_group(results)
    avg_yuchal = round(sum(r["mae_giil_cnt"] or 0 for r in results) / len(results), 2) if results else 0.0

    # 1. 유찰 횟수별 (입찰 시점 기준 mae_giil_cnt)
    yuchal_groups = defaultdict(list)
    for r in results:
        yc = r["mae_giil_cnt"] or 0
        key = "0회(신건)" if yc == 0 else (f"{yc}회" if yc < 5 else "5회 이상")
        yuchal_groups[key].append(r)
    yuchal_order = ["0회(신건)", "1회", "2회", "3회", "4회", "5회 이상"]
    by_yuchal = [{"label": k, **summarize_group(yuchal_groups[k])} for k in yuchal_order if k in yuchal_groups]

    # 2. 용도별
    usage_groups = defaultdict(list)
    for r in results:
        u = r["usage"] or "기타"
        if "아파트" in u:
            cat = "아파트"
        elif any(k in u for k in ("다세대", "빌라", "연립")):
            cat = "빌라·다세대"
        elif "오피스텔" in u:
            cat = "오피스텔"
        elif any(k in u for k in ("단독", "다가구", "주택")):
            cat = "단독·다가구"
        elif any(k in u for k in ("상가", "근린", "점포")):
            cat = "상가·근린"
        elif any(k in u for k in ("전답", "임야", "대지", "토지")):
            cat = "토지"
        else:
            cat = "기타"
        usage_groups[cat].append(r)
    by_usage = sorted(
        [{"label": k, **summarize_group(v)} for k, v in usage_groups.items()],
        key=lambda x: x["total"],
        reverse=True,
    )

    # 3. 시군구별 (서울·경기 상위 25개)
    sgg_groups = defaultdict(list)
    for r in results:
        sido = r["sido"] or ""
        sgg = r["sigungu"] or ""
        if not sgg or not any(k in sido for k in ("서울", "경기")):
            continue
        short_sido = "서울" if "서울" in sido else "경기"
        sgg_groups[f"{short_sido} {sgg}"].append(r)
    by_sigungu = sorted(
        [{"label": k, **summarize_group(v)} for k, v in sgg_groups.items() if len(v) >= 10],
        key=lambda x: x["total"],
        reverse=True,
    )[:25]

    # 4. 법원별
    court_groups = defaultdict(list)
    for r in results:
        c = r["court_name"] or "미상"
        court_groups[c].append(r)
    by_court = sorted(
        [{"label": k, **summarize_group(v)} for k, v in court_groups.items()],
        key=lambda x: x["total"],
        reverse=True,
    )[:15]

    # 5. 감정가 구간별
    band_groups = defaultdict(list)
    for r in results:
        band_groups[price_band(r["appraisal_amt"] or 0)].append(r)
    band_order = ["1억 미만", "1~3억", "3~5억", "5~10억", "10~20억", "20억 이상"]
    by_price_band = [{"label": k, **summarize_group(band_groups[k])} for k in band_order if k in band_groups]

    # 6. 동환이 맞춤: 서울 아파트·빌라 대지지분 평당 최저가 TOP 50 (대지 5평 이상)
    land_top = [dict(r) for r in cur.execute("""
        SELECT u.item_uid, u.case_no, u.court_name, u.sale_date, u.yuchal_cnt,
               u.sido, u.sigungu, u.dong, u.address, u.building_name, u.usage,
               u.appraisal_amt, u.min_bid_amt, u.min_bid_rate_pct,
               d.exclusive_area_sqm, d.exclusive_area_pyeong,
               d.land_share_sqm, d.land_share_pyeong, d.min_bid_per_land_pyeong
        FROM upcoming_listings u
        JOIN item_details d ON u.item_uid = d.item_uid
        WHERE d.land_share_pyeong >= 5 AND d.min_bid_per_land_pyeong IS NOT NULL
        GROUP BY u.item_uid
        ORDER BY d.min_bid_per_land_pyeong ASC
        LIMIT 50
    """)]

    conn.close()

    analytics = {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date_range": {"start": dates[0] if dates else "", "end": dates[-1] if dates else ""},
        "overview": {
            **overall,
            "avg_yuchal_cnt": avg_yuchal,
            "upcoming_count": upcoming_cnt,
            "detail_count": detail_cnt,
            "onbid_upcoming_count": onbid_up_cnt,
            "onbid_results_count": onbid_rs_cnt,
        },
        "by_yuchal": by_yuchal,
        "by_usage": by_usage,
        "by_sigungu": by_sigungu,
        "by_court": by_court,
        "by_price_band": by_price_band,
        "land_share_top": land_top,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(analytics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"분석 완료 → {OUT_PATH} (유동성 {overall['sold_rate_pct']}%, 대지지분 TOP {len(land_top)}건)")


if __name__ == "__main__":
    run_analysis()
