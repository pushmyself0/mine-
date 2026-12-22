#!/usr/bin/env python3
"""
대법원 법원경매정보(courtauction.go.kr) 물건 상세 정보 수집기.

- API: /pgj/pgj15B/selectAuctnCsSrchRslt.on
- 수집 항목:
  - 사건 기본정보 (경매종류, 접수일, 개시결정일, 청구금액)
  - 전용면적(㎡/평), 대지지분(㎡/평) — 대지권 비율(분자/분모) 정확 계산
  - 최저가 기준 대지지분 1평당 가격
  - 매각물건명세서 비고 (유치권, 임차인, 별도등기, 대지권 미등기 등), 인수되는 권리, 법정지상권
  - 감정평가 요항표 요약
  - 회차별 매각기일·최저입찰가·유찰/변경 이력 (round_history 테이블)
- 사용 예시:
  python auction/collect_details.py --sido 서울특별시 --usage 아파트,다세대,연립주택,다세대,빌라 --limit 100
  python auction/collect_details.py --all
"""

import argparse
import datetime as dt
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

API_URL = "https://www.courtauction.go.kr/pgj/pgj15B/selectAuctnCsSrchRslt.on"
HEADERS = {
    "Content-Type": "application/json;charset=UTF-8",
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml",
}

SQM_PER_PYEONG = 3.305785
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "auction.db"

DXDY_RSLT_MAP = {
    "001": "매각",
    "002": "유찰",
    "003": "변경",
    "004": "취하",
    "005": "정지",
    "006": "기각",
}


def to_float(val):
    if val is None or val == "":
        return None
    m = re.search(r"[\d,]+(?:\.\d+)?", str(val))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def fetch_detail(cort_ofc_cd: str, cs_no: str, item_no: str, retries: int = 3) -> dict:
    payload = {
        "dma_srchGdsDtlSrch": {
            "csNo": cs_no,
            "cortOfcCd": cort_ofc_cd,
            "dspslGdsSeq": str(item_no),
            "pgmId": "PGJ151M01",
            "srchInfo": {"sideDvsCd": "2"},
        }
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
            time.sleep(0.8 * attempt)
    raise RuntimeError(f"Failed detail {cort_ofc_cd}_{cs_no}_{item_no}: {last_err}")


def parse_detail(item_uid: str, min_bid_amt: int, res: dict, collected_at: str) -> tuple[dict, list[dict]]:
    cs = res.get("csBaseInfo") or {}
    dxdy = res.get("dspslGdsDxdyInfo") or {}
    obj_list = res.get("gdsDspslObjctLst") or []
    land_all = res.get("rgltLandLstAll") or []
    dxdy_list = res.get("gdsDspslDxdyLst") or []
    aee_list = res.get("aeeWevlMnpntLst") or []

    # 1. 전용면적 (집합건물) 또는 건물면적 파싱
    excl_sqm = 0.0
    for obj in obj_list:
        pjb = obj.get("pjbBuldList") or ""
        # e.g. "철근콘크리트조 67.87㎡"
        for m in re.finditer(r"(\d+(?:\.\d+)?)\s*㎡", pjb):
            excl_sqm += float(m.group(1))
    excl_sqm = round(excl_sqm, 2) if excl_sqm > 0 else None
    excl_pyeong = round(excl_sqm / SQM_PER_PYEONG, 2) if excl_sqm else None

    # 2. 대지지분 계산 (rgltLandLstAll: 대지권비율 분자/분모 × 토지면적)
    land_share_sqm = 0.0
    for grp in land_all:
        rows = grp if isinstance(grp, list) else [grp]
        for lr in rows:
            if not isinstance(lr, dict):
                continue
            land_ar = to_float(lr.get("landArDts"))
            nmrt = to_float(lr.get("rgltRateNmrtVal"))
            dnmn = to_float(lr.get("rgltRateDnmnVal"))
            if land_ar and nmrt and dnmn and dnmn > 0:
                land_share_sqm += land_ar * (nmrt / dnmn)
            elif land_ar and not dnmn:
                land_share_sqm += land_ar

    # rgltLandLstAll이 비어 있으면 토지 목록(gdsDspslObjctLst)에서 토지 면적 합산
    if land_share_sqm == 0.0:
        for obj in obj_list:
            if "토지" in (obj.get("rletDvsDts") or ""):
                ar = to_float(obj.get("pjbBuldList") or obj.get("landArDts"))
                if ar:
                    land_share_sqm += ar

    land_share_sqm = round(land_share_sqm, 2) if land_share_sqm > 0 else None
    land_share_pyeong = round(land_share_sqm / SQM_PER_PYEONG, 2) if land_share_sqm else None
    min_per_land_pyeong = (
        int(round(min_bid_amt / land_share_pyeong))
        if (min_bid_amt and min_bid_amt > 0 and land_share_pyeong and land_share_pyeong > 0)
        else None
    )

    # 3. 감정평가 요항표 요약
    aee_texts = []
    for a in aee_list:
        ctt = (a.get("aeeWevlMnpntCtt") or "").strip()
        if ctt:
            aee_texts.append(ctt)
    aee_summary = "\n".join(aee_texts)[:2000]

    # 4. 회차별 기일 이력
    rounds = []
    for d in dxdy_list:
        ymd = (d.get("dxdyYmd") or "").strip()
        hm = (d.get("dxdyHm") or "").strip()
        rslt_cd = (d.get("auctnDxdyRsltCd") or "").strip()
        rounds.append({
            "item_uid": item_uid,
            "dxdy_ymd": ymd,
            "dxdy_hm": hm,
            "dxdy_place": (d.get("dxdyPlcNm") or "").strip(),
            "rslt_code": rslt_cd,
            "rslt_name": DXDY_RSLT_MAP.get(rslt_cd, rslt_cd or "예정"),
            "min_bid_amt": d.get("tsLwsDspslPrc") or 0,
            "sale_amt": d.get("dspslAmt") or 0,
        })

    detail_row = {
        "item_uid": item_uid,
        "collected_at": collected_at,
        "case_type": (cs.get("csNm") or "").strip(),
        "receipt_date": (cs.get("csRcptYmd") or "").strip(),
        "commence_date": (cs.get("csCmdcYmd") or "").strip(),
        "claim_amt": cs.get("clmAmt") or 0,
        "spec_written_date": (dxdy.get("gdsSpcfcWrtYmd") or "").strip(),
        "exclusive_area_sqm": excl_sqm,
        "exclusive_area_pyeong": excl_pyeong,
        "land_share_sqm": land_share_sqm,
        "land_share_pyeong": land_share_pyeong,
        "min_bid_per_land_pyeong": min_per_land_pyeong,
        "assumed_rights": (dxdy.get("ndstrcRghCtt") or "").strip(),
        "superficies": (dxdy.get("sprfcExstcDts") or "").strip(),
        "spec_remarks": (dxdy.get("gdsSpcfcRmk") or "").strip(),
        "appraisal_summary": aee_summary,
        "round_count": len(rounds),
        "raw_json": json.dumps(res, ensure_ascii=False),
    }
    return detail_row, rounds


def init_tables(conn: sqlite3.Connection):
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS item_details (
            item_uid TEXT PRIMARY KEY,
            collected_at TEXT NOT NULL,
            case_type TEXT,
            receipt_date TEXT,
            commence_date TEXT,
            claim_amt INTEGER,
            spec_written_date TEXT,
            exclusive_area_sqm REAL,
            exclusive_area_pyeong REAL,
            land_share_sqm REAL,
            land_share_pyeong REAL,
            min_bid_per_land_pyeong INTEGER,
            assumed_rights TEXT,
            superficies TEXT,
            spec_remarks TEXT,
            appraisal_summary TEXT,
            round_count INTEGER,
            raw_json TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS round_history (
            item_uid TEXT NOT NULL,
            dxdy_ymd TEXT NOT NULL,
            dxdy_hm TEXT NOT NULL,
            dxdy_place TEXT,
            rslt_code TEXT,
            rslt_name TEXT,
            min_bid_amt INTEGER,
            sale_amt INTEGER,
            PRIMARY KEY (item_uid, dxdy_ymd, dxdy_hm)
        )
    """)
    conn.commit()


def main():
    parser = argparse.ArgumentParser(description="대법원 경매 물건 상세 정보 수집기")
    parser.add_argument("--sido", default="", help="시도 필터 (예: 서울특별시)")
    parser.add_argument("--usage", default="", help="용도 키워드 쉼표 구분 (예: 아파트,다세대,빌라)")
    parser.add_argument("--limit", type=int, default=100, help="최대 수집 건수 (0이면 전체)")
    parser.add_argument("--refresh", action="store_true", help="이미 수집된 물건도 다시 조회")
    parser.add_argument("--delay", type=float, default=0.12, help="요청 간 대기(초)")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    init_tables(conn)
    cur = conn.cursor()

    where = ["1=1"]
    params = []
    if args.sido:
        where.append("u.sido LIKE ?")
        params.append(f"%{args.sido}%")
    if args.usage:
        kws = [k.strip() for k in args.usage.split(",") if k.strip()]
        if kws:
            where.append("(" + " OR ".join("u.usage LIKE ?" for _ in kws) + ")")
            params.extend(f"%{k}%" for k in kws)
    if not args.refresh:
        where.append("d.item_uid IS NULL")

    sql = f"""
        SELECT u.item_uid, u.court_code, u.case_id, u.item_no, u.min_bid_amt, u.sido, u.sigungu, u.usage, u.case_no
        FROM upcoming_listings u
        LEFT JOIN item_details d ON u.item_uid = d.item_uid
        WHERE {' AND '.join(where)}
        GROUP BY u.item_uid
        ORDER BY u.sale_date ASC
    """
    if args.limit and args.limit > 0:
        sql += f" LIMIT {args.limit}"

    targets = cur.execute(sql, params).fetchall()
    print(f"상세 수집 대상: {len(targets):,}건", flush=True)

    collected_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ok = 0
    empty = 0

    for idx, (item_uid, court_code, case_id, item_no, min_bid_amt, sido, sigungu, usage, case_no) in enumerate(targets, 1):
        try:
            resp = fetch_detail(court_code, case_id, item_no)
            res = resp.get("data", {}).get("dma_result") or {}
            if not res:
                empty += 1
                continue
            detail_row, rounds = parse_detail(item_uid, min_bid_amt or 0, res, collected_at)

            cols = list(detail_row.keys())
            cur.execute(
                f"INSERT OR REPLACE INTO item_details ({','.join(cols)}) VALUES ({','.join(['?']*len(cols))})",
                tuple(detail_row[c] for c in cols),
            )
            if rounds:
                rcols = list(rounds[0].keys())
                cur.executemany(
                    f"INSERT OR REPLACE INTO round_history ({','.join(rcols)}) VALUES ({','.join(['?']*len(rcols))})",
                    [tuple(r[c] for c in rcols) for r in rounds],
                )
            ok += 1
            if idx % 20 == 0 or idx == len(targets):
                conn.commit()
                print(f"  진행 {idx}/{len(targets)} (성공 {ok}, 빈응답 {empty})", flush=True)
        except Exception as e:
            print(f"  [ERR] {item_uid} ({case_no}): {e}", flush=True)
        time.sleep(args.delay)

    conn.commit()
    total_dtl = cur.execute("SELECT COUNT(*) FROM item_details").fetchone()[0]
    total_rnd = cur.execute("SELECT COUNT(*) FROM round_history").fetchone()[0]

    print(f"\n완료! 이번 수집: 성공 {ok}건 / 빈응답 {empty}건 (누적 상세 {total_dtl:,}건, 회차이력 {total_rnd:,}건)")

    # 서울 아파트·빌라 대지지분 평당가 저렴한 상위 5건 미리보기
    print("\n[미리보기] 대지지분 평당 최저가 낮은 순 TOP 5 (대지지분 5평 이상)")
    preview = cur.execute("""
        SELECT u.sido, u.sigungu, u.dong, u.usage, u.case_no, u.sale_date,
               u.yuchal_cnt, u.appraisal_amt, u.min_bid_amt,
               d.exclusive_area_sqm, d.land_share_pyeong, d.min_bid_per_land_pyeong
        FROM upcoming_listings u
        JOIN item_details d ON u.item_uid = d.item_uid
        WHERE d.land_share_pyeong >= 5 AND d.min_bid_per_land_pyeong IS NOT NULL
        ORDER BY d.min_bid_per_land_pyeong ASC
        LIMIT 5
    """).fetchall()
    for p in preview:
        sido, sgg, dong, usg, cno, sdate, yc, appr, mbid, esqm, lpy, per_py = p
        print(f"  - {sido} {sgg} {dong} | {usg} | {cno} (매각일 {sdate}, 유찰 {yc}회) | 최저가 {mbid/1e8:.2f}억 | 대지 {lpy}평 → 평당 {per_py/1e4:,.0f}만원")

    conn.close()


if __name__ == "__main__":
    main()
