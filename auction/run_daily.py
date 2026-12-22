#!/usr/bin/env python3
"""
매일 아침 실행용: 서울·경기 경매 수집 → 상세(신규분) 수집 → 홈페이지용 JSON 생성.

- 1) collect_results.py  : 최근 7일 매각결과(낙찰·유찰·유찰횟수)
- 2) collect_upcoming.py : 매각 예정 물건 전체
- 3) collect_details.py  : 신규 예정 물건 상세 (이미 수집된 건은 건너뜀)
- 4) 공개용 JSON 생성    : auction/public/auction_upcoming.json, auction_results.json
     (명세서 비고·감정평가 요항 등 원문 상세는 제외하고 목록/요약 항목만 공개)
- 로그: auction/data/logs/daily_YYYYMMDD.log
"""

import datetime as dt
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PUBLIC_DIR = BASE_DIR / "public"
LOG_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "auction.db"
PY = sys.executable


def run_step(name: str, script: str, args: list[str], log):
    cmd = [PY, str(BASE_DIR / script), *args]
    log.write(f"\n[{dt.datetime.now():%H:%M:%S}] START {name}: {' '.join(cmd)}\n")
    log.flush()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    log.write(proc.stdout)
    if proc.stderr:
        log.write("[stderr]\n" + proc.stderr)
    log.write(f"[{dt.datetime.now():%H:%M:%S}] END {name} (exit={proc.returncode})\n")
    log.flush()
    if proc.returncode != 0:
        raise RuntimeError(f"{name} failed with exit code {proc.returncode}")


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


def anonymize_text(text: str) -> str:
    """공개 JSON에 실명(예: '홍길동 지분 4분의 2')이 섞이지 않도록 무기명 처리."""
    if not text:
        return ""
    # '한글2~4자 지분' 패턴 무기명 처리
    cleaned = re.sub(r"([가-힣]{2,4})\s*(지분|소유|명의)", r"[무기명] \2", text)
    # 주민번호·전화번호 패턴 제거
    cleaned = re.sub(r"\d{6}-[1-4]\d{6}", "[비공개]", cleaned)
    cleaned = re.sub(r"01[016789]-?\d{3,4}-?\d{4}", "[비공개]", cleaned)
    return cleaned


def export_public_json(log):
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    upcoming = []
    for r in cur.execute("""
        SELECT u.item_uid, u.case_no, u.court_name, u.dept_name, u.sale_date,
               u.yuchal_cnt, u.appraisal_amt, u.min_bid_amt, u.min_bid_rate_pct,
               u.sido, u.sigungu, u.dong, u.address, u.building_name, u.usage,
               u.area_detail, u.remarks, u.interest_cnt, u.sub_items_cnt,
               d.item_uid AS has_detail,
               d.exclusive_area_sqm, d.exclusive_area_pyeong,
               d.land_share_sqm, d.land_share_pyeong, d.min_bid_per_land_pyeong,
               d.claim_amt, d.case_type, d.receipt_date, d.commence_date,
               d.assumed_rights, d.superficies, d.spec_remarks
        FROM upcoming_listings u
        LEFT JOIN item_details d ON u.item_uid = d.item_uid
        GROUP BY u.item_uid
        ORDER BY u.sale_date, u.sido, u.sigungu
    """):
        row = dict(r)
        tags = extract_risk_tags(
            row.get("remarks") or "",
            row.get("area_detail") or "",
            row.get("spec_remarks") or "",
            assumed_rights=row.get("assumed_rights") or "",
            superficies=row.get("superficies") or "",
        )
        # 원문 비고·권리 텍스트는 개인정보 보호를 위해 공개 JSON에서 제외하고 위험 태그만 노출
        row.pop("remarks", None)
        row.pop("assumed_rights", None)
        row.pop("superficies", None)
        row.pop("spec_remarks", None)
        row["detail_checked"] = bool(row.pop("has_detail", None))
        row["risk_tags"] = tags
        row["is_clean"] = len(tags) == 0
        row["area_detail"] = anonymize_text(row.get("area_detail") or "")
        upcoming.append(row)

    results = [dict(r) for r in cur.execute("""
        SELECT round_uid, item_uid, court_name, case_no, item_no, sale_date,
               status_name, yuchal_cnt, mae_giil_cnt, appraisal_amt, min_bid_amt,
               min_bid_rate_pct, winning_bid_amt, winning_rate_pct,
               sido, sigungu, dong, address, usage, collected_at
        FROM sale_results
        ORDER BY sale_date DESC, sido, sigungu
    """)]

    onbid_upcoming = []
    onbid_results = []
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "onbid_upcoming" in tables:
        onbid_upcoming = [dict(r) for r in cur.execute("""
            SELECT onbid_uid, mng_no, sido, sigungu, dong, title, category,
                   disposal_method, property_type, org_name, status_name,
                   yuchal_cnt, appraisal_amt, min_bid_amt, min_bid_rate_pct,
                   land_sqm, bld_sqm, bid_start, bid_end, open_dt
            FROM onbid_upcoming
            ORDER BY open_dt, sido, sigungu
        """)]
    if "onbid_results" in tables:
        onbid_results = [dict(r) for r in cur.execute("""
            SELECT result_uid, mng_no, sido, sigungu, dong, title, category,
                   status_name, round_no, yuchal_cnt, appraisal_amt, min_bid_amt,
                   winning_bid_amt, winning_rate_pct, open_dt
            FROM onbid_results
            ORDER BY open_dt DESC, sido, sigungu
        """)]

    generated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta = {"generated_at": generated_at, "source": "courtauction.go.kr + onbid.co.kr"}

    (PUBLIC_DIR / "auction_upcoming.json").write_text(
        json.dumps({**meta, "count": len(upcoming), "items": upcoming}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (PUBLIC_DIR / "auction_results.json").write_text(
        json.dumps({**meta, "count": len(results), "items": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (PUBLIC_DIR / "onbid_upcoming.json").write_text(
        json.dumps({**meta, "count": len(onbid_upcoming), "items": onbid_upcoming}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (PUBLIC_DIR / "onbid_results.json").write_text(
        json.dumps({**meta, "count": len(onbid_results), "items": onbid_results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    conn.close()
    log.write(
        f"[{dt.datetime.now():%H:%M:%S}] 공개 JSON 생성: "
        f"경매예정 {len(upcoming)}건, 경매결과 {len(results)}건, "
        f"공매예정 {len(onbid_upcoming)}건, 공매결과 {len(onbid_results)}건\n"
    )


def main():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d")
    log_path = LOG_DIR / f"daily_{stamp}.log"

    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n===== 실행 시작 {dt.datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
        try:
            run_step("법원경매 매각결과 수집", "collect_results.py", [], log)
            run_step("법원경매 매각예정 수집", "collect_upcoming.py", [], log)
            run_step("법원경매 상세 수집(서울 신규)", "collect_details.py", ["--sido", "11", "--limit", "0"], log)
            run_step("온비드 공매 수집", "collect_onbid.py", [], log)
            try:
                # 국토부 실거래가 최근 3개월 증분 (실패해도 경매 수집은 계속)
                run_step("국토부 실거래 수집(최근 3개월)", "collect_molit.py", ["3"], log)
            except Exception as e:
                log.write(f"[경고] 국토부 실거래 수집 실패, 시세 없이 진행: {e}\n")
            export_public_json(log)
            run_step("시장 패턴 분석", "analyze.py", [], log)
            if "--push" in sys.argv:
                repo = BASE_DIR.parent
                log.write(f"\n[{dt.datetime.now():%H:%M:%S}] START 공개 JSON 자동 배포(git push)\n")
                subprocess.run(["git", "-C", str(repo), "add", "auction/public"], check=True)
                diff = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"])
                if diff.returncode != 0:
                    msg = f"chore(auction): daily auto-update {dt.date.today():%Y-%m-%d}"
                    subprocess.run(
                        ["git", "-C", str(repo), "-c", "user.name=pushmyself0", "-c", "user.email=strikerkid111@gmail.com", "commit", "-m", msg],
                        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    )
                    p = subprocess.run(
                        ["git", "-C", str(repo), "push", "origin", "main"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                    )
                    log.write(p.stdout + p.stderr)
                    log.write(f"[{dt.datetime.now():%H:%M:%S}] END 자동 배포 (exit={p.returncode})\n")
                else:
                    log.write("[정보] 공개 JSON 변경사항 없음 — 푸시 생략\n")
            log.write(f"===== 정상 종료 {dt.datetime.now():%H:%M:%S} =====\n")
        except Exception as e:
            log.write(f"===== 실패: {e} =====\n")
            sys.exit(1)


if __name__ == "__main__":
    main()
