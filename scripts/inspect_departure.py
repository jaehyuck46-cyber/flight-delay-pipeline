"""
scripts/inspect_departure.py — 출발편 엔드포인트 시험 호출 (읽기 전용, DB에 쓰지 않음)

v1.1 출발편 수집을 붙이기 전에 세 가지를 숫자로 확인한다.
  1. 지금 KAC_SERVICE_KEY로 출발 엔드포인트가 열리는지 (HTTP 상태, resultCode)
  2. 응답 item에 어떤 필드가 오는지 (출발 공항 코드 필드 이름 등)
  3. 출발편 fid가 도착편 fid와 겹치는지 (도착 API 호출 결과 + DB의 flights.flight_key)

도착 쪽은 collect.py의 fetch_all_arrivals()를 그대로 써서, 실제 수집과 같은 조건으로 비교한다.
로그에는 키가 나오지 않게, 출력하는 모든 문자열에서 키를 지운다.

사용법:
  py scripts/inspect_departure.py                    # 경로 depart (공항 필터 2가지 비교)
  py scripts/inspect_departure.py --path arrival     # 경로 이름만 바꿔 시험
"""

import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import collect  # noqa: E402  (도착편 호출은 collect.py와 같은 코드로)

BASE = "https://apis.data.go.kr/B551178/flight-status/"
KEY = collect.SERVICE_KEY
SAMPLE_FIELDS = ["fid", "flightid", "airline", "depAirportCode", "arrAirportCode",
                 "arrvAirportCode", "scheduledatetime", "estimateddatetime", "rmkKor",
                 "io", "line", "codeshare", "masterflightid"]
DIST_FIELDS = ("depAirportCode", "arrAirportCode", "arrvAirportCode", "airportCode",
               "io", "line", "codeshare")
# 서버 쪽 공항 필터 후보. 첫 번째는 도착 수집과 같은 방식(airport=김포).
QUERY_VARIANTS = [("airport=김포", f"&airport={collect.GIMPO_ENCODED}"),
                  ("airport_code=GMP", "&airport_code=GMP")]


def safe(text):
    """출력 전에 서비스 키(원문·URL 인코딩 둘 다)를 지운다."""
    text = str(text)
    if KEY:
        text = text.replace(KEY, "***").replace(urllib.parse.quote(KEY, safe=""), "***")
    return text


def say(text=""):
    print(safe(text))


def fetch_page(path, page, query):
    url = f"{BASE}{path}?serviceKey={KEY}&numOfRows=100&pageNo={page}{query}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    # collect.py와 같은 규칙: 통신 에러(SSL EOF 포함)는 3·6초 쉬고 최대 3번
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as e:
            say(f"[retry] page {page} attempt {attempt}: {e}")
            if attempt == 3:
                raise
            time.sleep(attempt * 3)


def probe_total(path, query):
    """1페이지만 읽어 totalCount를 본다 (서버 필터가 먹히는지 비교용)."""
    status, text = fetch_page(path, 1, query)
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return status, None, None
    return status, root.findtext(".//resultCode"), root.findtext(".//totalCount")


def fetch_departures(path, query, max_pages=25):
    items, total = [], None
    for page in range(1, max_pages + 1):
        status, text = fetch_page(path, page, query)
        if page == 1:
            say(f"[dep] HTTP {status}")
        if status != 200:
            say(f"[dep] 200이 아닌 응답 본문 (앞 300자): {text[:300]!r}")
            return None
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            say(f"[dep] XML이 아닌 응답 (앞 200자): {text[:200]!r}")
            return None
        code, msg = root.findtext(".//resultCode"), root.findtext(".//resultMsg")
        if page == 1:
            say(f"[dep] resultCode={code} resultMsg={msg}")
        if code != "00":
            if code is None:
                say(f"[dep] resultCode가 없는 응답 (앞 300자): {text[:300]!r}")
            return None
        if total is None:
            total = int(root.findtext(".//totalCount") or 0)
            say(f"[dep] totalCount={total}")
        page_items = root.findall(".//item")
        if not page_items:
            break
        for it in page_items:
            items.append({child.tag: (child.text or "") for child in it})
        if len(items) >= total:
            break
    return items


def db_arrival_fids():
    db = ROOT / "data" / "flights.db"
    if not db.exists():
        return set()
    conn = sqlite3.connect(db)
    fids = {r[0] for r in conn.execute("SELECT flight_key FROM flights")}
    conn.close()
    return fids


def main():
    path = "depart"
    if "--path" in sys.argv:
        path = sys.argv[sys.argv.index("--path") + 1]
    if not KEY:
        say("[dep] KAC_SERVICE_KEY가 없어서 호출하지 않음")
        sys.exit(1)

    say(f"[dep] 호출 경로: /{path}")
    best = None
    for label, query in QUERY_VARIANTS:
        status, code, total = probe_total(path, query)
        say(f"[probe] {label}: HTTP {status}, resultCode={code}, totalCount={total}")
        if code == "00" and total and (best is None or int(total) < best[2]):
            best = (label, query, int(total))
    if best is None:
        best = (QUERY_VARIANTS[0][0], QUERY_VARIANTS[0][1], None)
    say(f"[dep] 전체 수집에 쓸 조건: {best[0]}")
    deps = fetch_departures(path, best[1])
    if deps is None:
        say("[dep] 출발 엔드포인트를 읽지 못함. 위 HTTP 상태·resultCode를 확인")
        sys.exit(1)

    fields = sorted({k for d in deps for k in d})
    say(f"[dep] 받은 item {len(deps)}개, 필드 {len(fields)}개: {', '.join(fields)}")

    for name in DIST_FIELDS:
        if name in fields:
            counts = {}
            for d in deps:
                counts[d.get(name, "")] = counts.get(d.get(name, ""), 0) + 1
            top = sorted(counts.items(), key=lambda x: -x[1])[:6]
            say(f"[dep] {name} 값 분포(상위 6): {top}")

    gmp = [d for d in deps if d.get("depAirportCode") == collect.TARGET_AIRPORT]
    say(f"[dep] depAirportCode == GMP: {len(gmp)}편")

    say("[dep] 표본 5행:")
    for d in (gmp or deps)[:5]:
        say("  " + " | ".join(f"{f}={d.get(f, '-')}" for f in SAMPLE_FIELDS if f in d))

    dep_fids = {d["fid"] for d in deps if d.get("fid")}
    if dep_fids:
        say(f"[dep] 출발 fid {len(dep_fids)}개, 범위 {min(dep_fids)} ~ {max(dep_fids)}")
    else:
        say("[dep] 응답에 fid 필드가 없음 → 출발편 키 설계를 따로 정해야 함")

    # 도착편: collect.py와 같은 함수로 호출. 실패해도 출발 확인 결과는 남긴다.
    try:
        arrivals = collect.fetch_all_arrivals()
        arr_fids = {a["fid"] for a in arrivals if a.get("fid")}
        both = dep_fids & arr_fids
        say(f"[cmp] 지금 도착 API fid {len(arr_fids)}개와 겹치는 출발 fid: {len(both)}개")
        for f in sorted(both)[:5]:
            say(f"  겹침 예: {f}")
    except Exception as e:  # noqa: BLE001
        say(f"[cmp] 도착 API 호출 실패: {type(e).__name__}: {e}")

    db_fids = db_arrival_fids()
    both_db = dep_fids & db_fids
    say(f"[cmp] DB flights.flight_key {len(db_fids)}개와 겹치는 출발 fid: {len(both_db)}개")


if __name__ == "__main__":
    main()
