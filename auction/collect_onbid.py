#!/usr/bin/env python3
"""
온비드(onbid.co.kr) 서울·경기 부동산 공매 진행 물건 + 최근 7일 입찰결과(낙찰·유찰) 수집기.

- 진행 물건 API: /op/cltrpbancinf/clbtcltrclg/cltrclbtcltrclg/CltrClbtCltrClgController/inqCltrClbtRlstClg.do
- 입찰 결과 API: /op/cltrpbancinf/bidrsltmng/cltrbidrslt/CltrBidRsltController/cltrBidRsltClg.do
- 저장:
  - auction/data/auction.db (onbid_upcoming, onbid_results 테이블)
  - auction/data/onbid_seoul_gyeonggi_upcoming_{YYYYMMDD}.json / .csv
  - auction/data/onbid_seoul_gyeonggi_results_{YYYYMMDD}.json / .csv
"""

import csv
import datetime as dt
import json
import math
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

BASE_URL = "https://www.onbid.co.kr"
UPCOMING_PATH = "/op/cltrpbancinf/clbtcltrclg/cltrclbtcltrclg/CltrClbtCltrClgController/inqCltrClbtRlstClg.do"
RESULTS_PATH = "/op/cltrpbancinf/bidrsltmng/cltrbidrslt/CltrBidRsltController/cltrBidRsltClg.do"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": BASE_URL + "/op/cltrpbancinf/clbtcltrclg/cltrclbtcltrclg/CltrClbtCltrClgController/mvmnCltrRlstClg.do",
}

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "auction.db"


def to_int(val, default=0):
    try:
        if val is None or val == "":
            return default
        return int(float(str(val).replace(",", "").strip()))
    except (ValueError, TypeError):
        return default


def to_float(val, default=None):
    try:
        if val is None or val == "":
            return default
        return float(str(val).replace(",", "").strip())
    except (ValueError, TypeError):
        return default


def post_form(path: str, params: dict, retries: int = 3) -> dict:
    data = urllib.parse.urlencode(params).encode("utf-8")
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(BASE_URL + path, data=data, headers=HEADERS, method="POST")
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(1.0 * attempt)
    raise RuntimeError(f"Onbid request failed ({path}): {last_err}")


def is_seoul_gyeonggi(item: dict) -> tuple[bool, str]:
    sido_full = (item.get("sidoSgkEmd") or item.get("sdnm") or "").strip()
    sido_short = (item.get("sidoEmd") or "").strip()
    name = (item.get("onbidCltrNm") or "").strip()
    text = f"{sido_full} {sido_short} {name}"
    if "서울" in sido_full or sido_short == "서울" or name.startswith("서울"):
        return True, "서울특별시"
    if "경기" in sido_full or sido_short == "경기" or name.startswith("경기"):
        return True, "경기도"
    return False, ""


def fetch_upcoming_seoul_gyeonggi(collected_at: str, delay: float = 0.1) -> list[dict]:
    first = post_form(UPCOMING_PATH, {"pageIndex": "1", "pageUnit": "100"})
    rows = first.get("cltrInfVOList") or []
    total = to_int(rows[0].get("rowcount"), 0) if rows else 0
    total_pages = math.ceil(total / 100) if total > 0 else 1
    print(f"[온비드 부동산 진행물건] 전국 {total:,}건 ({total_pages} pages) 스캔 중...", flush=True)

    all_rows = list(rows)
    for p in range(2, total_pages + 1):
        time.sleep(delay)
        res = post_form(UPCOMING_PATH, {"pageIndex": str(p), "pageUnit": "100"})
        batch = res.get("cltrInfVOList") or []
        if not batch:
            break
        all_rows.extend(batch)
        if p % 10 == 0 or p == total_pages:
            print(f"  진행 {p}/{total_pages} (누적 {len(all_rows):,}건)", flush=True)

    items = []
    seen = set()
    for r in all_rows:
        ok, sido = is_seoul_gyeonggi(r)
        if not ok:
            continue
        cltr_no = str(r.get("onbidCltrno") or "").strip()
        pbct_no = str(r.get("pbctNo") or "").strip()
        uid = f"ONBID_{cltr_no}_{pbct_no}"
        if uid in seen:
            continue
        seen.add(uid)

        appraisal = to_int(r.get("apslAsesAvgAmt") or r.get("cltrApslEvlAvgAmt"), 0)
        min_bid = to_int(r.get("lowstBidPrc") or r.get("minBidPrc"), 0)
        min_rate = round(min_bid / appraisal * 100, 2) if (min_bid > 0 and appraisal > 0) else None

        items.append({
            "onbid_uid": uid,
            "cltr_no": cltr_no,
            "pbct_no": pbct_no,
            "mng_no": (r.get("scrnIndctCltrMngNo") or "").strip(),
            "collected_at": collected_at,
            "sido": sido,
            "sigungu": (r.get("sggnm") or "").strip(),
            "dong": (r.get("emdNm") or "").strip(),
            "region_full": (r.get("sidoSgkEmd") or "").strip(),
            "title": (r.get("onbidCltrNm") or "").strip(),
            "category": (r.get("ctgrFullNm") or r.get("ctgrNm") or "").strip(),
            "disposal_method": (r.get("dspsMthodNm") or "").strip(),
            "property_type": (r.get("scrnPrptDvsnNm") or "").strip(),
            "org_name": (r.get("regOrgNm") or "").strip(),
            "status_name": (r.get("pbancPbctCltrStatNm") or r.get("pbctCltrStatNm") or "").strip(),
            "yuchal_cnt": to_int(r.get("uscbdCnt"), 0),
            "appraisal_amt": appraisal,
            "min_bid_amt": min_bid,
            "min_bid_rate_pct": min_rate,
            "land_sqm": to_float(r.get("landSqms")),
            "bld_sqm": to_float(r.get("bldSqms")),
            "bid_start": (r.get("pbctBegnDtm") or "").strip(),
            "bid_end": (r.get("pbctDdlnDt") or "").strip(),
            "open_dt": (r.get("pbctExctDt") or "").strip(),
            "view_cnt": to_int(r.get("inqCnt"), 0),
        })

    items.sort(key=lambda x: (x["open_dt"], x["sido"], x["sigungu"], x["mng_no"]))
    return items


def fetch_results_seoul_gyeonggi(collected_at: str, days: int = 7, delay: float = 0.1) -> list[dict]:
    today = dt.date.today()
    start = (today - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")

    first = post_form(RESULTS_PATH, {
        "pageIndex": "1", "pageUnit": "100",
        "srchOpbdBgdd": start, "srchOpbdEndd": end,
    })
    rows = first.get("cltrBidRsltClgInfVOList") or []
    total = to_int(rows[0].get("rowcount"), 0) if rows else 0
    total_pages = min(math.ceil(total / 100), 60) if total > 0 else 1
    print(f"\n[온비드 입찰결과 {start}~{end}] 전국 {total:,}건 ({total_pages} pages) 스캔 중...", flush=True)

    all_rows = list(rows)
    for p in range(2, total_pages + 1):
        time.sleep(delay)
        res = post_form(RESULTS_PATH, {
            "pageIndex": str(p), "pageUnit": "100",
            "srchOpbdBgdd": start, "srchOpbdEndd": end,
        })
        batch = res.get("cltrBidRsltClgInfVOList") or []
        if not batch:
            break
        all_rows.extend(batch)
        if p % 15 == 0 or p == total_pages:
            print(f"  진행 {p}/{total_pages} (누적 {len(all_rows):,}건)", flush=True)

    items = []
    seen = set()
    for r in all_rows:
        # 부동산 필터: usgNm == 부동산 또는 ctgrFullNm에 토지/건물/주거/상가 포함
        usg = (r.get("usgNm") or "").strip()
        ctgr = (r.get("ctgrFullNm") or r.get("ctgrNm") or "").strip()
        if usg and usg != "부동산":
            continue
        ok, sido = is_seoul_gyeonggi(r)
        if not ok:
            continue

        cltr_no = str(r.get("onbidCltrno") or "").strip()
        pbct_no = str(r.get("pbctNo") or "").strip()
        open_dt = (r.get("pbctExctDt") or "").strip()
        uid = f"ONBID_{cltr_no}_{pbct_no}_{open_dt[:10]}"
        if uid in seen:
            continue
        seen.add(uid)

        min_bid = to_int(r.get("lowstBidPrc"), 0)
        win_bid = to_int(r.get("scbdAmt") or r.get("bidAmt"), 0)
        appraisal = to_int(r.get("apslAsesAvgAmt") or r.get("cltrApslEvlAvgAmt"), 0)
        win_rate = round(win_bid / appraisal * 100, 2) if (win_bid > 0 and appraisal > 0) else None

        items.append({
            "result_uid": uid,
            "cltr_no": cltr_no,
            "pbct_no": pbct_no,
            "mng_no": (r.get("scrnIndctCltrMngNo") or "").strip(),
            "collected_at": collected_at,
            "sido": sido,
            "sigungu": (r.get("sggnm") or "").strip(),
            "dong": (r.get("emdNm") or "").strip(),
            "title": (r.get("onbidCltrNm") or "").strip(),
            "category": ctgr,
            "status_name": (r.get("exctStatNm") or r.get("pbctStatNm") or "").strip(),
            "round_no": to_int(r.get("pbctNsq"), 1),
            "yuchal_cnt": to_int(r.get("uscbdCnt"), 0),
            "appraisal_amt": appraisal,
            "min_bid_amt": min_bid,
            "winning_bid_amt": win_bid,
            "winning_rate_pct": win_rate,
            "open_dt": open_dt,
            "bid_end": (r.get("pbctLastDdlnDt") or "").strip(),
        })

    items.sort(key=lambda x: (x["open_dt"], x["sido"], x["sigungu"]), reverse=True)
    return items


def save_sqlite(upcoming: list[dict], results: list[dict]) -> tuple[int, int]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS onbid_upcoming (
            onbid_uid TEXT PRIMARY KEY,
            cltr_no TEXT,
            pbct_no TEXT,
            mng_no TEXT,
            collected_at TEXT,
            sido TEXT,
            sigungu TEXT,
            dong TEXT,
            region_full TEXT,
            title TEXT,
            category TEXT,
            disposal_method TEXT,
            property_type TEXT,
            org_name TEXT,
            status_name TEXT,
            yuchal_cnt INTEGER,
            appraisal_amt INTEGER,
            min_bid_amt INTEGER,
            min_bid_rate_pct REAL,
            land_sqm REAL,
            bld_sqm REAL,
            bid_start TEXT,
            bid_end TEXT,
            open_dt TEXT,
            view_cnt INTEGER
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS onbid_results (
            result_uid TEXT PRIMARY KEY,
            cltr_no TEXT,
            pbct_no TEXT,
            mng_no TEXT,
            collected_at TEXT,
            sido TEXT,
            sigungu TEXT,
            dong TEXT,
            title TEXT,
            category TEXT,
            status_name TEXT,
            round_no INTEGER,
            yuchal_cnt INTEGER,
            appraisal_amt INTEGER,
            min_bid_amt INTEGER,
            winning_bid_amt INTEGER,
            winning_rate_pct REAL,
            open_dt TEXT,
            bid_end TEXT
        )
    """)

    if upcoming:
        cols = list(upcoming[0].keys())
        cur.executemany(
            f"INSERT OR REPLACE INTO onbid_upcoming ({','.join(cols)}) VALUES ({','.join(['?']*len(cols))})",
            [tuple(it[c] for c in cols) for it in upcoming],
        )
    if results:
        cols = list(results[0].keys())
        cur.executemany(
            f"INSERT OR REPLACE INTO onbid_results ({','.join(cols)}) VALUES ({','.join(['?']*len(cols))})",
            [tuple(it[c] for c in cols) for it in results],
        )

    conn.commit()
    up_cnt = cur.execute("SELECT COUNT(*) FROM onbid_upcoming").fetchone()[0]
    rs_cnt = cur.execute("SELECT COUNT(*) FROM onbid_results").fetchone()[0]
    conn.close()
    return up_cnt, rs_cnt


def save_files(prefix: str, items: list[dict], stamp: str):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    jp = DATA_DIR / f"{prefix}_{stamp}.json"
    cp = DATA_DIR / f"{prefix}_{stamp}.csv"
    jp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    if items:
        with open(cp, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(items[0].keys()))
            w.writeheader()
            w.writerows(items)


def main():
    collected_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stamp = dt.datetime.now().strftime("%Y%m%d")

    upcoming = fetch_upcoming_seoul_gyeonggi(collected_at)
    results = fetch_results_seoul_gyeonggi(collected_at, days=7)

    up_db, rs_db = save_sqlite(upcoming, results)
    save_files("onbid_seoul_gyeonggi_upcoming", upcoming, stamp)
    save_files("onbid_seoul_gyeonggi_results", results, stamp)

    print("\n================ 온비드 공매 수집 요약 ================")
    print(f"서울·경기 진행 물건: {len(upcoming):,}건 (DB 누적 {up_db:,}건)")
    for k, v in Counter(it["sido"] for it in upcoming).most_common():
        print(f"  - {k}: {v:,}건")
    print(f"서울·경기 최근 7일 입찰결과: {len(results):,}건 (DB 누적 {rs_db:,}건)")
    for k, v in Counter(it["status_name"] for it in results).most_common():
        print(f"  - {k}: {v:,}건")


if __name__ == "__main__":
    main()
