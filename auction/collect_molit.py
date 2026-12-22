#!/usr/bin/env python3
"""
국토교통부 실거래가 통합 수집기 (9개 카테고리 · 공공데이터포털 API).

공통 묶음:
- [매매 · 주거]   apt(아파트), rh(연립·다세대), sh(단독·다가구), offi(오피스텔)
- [전월세 · 주거] apt_rent(아파트 전월세), rh_rent(연립·다세대 전월세)
- [매매 · 비주거] nrg(상업·업무용), land(토지), indu(공장·창고)

저장:
- SQLite: auction/data/auction.db (molit_trades 테이블)
- 공개 JSON: auction/public/molit_trades.json (카테고리별 통계 + 최신 실거래 내역)
"""

import argparse
import hashlib
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "auction.db"
ENV_PATH = BASE_DIR / ".env"
PUBLIC_MOLIT_PATH = BASE_DIR / "public" / "molit_trades.json"
BASE = "https://apis.data.go.kr/1613000"

# (endpoint, label, deal_group, sector)
SERVICES = {
    "apt": ("RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev", "아파트 매매", "매매", "주거"),
    "apt_rent": ("RTMSDataSvcAptRent/getRTMSDataSvcAptRent", "아파트 전월세", "전월세", "주거"),
    "rh": ("RTMSDataSvcRHTrade2/getRTMSDataSvcRHTrade2", "연립·다세대 매매", "매매", "주거"),
    "rh_rent": ("RTMSDataSvcRHRent/getRTMSDataSvcRHRent", "연립·다세대 전월세", "전월세", "주거"),
    "sh": ("RTMSDataSvcSHTrade/getRTMSDataSvcSHTrade", "단독·다가구 매매", "매매", "주거"),
    "offi": ("RTMSDataSvcOffiTrade/getRTMSDataSvcOffiTrade", "오피스텔 매매", "매매", "주거"),
    "nrg": ("RTMSDataSvcNrgTrade/getRTMSDataSvcNrgTrade", "상업·업무용 매매", "매매", "비주거"),
    "land": ("RTMSDataSvcLandTrade/getRTMSDataSvcLandTrade", "토지 매매", "매매", "비주거"),
    "indu": ("RTMSDataSvcInduTrade/getRTMSDataSvcInduTrade", "공장·창고 매매", "매매", "비주거"),
}

# 서울 25개구 + 경기 시군구 법정동 코드 (LAWD_CD)
LAWD_CODES = [
    "11110", "11140", "11170", "11200", "11215", "11230", "11260", "11290", "11305", "11320",
    "11350", "11380", "11410", "11440", "11470", "11500", "11530", "11545", "11560", "11590",
    "11620", "11650", "11680", "11710", "11740",
    "41111", "41113", "41115", "41117", "41131", "41133", "41135", "41150", "41171", "41173",
    "41190", "41210", "41220", "41250", "41271", "41273", "41281", "41285", "41287", "41290",
    "41310", "41360", "41370", "41390", "41410", "41430", "41450", "41461", "41463", "41465",
    "41480", "41500", "41550", "41570", "41590", "41610", "41630", "41650", "41670", "41800",
    "41820", "41830",
]

LAWD_NAMES = {
    "11110": "서울 종로구", "11140": "서울 중구", "11170": "서울 용산구", "11200": "서울 성동구",
    "11215": "서울 광진구", "11230": "서울 동대문구", "11260": "서울 중랑구", "11290": "서울 성북구",
    "11305": "서울 강북구", "11320": "서울 도봉구", "11350": "서울 노원구", "11380": "서울 은평구",
    "11410": "서울 서대문구", "11440": "서울 마포구", "11470": "서울 양천구", "11500": "서울 강서구",
    "11530": "서울 구로구", "11545": "서울 금천구", "11560": "서울 영등포구", "11590": "서울 동작구",
    "11620": "서울 관악구", "11650": "서울 서초구", "11680": "서울 강남구", "11710": "서울 송파구",
    "11740": "서울 강동구",
    "41111": "경기 수원 장안구", "41113": "경기 수원 권선구", "41115": "경기 수원 팔달구", "41117": "경기 수원 영통구",
    "41131": "경기 성남 수정구", "41133": "경기 성남 중원구", "41135": "경기 성남 분당구",
    "41150": "경기 의정부시", "41171": "경기 안양 만안구", "41173": "경기 안양 동안구",
    "41190": "경기 부천시", "41210": "경기 광명시", "41220": "경기 평택시", "41250": "경기 동두천시",
    "41271": "경기 안산 상록구", "41273": "경기 안산 단원구", "41281": "경기 고양 덕양구",
    "41285": "경기 고양 일산동구", "41287": "경기 고양 일산서구", "41290": "경기 과천시",
    "41310": "경기 구리시", "41360": "경기 남양주시", "41370": "경기 오산시", "41390": "경기 시흥시",
    "41410": "경기 군포시", "41430": "경기 의왕시", "41450": "경기 하남시", "41461": "경기 용인 처인구",
    "41463": "경기 용인 기흥구", "41465": "경기 용인 수지구", "41480": "경기 파주시", "41500": "경기 이천시",
    "41550": "경기 안성시", "41570": "경기 김포시", "41590": "경기 화성시", "41610": "경기 광주시",
    "41630": "경기 양주시", "41650": "경기 포천시", "41670": "경기 여주시", "41800": "경기 연천군",
    "41820": "경기 가평군", "41830": "경기 양평군",
}


def load_key() -> str:
    if not ENV_PATH.exists():
        raise SystemExit("auction/.env 파일이 없습니다.")
    m = re.search(r"^MOLIT_API_KEY=(.*)$", ENV_PATH.read_text(encoding="utf-8"), re.M)
    key = (m.group(1).strip() if m else "")
    if not key or "여기에" in key:
        raise SystemExit("auction/.env 에 MOLIT_API_KEY 를 입력해 주세요.")
    return key


def months_back(n: int) -> list:
    today = date.today()
    out = []
    y, m = today.year, today.month
    for _ in range(n):
        out.append(f"{y}{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    return out


def fetch_xml(service_key: str, svc: str, lawd: str, ymd: str, retries: int = 2) -> Optional[str]:
    url = f"{BASE}/{svc}"
    q = urllib.parse.urlencode({
        "serviceKey": service_key, "LAWD_CD": lawd, "DEAL_YMD": ymd,
        "pageNo": "1", "numOfRows": "1000",
    })
    last = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(f"{url}?{q}", timeout=20) as r:
                return r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code == 403:
                return None  # 승인 전 키 → 건너뜀
            last = e
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.8 * attempt)
    raise RuntimeError(f"MOLIT fetch failed {svc} {lawd} {ymd}: {last}")


def to_int(s, default=0):
    try:
        return int(str(s).replace(",", "").strip())
    except (ValueError, TypeError):
        return default


def to_float(s, default=None):
    try:
        return float(str(s).replace(",", "").strip())
    except (ValueError, TypeError):
        return default


def parse_items(xml_text: str, key: str, lawd: str) -> list:
    root = ET.fromstring(xml_text)
    code = (root.findtext(".//resultCode") or "").strip()
    if code not in ("000", "00", ""):
        return []
    is_rent = key.endswith("_rent")
    rows = []
    for it in root.iter("item"):
        d = {c.tag: (c.text or "").strip() for c in it}
        name = (
            d.get("aptNm")
            or d.get("offiNm")
            or d.get("mhouseNm")
            or d.get("buildingUse")
            or d.get("buildingType")
            or d.get("jimok")
            or d.get("houseType")
            or ""
        )
        area = (
            to_float(d.get("excluUseAr"))
            or to_float(d.get("buildingAr"))
            or to_float(d.get("totalFloorAr"))
            or to_float(d.get("dealArea"))
            or to_float(d.get("plottageAr"))
        )
        if is_rent:
            amt = to_int(d.get("deposit"), 0)
            monthly = to_int(d.get("monthlyRent"), 0)
            sub_info = "월세" if monthly > 0 else "전세"
        else:
            amt = to_int(d.get("dealAmount"), 0)
            monthly = 0
            sub_info = d.get("landUse") or d.get("buildingType") or ""

        sgg_cd = d.get("sggCd") or lawd
        sgg_nm = d.get("sggNm") or LAWD_NAMES.get(sgg_cd, "")
        rows.append({
            "service": key,
            "sgg_cd": sgg_cd,
            "sgg_nm": sgg_nm,
            "umd_nm": d.get("umdNm", ""),
            "name": name,
            "area_sqm": area,
            "floor": to_int(d.get("floor"), 0),
            "build_year": to_int(d.get("buildYear"), 0),
            "deal_ymd": f"{d.get('dealYear','')}{int(d.get('dealMonth') or 0):02d}",
            "deal_day": to_int(d.get("dealDay"), 0),
            "deal_amt_manwon": amt,
            "monthly_rent_manwon": monthly,
            "sub_info": sub_info,
            "cancel_yn": "Y" if (d.get("cdealType") or "").strip() == "O" else "N",
        })
    return rows


def ensure_table(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS molit_trades (
            trade_uid TEXT PRIMARY KEY,
            service TEXT, sgg_cd TEXT, sgg_nm TEXT, umd_nm TEXT, name TEXT,
            area_sqm REAL, floor INTEGER, build_year INTEGER,
            deal_ymd TEXT, deal_day INTEGER, deal_amt_manwon INTEGER,
            cancel_yn TEXT, collected_at TEXT,
            monthly_rent_manwon INTEGER DEFAULT 0,
            sub_info TEXT DEFAULT ''
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(molit_trades)")}
    if "monthly_rent_manwon" not in cols:
        conn.execute("ALTER TABLE molit_trades ADD COLUMN monthly_rent_manwon INTEGER DEFAULT 0")
    if "sub_info" not in cols:
        conn.execute("ALTER TABLE molit_trades ADD COLUMN sub_info TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_molit_umd ON molit_trades(umd_nm, service)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_molit_svc_ymd ON molit_trades(service, deal_ymd DESC, deal_day DESC)")
    conn.commit()


def trade_uid(r: dict) -> str:
    raw = "|".join(str(r[k]) for k in (
        "service", "sgg_cd", "deal_ymd", "deal_day", "umd_nm",
        "name", "area_sqm", "floor", "deal_amt_manwon", "monthly_rent_manwon"
    ))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def export_public_molit(conn: sqlite3.Connection, blocked_keys: set):
    counts = dict(conn.execute("SELECT service, COUNT(*) FROM molit_trades WHERE cancel_yn='N' GROUP BY service").fetchall())
    PUBLIC_MOLIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    categories = []
    for svc_key, (_, label, deal_group, sector) in SERVICES.items():
        cnt = int(counts.get(svc_key, 0))
        status = "pending" if (svc_key in blocked_keys and cnt == 0) else "ok"
        fname = f"molit_{svc_key}.json"
        categories.append({
            "key": svc_key,
            "label": label,
            "deal_group": deal_group,
            "sector": sector,
            "count": cnt,
            "status": status,
            "file": fname,
        })
        rows = conn.execute("""
            SELECT deal_ymd, deal_day, sgg_cd, sgg_nm, umd_nm, name,
                   area_sqm, floor, build_year, deal_amt_manwon, monthly_rent_manwon, sub_info
            FROM molit_trades
            WHERE service = ? AND cancel_yn = 'N'
            ORDER BY deal_ymd DESC, deal_day DESC
        """, (svc_key,)).fetchall()
        # 경량 배열 포맷: [date, sgg, umd, name, area, floor, year, amt, rent, sub]
        compact = [
            [
                f"{(r[0] or '')[:4]}-{(r[0] or '')[4:6]}-{int(r[1] or 0):02d}" if r[0] else "",
                r[3] or LAWD_NAMES.get(r[2] or "", ""),
                r[4] or "",
                r[5] or "",
                round(r[6], 1) if r[6] else None,
                r[7] or 0,
                r[8] or 0,
                r[9] or 0,
                r[10] or 0,
                r[11] or "",
            ]
            for r in rows
        ]
        (PUBLIC_MOLIT_PATH.parent / fname).write_text(
            json.dumps(compact, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total_count": sum(counts.values()),
        "categories": categories,
    }
    PUBLIC_MOLIT_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"공개 실거래 인덱스 + 카테고리별 JSON 저장 완료 → {PUBLIC_MOLIT_PATH.parent} (총 {payload['total_count']:,}건)", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("months", nargs="?", type=int, default=3, help="수집할 최근 개월 수 (기본 3)")
    ap.add_argument("--services", default="", help="쉼표로 구분한 서비스 키만 수집 (비우면 전체)")
    ap.add_argument("--export-only", action="store_true", help="수집 없이 공개 JSON만 재생성")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH)
    ensure_table(conn)
    blocked = set()

    if not args.export_only:
        key = load_key()
        collected = time.strftime("%Y-%m-%d %H:%M:%S")
        ymds = months_back(args.months)
        target_keys = [s.strip() for s in args.services.split(",") if s.strip()] if args.services else list(SERVICES.keys())
        total_new = 0

        for svc_key in target_keys:
            if svc_key not in SERVICES:
                continue
            svc_path, label, _, _ = SERVICES[svc_key]
            svc_new = 0
            is_blocked = False
            for lawd in LAWD_CODES:
                if is_blocked:
                    break
                for ymd in ymds:
                    xml_text = fetch_xml(key, svc_path, lawd, ymd)
                    if xml_text is None:
                        is_blocked = True
                        blocked.add(svc_key)
                        break
                    rows = parse_items(xml_text, svc_key, lawd)
                    for r in rows:
                        r["trade_uid"] = trade_uid(r)
                        cur = conn.execute("""
                            INSERT OR IGNORE INTO molit_trades
                            (trade_uid, service, sgg_cd, sgg_nm, umd_nm, name, area_sqm, floor, build_year,
                             deal_ymd, deal_day, deal_amt_manwon, monthly_rent_manwon, sub_info, cancel_yn, collected_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """, (
                            r["trade_uid"], r["service"], r["sgg_cd"], r["sgg_nm"], r["umd_nm"], r["name"],
                            r["area_sqm"], r["floor"], r["build_year"], r["deal_ymd"], r["deal_day"],
                            r["deal_amt_manwon"], r["monthly_rent_manwon"], r["sub_info"], r["cancel_yn"], collected,
                        ))
                        svc_new += cur.rowcount
                    time.sleep(0.03)
                conn.commit()
            total_new += svc_new
            status_txt = " (미승인 403 → 건너뜀)" if is_blocked else ""
            print(f"[{label}] 신규 실거래 {svc_new:,}건{status_txt}", flush=True)

    # DB에 0건인 rh는 pending으로 표시
    if conn.execute("SELECT COUNT(*) FROM molit_trades WHERE service='rh'").fetchone()[0] == 0:
        blocked.add("rh")
    export_public_molit(conn, blocked)
    conn.close()


if __name__ == "__main__":
    main()
