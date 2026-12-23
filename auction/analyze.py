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
import re
import sqlite3
import statistics
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "auction.db"
OUT_PATH = BASE_DIR / "public" / "auction_analytics.json"

RISK_PATTERNS = [
    ("지분매각", r"지분\s*매각|공유자|지분\s*\d+분의"),
    ("유치권", r"유치권"),
    ("선순위임차인", r"선순위|대항력|보증금\s*인수|매수인.*인수|임차인.*인수"),
    ("인수권리", r"인수되는|말소되지\s*않|가처분|가등기|환매특약"),
    ("법정지상권", r"법정지상권|지상권"),
    ("대지권미등기", r"대지권\s*미등기|대지권\s*없음|건물만\s*매각|토지\s*제외"),
    ("위반건축물", r"위반건축물|무단증축|불법증축|미준공|사용승인\s*받지"),
    ("토지별도등기", r"별도등기|토지별도"),
    ("재매각", r"재매각|입찰보증금\s*20%"),
    ("제시외건물", r"제시외"),
]


def extract_risk_tags(*texts: str, assumed_rights: str = "", superficies: str = "") -> list[str]:
    blob = " ".join(t or "" for t in texts)
    tags = []
    if assumed_rights and assumed_rights.strip() not in ("", "없음", "해당없음"):
        tags.append("인수권리")
    if superficies and superficies.strip() not in ("", "없음", "해당없음"):
        tags.append("법정지상권")
    for label, pat in RISK_PATTERNS:
        if label not in tags and re.search(pat, blob):
            tags.append(label)
    return tags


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


# ---- 국토부 실거래가 기반 시세 추정 (collect_molit.py 가 쌓은 molit_trades 사용) ----
MOLIT_AREA_TOL = {"apt": 1.5, "rh": 2.0, "offi": 1.5, "sh": 5.0}
MOLIT_MIN_SAMPLE = 3


def extract_floor_txt(address: str) -> str:
    m = re.search(r"제?\s*(지하?\d+|\d+)\s*층", address or "")
    return f"{m.group(1)}층" if m else ""


def extract_build_year(appraisal_summary: str, molit_pool: list) -> int:
    m = re.search(r"(19\d{2}|20[0-2]\d)\s*(?:년|\.\d{1,2}\.\d{1,2})\s*(?:사용승인|준공|신축)", appraisal_summary or "")
    if m:
        return int(m.group(1))
    years = [t[4] for t in molit_pool if len(t) > 4 and t[4]]
    return int(statistics.median(years)) if years else 0


def load_molit_index(conn):
    """(service, 법정동) -> [(단지명, 전용면적㎡, 거래금액원, 계약년월, 건축년)] 인덱스. 테이블이 없으면 빈 인덱스."""
    idx = defaultdict(list)
    try:
        rows = conn.execute("""
            SELECT service, umd_nm, name, area_sqm, deal_amt_manwon, deal_ymd, build_year
            FROM molit_trades
            WHERE cancel_yn = 'N' AND area_sqm > 0 AND deal_amt_manwon > 0
              AND (
                service IN ('apt', 'rh', 'offi', 'sh')
                OR (service IN ('apt_rent', 'rh_rent') AND COALESCE(monthly_rent_manwon, 0) = 0)
              )
        """).fetchall()
    except sqlite3.OperationalError:
        return idx
    for svc, umd, name, area, amt, ymd, byr in rows:
        idx[(svc, umd or "")].append((name or "", float(area), int(amt) * 10000, ymd or "", int(byr or 0)))
    return idx


def jeonse_estimate(usage, dong, area, idx):
    """순수 전세 실거래 중앙값 기반 전세가 추정 (아파트·연립다세대)."""
    u = usage or ""
    if "아파트" in u:
        svc, tol = "apt_rent", 1.5
    elif any(k in u for k in ("다세대", "빌라", "연립")):
        svc, tol = "rh_rent", 2.0
    else:
        return None
    if not area or not dong:
        return None
    pool = [t for t in idx.get((svc, dong), []) if abs(t[1] - area) <= tol]
    if len(pool) < MOLIT_MIN_SAMPLE:
        return None
    prices = sorted(t[2] for t in pool)
    return {"est_amt": int(statistics.median(prices)), "sample_n": len(pool)}


def molit_service_for_usage(usage: str):
    u = usage or ""
    if "아파트" in u:
        return "apt"
    if any(k in u for k in ("다세대", "빌라", "연립")):
        return "rh"
    if "오피스텔" in u:
        return "offi"
    if "단독" in u or "다가구" in u:
        return "sh"
    return None


def _norm_name(s: str) -> str:
    return re.sub(r"\s+|아파트", "", s or "")


def listing_exclusive_area(area_detail: str, exclusive_area_sqm) -> float:
    if exclusive_area_sqm:
        return float(exclusive_area_sqm)
    m = re.search(r"(\d+(?:\.\d+)?)\s*㎡", area_detail or "")
    return float(m.group(1)) if m else 0.0


def market_estimate(usage, dong, building_name, area, idx, has_rh_data: bool = False):
    """실거래 중앙값 기반 시세 추정. 반환 dict: status, est_amt, sample_n, basis, real_disc_base."""
    u = usage or ""
    svc = molit_service_for_usage(u)
    if svc is None:
        return {"status": "unsupported", "sample_n": 0}
    if svc == "rh" and not has_rh_data:
        return {"status": "pending_api", "sample_n": 0}  # 연립·다세대 실거래 API 승인 대기
    if not area or not dong:
        return {"status": "no_area", "sample_n": 0}

    tol = MOLIT_AREA_TOL[svc]
    pool = [t for t in idx.get((svc, dong), []) if abs(t[1] - area) <= tol]
    basis = "법정동·면적"
    bn = _norm_name(building_name)
    if svc == "apt" and bn:
        named = []
        for t in pool:
            tn = _norm_name(t[0])
            if len(tn) >= 2 and len(bn) >= 2 and (tn in bn or bn in tn):
                named.append(t)
        if len(named) >= MOLIT_MIN_SAMPLE:
            pool = named
            basis = "단지·면적"
    if len(pool) < MOLIT_MIN_SAMPLE:
        return {"status": "insufficient", "sample_n": len(pool)}

    prices = sorted(t[2] for t in pool)
    return {
        "status": "ok",
        "est_amt": int(statistics.median(prices)),
        "sample_n": len(pool),
        "basis": basis,
        "est_min_amt": prices[0],
        "est_max_amt": prices[-1],
    }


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

    # 5-2. 시계열 추이 (매각일별 · 월별) — 매일 누적될수록 낙찰가율·유동성 흐름 확인
    date_groups = defaultdict(list)
    month_groups = defaultdict(list)
    for r in results:
        sd = (r["sale_date"] or "").strip()
        if len(sd) >= 8:
            date_groups[f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}"].append(r)
            month_groups[f"{sd[:4]}-{sd[4:6]}"].append(r)
    by_date = [{"label": k, **summarize_group(date_groups[k])} for k in sorted(date_groups.keys(), reverse=True)[:60]]
    by_month = [{"label": k, **summarize_group(month_groups[k])} for k in sorted(month_groups.keys(), reverse=True)[:24]]

    # 동일 건물 무더기 경매 건수 집계 (3건 이상 동시 출회 시 주의 태그)
    bldg_counts = defaultdict(int)
    for r in cur.execute("""
        SELECT sigungu, dong, building_name, COUNT(DISTINCT item_uid)
        FROM upcoming_listings
        WHERE building_name IS NOT NULL AND TRIM(building_name) != ''
        GROUP BY sigungu, dong, building_name
    """):
        if len((r[2] or "").strip()) >= 2:
            bldg_counts[(r[0] or "", r[1] or "", (r[2] or "").strip())] = int(r[3])

    # 6. 동환이 맞춤: 서울 아파트·빌라 대지지분 평당 최저가 TOP 50 (대지 5평 이상, 위험 태그 포함)
    land_top = []
    for r in cur.execute("""
        SELECT u.item_uid, u.case_no, u.court_name, u.sale_date, u.yuchal_cnt,
               u.sido, u.sigungu, u.dong, u.address, u.building_name, u.usage,
               u.appraisal_amt, u.min_bid_amt, u.min_bid_rate_pct,
               u.remarks, u.area_detail,
               d.exclusive_area_sqm, d.exclusive_area_pyeong,
               d.land_share_sqm, d.land_share_pyeong, d.min_bid_per_land_pyeong,
               d.assumed_rights, d.superficies, d.spec_remarks
        FROM upcoming_listings u
        JOIN item_details d ON u.item_uid = d.item_uid
        WHERE d.land_share_pyeong >= 5 AND d.land_share_pyeong <= 200 AND d.min_bid_per_land_pyeong IS NOT NULL
        GROUP BY u.item_uid
        ORDER BY d.min_bid_per_land_pyeong ASC
        LIMIT 50
    """):
        row = dict(r)
        tags = extract_risk_tags(
            row.pop("remarks", ""),
            row.pop("area_detail", ""),
            row.pop("spec_remarks", ""),
            assumed_rights=row.pop("assumed_rights", ""),
            superficies=row.pop("superficies", ""),
        )
        row["risk_tags"] = tags
        row["is_clean"] = len(tags) == 0
        land_top.append(row)

    # 7. 오늘의 추천 후보 레이더 (서울·경기 주거용 · 깨끗한 물건 우선 · 유찰 1~3회 · 현실 예산대)
    molit_idx = load_molit_index(conn)
    has_rh_data = any(k[0] == "rh" for k in molit_idx.keys())
    radar_candidates = []
    for r in cur.execute("""
        SELECT u.item_uid, u.case_no, u.court_name, u.sale_date, u.yuchal_cnt,
               u.sido, u.sigungu, u.dong, u.address, u.building_name, u.usage,
               u.appraisal_amt, u.min_bid_amt, u.min_bid_rate_pct,
               u.remarks, u.area_detail,
               d.item_uid AS has_detail,
               d.exclusive_area_sqm, d.exclusive_area_pyeong,
               d.land_share_sqm, d.land_share_pyeong, d.min_bid_per_land_pyeong,
               d.assumed_rights, d.superficies, d.spec_remarks, d.appraisal_summary
        FROM upcoming_listings u
        LEFT JOIN item_details d ON u.item_uid = d.item_uid
        WHERE (u.usage LIKE '%아파트%' OR u.usage LIKE '%다세대%' OR u.usage LIKE '%빌라%' OR u.usage LIKE '%연립%')
          AND u.min_bid_amt BETWEEN 100000000 AND 1000000000
          AND u.yuchal_cnt BETWEEN 1 AND 4
        GROUP BY u.item_uid
    """):
        row = dict(r)
        raw_area_detail = row.get("area_detail") or ""
        raw_appraisal = row.pop("appraisal_summary", "") or ""
        tags = extract_risk_tags(
            row.pop("remarks", ""),
            row.pop("area_detail", ""),
            row.pop("spec_remarks", ""),
            assumed_rights=row.pop("assumed_rights", ""),
            superficies=row.pop("superficies", ""),
        )
        row["detail_checked"] = bool(row.pop("has_detail", None))
        # 대지지분 상식 상한: 집합건물에서 단지 전체 대지가 잘못 들어간 값(200평 초과)은 무효 처리
        if (row.get("land_share_pyeong") or 0) > 200:
            row["land_share_pyeong"] = None
            row["min_bid_per_land_pyeong"] = None
        bcnt = bldg_counts.get((row["sigungu"] or "", row["dong"] or "", (row["building_name"] or "").strip()), 0)
        if bcnt >= 3:
            tags.append(f"다량경매({bcnt}건)")
        row["risk_tags"] = tags
        row["is_clean"] = len(tags) == 0

        # 순위(1순위 / 2순위 / 3순위) 및 추천 사유 산정
        is_seoul = "서울" in (row["sido"] or "")
        mbid = row["min_bid_amt"] or 0
        yc = row["yuchal_cnt"] or 0
        lpy = row["land_share_pyeong"] or 0
        reasons = []
        if is_seoul:
            reasons.append("서울")
        if row["is_clean"] and row["detail_checked"]:
            reasons.append("상세깨끗")
        elif row["is_clean"]:
            reasons.append("기본깨끗")
        if 2 <= yc <= 3:
            reasons.append(f"유찰{yc}회(최적)")
        elif yc:
            reasons.append(f"유찰{yc}회")
        if lpy >= 5:
            reasons.append(f"대지{lpy}평")

        if is_seoul and row["is_clean"] and row["detail_checked"] and (2 <= yc <= 3) and (150_000_000 <= mbid <= 650_000_000) and lpy >= 5:
            tier = 1
        elif row["is_clean"] and (1 <= yc <= 4) and (100_000_000 <= mbid <= 800_000_000):
            tier = 2
        else:
            tier = 3

        row["priority_tier"] = tier
        row["priority_label"] = f"{tier}순위"
        row["priority_reason"] = " · ".join(reasons)

        # 실거래 시세 추정 & 실질 할인율 (입찰가 = 최저입찰가 기준, 등급 기준에는 영향 없음)
        area = listing_exclusive_area(raw_area_detail, row.get("exclusive_area_sqm"))
        est = market_estimate(row["usage"], row["dong"], row["building_name"], area, molit_idx, has_rh_data=has_rh_data)
        row["exclusive_area_sqm"] = round(area, 2) if area else None
        row["floor_txt"] = extract_floor_txt(row.get("address") or "")
        svc_for_yr = molit_service_for_usage(row["usage"])
        row["build_year"] = extract_build_year(raw_appraisal, molit_idx.get((svc_for_yr, row["dong"] or ""), []) if svc_for_yr else [])
        row["market_status"] = est["status"]
        row["market_sample_n"] = est["sample_n"]
        row["market_basis"] = est.get("basis")
        row["market_est_amt"] = est.get("est_amt")
        row["market_est_min_amt"] = est.get("est_min_amt")
        row["market_est_max_amt"] = est.get("est_max_amt")
        if est.get("est_amt") and mbid:
            row["real_disc_pct"] = round((1 - mbid / est["est_amt"]) * 100, 1)
            if row["real_disc_pct"] >= 15:
                row["priority_reason"] = (row["priority_reason"] + f" · 실질할인{row['real_disc_pct']}%").strip(" ·")
        else:
            row["real_disc_pct"] = None

        # 전세가 대비 안전마진 (최저가 ÷ 주변 전세 중앙값)
        jest = jeonse_estimate(row["usage"], row["dong"], area, molit_idx)
        if jest and jest["est_amt"] and mbid:
            row["jeonse_est_amt"] = jest["est_amt"]
            row["jeonse_sample_n"] = jest["sample_n"]
            row["jeonse_ratio_pct"] = round(mbid / jest["est_amt"] * 100, 1)
            if row["jeonse_ratio_pct"] <= 100:
                row["priority_reason"] = (row["priority_reason"] + f" · 전세이하({row['jeonse_ratio_pct']}%)").strip(" ·")
        else:
            row["jeonse_est_amt"] = None
            row["jeonse_sample_n"] = 0
            row["jeonse_ratio_pct"] = None
        radar_candidates.append(row)

    # 정렬: 1순위 → 2순위 → 3순위 → 상세확인 우선 → 대지지분 평당가 낮은순 → 최저가율 낮은순
    radar_candidates.sort(key=lambda x: (
        x["priority_tier"],
        0 if "서울" in (x["sido"] or "") else 1,
        0 if x["detail_checked"] else 1,
        x["min_bid_per_land_pyeong"] if x["min_bid_per_land_pyeong"] else 10**12,
        x["min_bid_rate_pct"] if x["min_bid_rate_pct"] is not None else 999,
    ))
    radar_candidates = radar_candidates[:150]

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
        "by_date": by_date,
        "by_month": by_month,
        "land_share_top": land_top,
        "radar_candidates": radar_candidates,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(analytics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"분석 완료 → {OUT_PATH} (유동성 {overall['sold_rate_pct']}%, 대지지분 TOP {len(land_top)}건)")


if __name__ == "__main__":
    run_analysis()
