#!/usr/bin/env python3
"""
대법원 법원경매정보(courtauction.go.kr) 서울·경기 매각결과(낙찰 + 유찰 + 유찰횟수) 수집기.

- 수집 대상: 매각결과검색(PGJ158M01) - 최근 7일 매각/유찰 전체
- 고유 식별자:
  - item_uid  = {boCd}_{saNo}_{maemulSer} (법원코드 + 사건번호 + 물건번호)
  - round_uid = {boCd}_{saNo}_{maemulSer}_{maeGiil} (물건 + 매각기일)
- 저장:
  - auction/data/auction.db (SQLite, 일일/주간 누적)
  - auction/data/seoul_gyeonggi_results_{YYYYMMDD}.json
  - auction/data/seoul_gyeonggi_results_{YYYYMMDD}.csv (UTF-8-SIG, 엑셀 호환)
"""

import csv
import datetime as dt
import json
import math
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

API_URL = "https://www.courtauction.go.kr/pgj/pgjsearch/selectDspslSchdRsltSrch.on"
HEADERS = {
    "Content-Type": "application/json;charset=UTF-8",
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ158M00.xml",
}

REGIONS = [
    ("11", "서울특별시"),
    ("41", "경기도"),
]

# 대법원 mulStatcd 상태 코드 매핑
STATUS_MAP = {
    "01": "진행",
    "02": "변경",
    "03": "유찰",
    "04": "매각",
    "05": "매각허가",
    "06": "매각불허가",
    "07": "최고가매각허가결정",
    "08": "미납",
    "09": "취하",
    "10": "기각",
    "11": "정지",
    "12": "취소",
}

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "auction.db"


def to_int(val, default=0):
    try:
        if val is None or val == "":
            return default
        return int(str(val).replace(",", "").strip())
    except (ValueError, TypeError):
        return default


def fetch_page(sido_code: str, page_no: int, page_size: int = 40, retries: int = 3) -> dict:
    payload = {
        "dma_pageInfo": {
            "pageNo": page_no,
            "pageSize": str(page_size),
            "bfPageNo": "",
            "startRowNo": (page_no - 1) * page_size + 1,
            "totalCnt": "",
            "totalYn": "Y" if page_no == 1 else "N",
            "groupTotalCount": "",
        },
        "dma_srchGdsDtlSrchInfo": {
            "statNum": "3",
            "pgmId": "PGJ158M01",
            "cortStDvs": "2",
            "cortOfcCd": "",
            "jdbnCd": "",
            "csNo": "",
            "rprsAdongSdCd": sido_code,
            "rprsAdongSggCd": "",
            "rprsAdongEmdCd": "",
            "rdnmSdCd": "",
            "rdnmSggCd": "",
            "rdnmNo": "",
            "auctnGdsStatCd": "",
            "lclDspslGdsLstUsgCd": "",
            "mclDspslGdsLstUsgCd": "",
            "sclDspslGdsLstUsgCd": "",
            "dspslAmtMin": "",
            "dspslAmtMax": "",
            "aeeEvlAmtMin": "",
            "aeeEvlAmtMax": "",
            "flbdNcntMin": "",
            "flbdNcntMax": "",
            "lafjOrderBy": "",
        },
    }
    data = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(API_URL, data=data, headers=HEADERS, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(1.0 * attempt)
    raise RuntimeError(f"Failed fetching sido={sido_code} page={page_no}: {last_err}")


def fetch_region_all(sido_code: str, sido_name: str, delay: float = 0.15) -> list[dict]:
    first = fetch_page(sido_code, 1)
    page_info = first.get("data", {}).get("dma_pageInfo", {})
    total_cnt = to_int(page_info.get("totalCnt"), 0)
    rows = list(first.get("data", {}).get("dlt_srchResult", []))
    total_pages = math.ceil(total_cnt / 40) if total_cnt > 0 else 1
    print(f"[{sido_name}] totalCnt={total_cnt} ({total_pages} pages)", flush=True)

    for p in range(2, total_pages + 1):
        time.sleep(delay)
        res = fetch_page(sido_code, p)
        batch = res.get("data", {}).get("dlt_srchResult", [])
        if not batch:
            break
        rows.extend(batch)
        if p % 10 == 0 or p == total_pages:
            print(f"  [{sido_name}] page {p}/{total_pages} (rows={len(rows)})", flush=True)
    return rows


def normalize_and_group(raw_rows: list[dict], collected_at: str) -> list[dict]:
    """
    대법원 검색 결과는 한 물건(토지+건물 일괄매각 등)이 mokmulSer(목록번호) 단위로
    여러 행으로 내려온다. (boCd, saNo, maemulSer, maeGiil) 기준으로 물건 1건으로 병합한다.
    """
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in raw_rows:
        bo_cd = (row.get("boCd") or "").strip()
        sa_no = (row.get("saNo") or "").strip()
        maemul_ser = (row.get("maemulSer") or "1").strip()
        mae_giil = (row.get("maeGiil") or "").strip()
        round_uid = f"{bo_cd}_{sa_no}_{maemul_ser}_{mae_giil}"
        grouped[round_uid].append(row)

    items = []
    for round_uid, sub_rows in grouped.items():
        # mokmulSer 순으로 정렬
        sub_rows.sort(key=lambda r: to_int(r.get("mokmulSer"), 999))
        r0 = sub_rows[0]

        bo_cd = (r0.get("boCd") or "").strip()
        sa_no = (r0.get("saNo") or "").strip()
        maemul_ser = (r0.get("maemulSer") or "1").strip()
        item_uid = f"{bo_cd}_{sa_no}_{maemul_ser}"

        appraisal = to_int(r0.get("gamevalAmt"), 0)
        min_bid = to_int(r0.get("minmaePrice"), 0)
        win_bid = to_int(r0.get("maeAmt"), 0)
        yuchal_cnt = to_int(r0.get("yuchalCnt"), 0)
        stat_cd = (r0.get("mulStatcd") or "").strip()
        stat_name = STATUS_MAP.get(stat_cd, f"기타({stat_cd})")
        if stat_cd == "04" and win_bid <= 0:
            stat_name = "매각(금액미기재)"

        win_rate = round(win_bid / appraisal * 100, 2) if (win_bid > 0 and appraisal > 0) else None
        win_vs_min = round(win_bid / min_bid * 100, 2) if (win_bid > 0 and min_bid > 0) else None
        min_rate = round(min_bid / appraisal * 100, 2) if (min_bid > 0 and appraisal > 0) else None

        # 토지/건물/집합건물 내역 합치기
        conv_parts = []
        addresses = []
        for sr in sub_rows:
            ca = (sr.get("convAddr") or "").replace("\r\n", " ").replace("\n", " ").strip()
            if ca and ca not in conv_parts:
                conv_parts.append(ca)
            addr = (sr.get("printSt") or "").strip()
            if addr and addr not in addresses:
                addresses.append(addr)

        items.append({
            "round_uid": round_uid,
            "item_uid": item_uid,
            "collected_at": collected_at,
            "court_code": bo_cd,
            "court_name": (r0.get("jiwonNm") or "").strip(),
            "dept_name": (r0.get("jpDeptNm") or "").strip(),
            "case_no": (r0.get("srnSaNo") or "").strip(),
            "case_id": sa_no,
            "item_no": maemul_ser,
            "sale_date": (r0.get("maeGiil") or "").strip(),
            "decision_date": (r0.get("maegyuljGiil") or "").strip(),
            "status_code": stat_cd,
            "status_name": stat_name,
            "yuchal_cnt": yuchal_cnt,
            "mae_giil_cnt": to_int(r0.get("maeGiilCnt"), 0),
            "appraisal_amt": appraisal,
            "min_bid_amt": min_bid,
            "min_bid_rate_pct": min_rate,
            "winning_bid_amt": win_bid,
            "winning_rate_pct": win_rate,
            "winning_vs_min_pct": win_vs_min,
            "sido": (r0.get("hjguSido") or "").strip(),
            "sigungu": (r0.get("hjguSigu") or "").strip(),
            "dong": (r0.get("hjguDong") or "").strip(),
            "lot_no": (r0.get("daepyoLotno") or "").strip(),
            "address": addresses[0] if addresses else "",
            "building_name": (r0.get("buldNm") or "").strip(),
            "usage": (r0.get("dspslUsgNm") or "").strip(),
            "area_detail": " | ".join(conv_parts),
            "remarks": (r0.get("mulBigo") or "").strip(),
            "interest_cnt": to_int(r0.get("gwansMulRegCnt"), 0),
            "sub_items_cnt": len(sub_rows),
            "x_coord": (r0.get("xCordi") or "").strip(),
            "y_coord": (r0.get("yCordi") or "").strip(),
        })

    items.sort(key=lambda x: (x["sale_date"], x["sido"], x["sigungu"], x["case_no"], x["item_no"]))
    return items


def save_sqlite(items: list[dict]) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sale_results (
            round_uid TEXT PRIMARY KEY,
            item_uid TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            court_code TEXT,
            court_name TEXT,
            dept_name TEXT,
            case_no TEXT,
            case_id TEXT,
            item_no TEXT,
            sale_date TEXT,
            decision_date TEXT,
            status_code TEXT,
            status_name TEXT,
            yuchal_cnt INTEGER,
            mae_giil_cnt INTEGER,
            appraisal_amt INTEGER,
            min_bid_amt INTEGER,
            min_bid_rate_pct REAL,
            winning_bid_amt INTEGER,
            winning_rate_pct REAL,
            winning_vs_min_pct REAL,
            sido TEXT,
            sigungu TEXT,
            dong TEXT,
            lot_no TEXT,
            address TEXT,
            building_name TEXT,
            usage TEXT,
            area_detail TEXT,
            remarks TEXT,
            interest_cnt INTEGER,
            sub_items_cnt INTEGER,
            x_coord TEXT,
            y_coord TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sale_item_uid ON sale_results(item_uid)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sale_date ON sale_results(sale_date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sale_sido_status ON sale_results(sido, status_code)")

    cols = [
        "round_uid", "item_uid", "collected_at", "court_code", "court_name", "dept_name",
        "case_no", "case_id", "item_no", "sale_date", "decision_date", "status_code",
        "status_name", "yuchal_cnt", "mae_giil_cnt", "appraisal_amt", "min_bid_amt",
        "min_bid_rate_pct", "winning_bid_amt", "winning_rate_pct", "winning_vs_min_pct",
        "sido", "sigungu", "dong", "lot_no", "address", "building_name", "usage",
        "area_detail", "remarks", "interest_cnt", "sub_items_cnt", "x_coord", "y_coord",
    ]
    placeholders = ",".join(["?"] * len(cols))
    sql = f"INSERT OR REPLACE INTO sale_results ({','.join(cols)}) VALUES ({placeholders})"
    cur.executemany(sql, [tuple(it[c] for c in cols) for it in items])
    conn.commit()
    total_db = cur.execute("SELECT COUNT(*) FROM sale_results").fetchone()[0]
    conn.close()
    return total_db


def save_json_csv(items: list[dict], stamp: str) -> tuple[Path, Path]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    json_path = DATA_DIR / f"seoul_gyeonggi_results_{stamp}.json"
    csv_path = DATA_DIR / f"seoul_gyeonggi_results_{stamp}.csv"

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)

    if items:
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(items[0].keys()))
            writer.writeheader()
            writer.writerows(items)

    return json_path, csv_path


def print_summary(items: list[dict], total_db: int):
    print("\n================ 수집 결과 요약 ================")
    print(f"이번 수집 고유 물건 수: {len(items):,}건 (SQLite 누적: {total_db:,}건)")

    dates = sorted({it["sale_date"] for it in items if it["sale_date"]})
    if dates:
        print(f"매각기일 범위: {dates[0]} ~ {dates[-1]}")

    print("\n[1] 지역 × 상태별 현황")
    by_sido = defaultdict(Counter)
    for it in items:
        by_sido[it["sido"] or "미상"][it["status_name"]] += 1
    for sido, cnt in sorted(by_sido.items()):
        total = sum(cnt.values())
        detail = ", ".join(f"{k} {v}건" for k, v in cnt.most_common())
        print(f"  - {sido}: 총 {total:,}건 ({detail})")

    print("\n[2] 유찰 횟수별 분포 (낙찰 vs 유찰 · 평균 낙찰가율)")
    buckets = defaultdict(lambda: {"매각": 0, "유찰": 0, "기타": 0, "rates": []})
    for it in items:
        yc = it["yuchal_cnt"]
        b = f"{yc}회" if yc < 5 else "5회 이상"
        if it["status_code"] == "04":
            buckets[b]["매각"] += 1
            if it["winning_rate_pct"] is not None:
                buckets[b]["rates"].append(it["winning_rate_pct"])
        elif it["status_code"] == "03":
            buckets[b]["유찰"] += 1
        else:
            buckets[b]["기타"] += 1

    order = ["0회", "1회", "2회", "3회", "4회", "5회 이상"]
    for b in order:
        if b not in buckets:
            continue
        v = buckets[b]
        tot = v["매각"] + v["유찰"] + v["기타"]
        sold_pct = (v["매각"] / tot * 100) if tot else 0
        avg_rate = (sum(v["rates"]) / len(v["rates"])) if v["rates"] else 0
        rate_str = f"평균 낙찰가율 {avg_rate:.1f}%" if v["rates"] else "낙찰 없음"
        print(f"  - 유찰 {b:6s}: 총 {tot:4d}건 | 매각 {v['매각']:3d}건 ({sold_pct:4.1f}%) | 유찰 {v['유찰']:4d}건 | {rate_str}")

    print("\n[3] 주요 용도별 상위 10개")
    usage_cnt = Counter(it["usage"] or "미상" for it in items)
    for u, c in usage_cnt.most_common(10):
        print(f"  - {u}: {c:,}건")


def main():
    collected_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stamp = dt.datetime.now().strftime("%Y%m%d")

    raw_rows = []
    for code, name in REGIONS:
        raw_rows.extend(fetch_region_all(code, name))

    print(f"\n원본 행 수(목록 단위): {len(raw_rows):,}행 → 물건 단위로 병합 중...")
    items = normalize_and_group(raw_rows, collected_at)
    total_db = save_sqlite(items)
    json_path, csv_path = save_json_csv(items, stamp)
    print_summary(items, total_db)
    print(f"\n저장 완료:\n  - DB  : {DB_PATH}\n  - JSON: {json_path}\n  - CSV : {csv_path}")


if __name__ == "__main__":
    main()
