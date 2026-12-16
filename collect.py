"""
collect.py - Gimpo airport flight collector
Fetches Korea Airports Corp real-time arrival + departure APIs, keeps Gimpo(GMP) only, saves to DB.
  도착편: /arrival, arrAirportCode == GMP  -> io_type 'I'
  출발편: /depart,  depAirportCode == GMP  -> io_type 'O' (v1.1)
  도착·출발은 따로 받아 따로 저장한다. 한쪽이 실패해도 다른 쪽은 저장된다.
  시간 예산 안에 다 못 받으면 받은 페이지까지만 '부분 저장'한다 (이미 있는 편의 상태만 갱신).
  회차 하나가 실패해도 바로 빨간불(exit 1)로 끝내지 않는다. 한 방향이라도 마지막 '전체 성공'이
  ALERT_AFTER_HOURS보다 오래됐을 때만 exit 1 → GitHub 실패 메일은 오래 막혔을 때만 온다.
Usage:
  py collect.py --inspect   # print Gimpo flights (no save)
  py collect.py             # collect Gimpo flights -> save to DB
"""

import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

from db import get_connection, init_db
from net import Deadline, get_text

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

API_ROOT = "https://apis.data.go.kr/B551178/flight-status/"
BASE_URL = API_ROOT + "arrival"
DEPART_URL = API_ROOT + "depart"     # 'departure'가 아니라 'depart' (0단계에서 확인)
SERVICE_KEY = (os.getenv("KAC_SERVICE_KEY") or "").strip()
KST = timezone(timedelta(hours=9))
TARGET_AIRPORT = "GMP"
GIMPO_ENCODED = "%EA%B9%80%ED%8F%AC"
# 도착·출발 각각 쓸 수 있는 시간(초).
# 12/14 측정: 끊김이 없으면 한 방향 21페이지에 약 80초(페이지당 3.3초). 게이트웨이가 연결의 35~40%를
# 10초쯤 붙잡았다 끊는 날은 끊김 1번에 약 11초씩 늘어서 200초로는 자주 모자랐다(15회 중 10회 실패).
# 330초면 끊김률 40%대까지 버틴다(추정). 2 × 330초 = 11분이라, 날씨·위치·커밋까지 합쳐도
# 한 회차가 14분 안쪽 → 30분 간격 다음 회차와 겹치지 않는다 (겹쳐도 concurrency로 줄을 선다).
ENDPOINT_BUDGET_SEC = 330
# 한 방향의 마지막 '전체 성공'이 이보다 오래되면 exit 1 (= GitHub 실패 메일).
# 그보다 짧은 실패는 collection_log·대시보드에만 남긴다. API가 D-3부터 다시 주므로
# 몇 시간 실패해도 편이 빠지지는 않고, 상태 변화를 잡는 간격만 거칠어진다.
ALERT_AFTER_HOURS = 3


class PartialFetch(Exception):
    """예산 초과·통신 실패로 중간에 멈췄을 때. 그때까지 받은 행을 같이 들고 나온다."""

    def __init__(self, flights, total_count, cause):
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.flights = flights
        self.total_count = total_count
        self.cause = cause


def now_kst():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def fetch_all_arrivals(max_pages=25):
    return fetch_all(BASE_URL, "arrivals", max_pages)


def fetch_all_departures(max_pages=25):
    return fetch_all(DEPART_URL, "departures", max_pages)


def fetch_all(base_url, label, max_pages=25, budget_sec=ENDPOINT_BUDGET_SEC):
    if not SERVICE_KEY:
        raise RuntimeError("KAC_SERVICE_KEY is missing")

    # 도착·출발 각각 budget_sec 안에 끝낸다. 예산이 모자라면 이번 회차 그 방향은 실패로 기록되고,
    # 다음 30분 회차가 다시 받는다 (API가 D-3까지 다시 주므로 빠지지 않음).
    deadline = Deadline(budget_sec)

    flights = []
    total_count = None

    for page in range(1, max_pages + 1):
        url = (
            f"{base_url}?serviceKey={SERVICE_KEY}"
            f"&numOfRows=100&pageNo={page}&airport={GIMPO_ENCODED}"
        )
        # 연결·읽기 타임아웃, 1·5·15초 백오프, 시간 예산은 net.get_text가 처리한다.
        try:
            text = get_text(url, label + " page " + str(page), deadline)
        except Exception as e:
            # 1페이지부터 못 받았으면 그냥 실패. 몇 페이지라도 받았으면 부분 결과로 넘긴다.
            # (페이지는 계획 시각 오름차순: 1페이지=D-3, 마지막=D+6. 앞쪽에 오늘 편이 들어 있다.)
            if flights:
                print("[collect] " + label + ": stopped at page " + str(page) + ", got "
                      + str(len(flights)) + "/" + str(total_count) + " rows")
                raise PartialFetch(flights, total_count, e) from e
            raise

        root = ET.fromstring(text)
        result_code = root.findtext(".//resultCode")
        if result_code and result_code != "00":
            msg = root.findtext(".//resultMsg")
            raise RuntimeError("API error: " + str(result_code) + " / " + str(msg))

        if total_count is None:
            total_count = int(root.findtext(".//totalCount") or 0)

        page_items = root.findall(".//item")
        if not page_items:
            break

        for item in page_items:
            flights.append({
                "fid":       item.findtext("fid"),
                "flightid":  item.findtext("flightid"),
                "airline":   item.findtext("airline"),
                "dep_code":  item.findtext("depAirportCode"),
                # 도착 API는 arrAirportCode, 출발 API는 arrvAirportCode (철자가 다름)
                "arr_code":  item.findtext("arrAirportCode") or item.findtext("arrvAirportCode"),
                "scheduled": item.findtext("scheduledatetime"),
                "estimated": item.findtext("estimateddatetime"),
                "status":    item.findtext("rmkKor"),
                "io":        item.findtext("io"),
                "line":      item.findtext("line"),
                "codeshare": item.findtext("codeshare"),
                "master":    item.findtext("masterflightid"),
            })

        if len(flights) >= total_count:
            break

    print("[collect] " + label + ": fetched " + str(len(flights)) + " rows (total=" + str(total_count) + ")")
    return flights


def dedup_codeshare(flights):
    """같은 fid가 코드셰어로 여러 행(운항사 1 + 판매사 N) 오면 한 행만 남긴다.

    운항편 행(masterflightid가 비었거나 flightid와 같은 행)을 우선한다.
    0단계 확인(12/11): 출발 1,999행 중 고유 fid 1,742개, codeshare=Y 458행.
    """
    picked = {}
    for f in flights:
        key = f["fid"]
        is_operating = not f.get("master") or f.get("master") == f["flightid"]
        if key not in picked or (is_operating and not picked[key][1]):
            picked[key] = (f, is_operating)
    return [f for f, _ in picked.values()]


def filter_gimpo(flights):
    return [f for f in flights if f["arr_code"] == TARGET_AIRPORT]


def filter_gimpo_departures(flights):
    return [f for f in flights if f["dep_code"] == TARGET_AIRPORT]


def inspect():
    print("[inspect] calling API...")
    gmp = filter_gimpo(fetch_all_arrivals())
    print("[inspect] Gimpo arrivals: " + str(len(gmp)))
    for f in gmp[:15]:
        print("  " + str(f["flightid"]) + " " + str(f["airline"]) +
              " " + str(f["dep_code"]) + "->GMP  sched " + str(f["scheduled"]) +
              "  est " + str(f["estimated"]) + "  [" + str(f["status"]) + "]")


def save(flights, io_type="I"):
    """flights를 저장하고 collection_log에 1행 남긴다.

    io_type 'I'(도착)이면 airport 칸에 도착 공항 코드, 'O'(출발)이면 GMP를 넣는다.
    """
    conn = get_connection()
    cur = conn.cursor()
    now = now_kst()
    changed = 0

    for f in flights:
        key = f["fid"]
        cur.execute("SELECT status, estimated_dt FROM flights WHERE flight_key=?", (key,))
        row = cur.fetchone()

        cur.execute("""
            INSERT INTO flights
                (flight_key, flight_id, airline, airport, io_type,
                 scheduled_dt, estimated_dt, status, collected_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(flight_key) DO UPDATE SET
                estimated_dt=excluded.estimated_dt,
                status=excluded.status,
                updated_at=excluded.updated_at
        """, (key, f["flightid"], f["airline"],
              f["arr_code"] if io_type == "I" else TARGET_AIRPORT, io_type,
              f["scheduled"], f["estimated"], f["status"], now, now))

        if row is None or row["status"] != f["status"] or row["estimated_dt"] != f["estimated"]:
            cur.execute("""
                INSERT INTO flight_events (flight_key, status, estimated_dt, collected_at)
                VALUES (?,?,?,?)
            """, (key, f["status"], f["estimated"], now))
            changed += 1

    cur.execute("""
        INSERT INTO collection_log
            (collected_at, airport, rows_fetched, rows_changed, success, error_message, io_type)
        VALUES (?,?,?,?,?,?,?)
    """, (now, TARGET_AIRPORT, len(flights), changed, 1, None, io_type))

    conn.commit()
    conn.close()
    kind = "arrivals" if io_type == "I" else "departures"
    print("[save] done: Gimpo " + kind + " " + str(len(flights)) + " (changed " + str(changed) + ") @ " + now)


def save_partial(flights, io_type, total_count, cause):
    """중간에 멈춘 회차: 받은 편 중 이미 DB에 있는 편의 상태만 갱신한다.

    새 편은 넣지 않는다. 코드셰어 행(같은 fid의 운항사·판매사 행)이 페이지 경계에서 갈리면
    판매사 편명으로 처음 들어가 굳을 수 있어서다 (UPSERT는 편명을 다시 고치지 않음).
    새 편은 대부분 마지막 페이지(D+6)에 있어서 어차피 이번에 못 받은 쪽이고, 다음 전체 성공 회차가 넣는다.
    collection_log에는 success=0(실패로 집계)으로, rows_fetched에 받은 행 수를 남긴다.
    """
    conn = get_connection()
    cur = conn.cursor()
    now = now_kst()
    updated = changed = 0
    for f in flights:
        key = f["fid"]
        row = cur.execute("SELECT status, estimated_dt FROM flights WHERE flight_key=?", (key,)).fetchone()
        if row is None:
            continue
        cur.execute("UPDATE flights SET estimated_dt=?, status=?, updated_at=? WHERE flight_key=?",
                    (f["estimated"], f["status"], now, key))
        updated += 1
        if row["status"] != f["status"] or row["estimated_dt"] != f["estimated"]:
            cur.execute("""
                INSERT INTO flight_events (flight_key, status, estimated_dt, collected_at)
                VALUES (?,?,?,?)
            """, (key, f["status"], f["estimated"], now))
            changed += 1
    msg = f"부분 저장 {len(flights)}/{total_count}행 (기존 편 {updated}개 갱신): {type(cause).__name__}: {cause}"
    cur.execute("""
        INSERT INTO collection_log
            (collected_at, airport, rows_fetched, rows_changed, success, error_message, io_type)
        VALUES (?,?,?,?,?,?,?)
    """, (now, TARGET_AIRPORT, len(flights), changed, 0, msg, io_type))
    conn.commit()
    conn.close()
    print("[save] partial: io=" + io_type + " updated " + str(updated) + " (changed " + str(changed) + ") @ " + now)


def log_failure(error, io_type="I"):
    """수집이 실패했을 때 collection_log에 success=0과 에러 내용을 남긴다.

    실패를 기록하지 않으면 Actions가 빨간불이어도 DB에는 아무 흔적이 없어서,
    brief.py의 '실패' 횟수가 늘 0으로 보인다. 그래서 종료하기 전에 한 줄 남긴다.
    받아온 편이 없으므로 rows_fetched/rows_changed는 NULL로 둔다.
    """
    conn = get_connection()
    conn.execute("""
        INSERT INTO collection_log
            (collected_at, airport, rows_fetched, rows_changed, success, error_message, io_type)
        VALUES (?,?,?,?,?,?,?)
    """, (now_kst(), TARGET_AIRPORT, None, None, 0, f"{type(error).__name__}: {error}", io_type))
    conn.commit()
    conn.close()


def collect_one(io_type):
    """한 방향(도착 'I' / 출발 'O')을 받아 저장한다. 성공하면 True."""
    pick = filter_gimpo if io_type == "I" else (lambda fs: dedup_codeshare(filter_gimpo_departures(fs)))
    try:
        gmp = pick(fetch_all_arrivals() if io_type == "I" else fetch_all_departures())
    except PartialFetch as p:
        save_partial(pick(p.flights), io_type, p.total_count, p.cause)
        print("[collect] " + io_type + " partial: " + str(p))
        return False
    except Exception as e:
        # 재시도 3번 실패, API 에러 코드, 키 누락 등 '받아오기' 단계의 모든 실패.
        log_failure(e, io_type)
        print("[collect] " + io_type + " failed: " + type(e).__name__ + ": " + str(e))
        return False
    save(gmp, io_type)
    return True


def stale_directions(hours=ALERT_AFTER_HOURS):
    """마지막 전체 성공(success=1)이 hours보다 오래된 방향 목록. 성공 기록이 아예 없어도 포함."""
    cutoff = (datetime.now(KST) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    stale = []
    for io in ("I", "O"):
        last = conn.execute(
            "SELECT MAX(collected_at) FROM collection_log WHERE airport = ? AND io_type = ? AND success = 1",
            (TARGET_AIRPORT, io)).fetchone()[0]
        if last is None or last < cutoff:
            stale.append((io, last))
    conn.close()
    return stale


def collect():
    init_db()
    # 도착을 먼저, 출발을 나중에. 서로 독립이라 한쪽이 실패해도 다른 쪽은 저장된다.
    ok_arr = collect_one("I")
    ok_dep = collect_one("O")
    if ok_arr and ok_dep:
        return
    # 이번 회차 실패는 collection_log에 남았다. 빨간불(= GitHub 실패 메일)은 오래 막혔을 때만 켠다.
    stale = stale_directions()
    if stale:
        for io, last in stale:
            print("::error::" + ("도착" if io == "I" else "출발") + " 수집이 " + str(ALERT_AFTER_HOURS)
                  + "시간 넘게 전체 성공 없음 (마지막 성공: " + str(last) + ")")
        sys.exit(1)
    print("::warning::이번 회차 수집 일부 실패 (도착 " + ("성공" if ok_arr else "실패") + ", 출발 "
          + ("성공" if ok_dep else "실패") + "). 최근 " + str(ALERT_AFTER_HOURS)
          + "시간 안에 전체 성공이 있어서 실패 처리(메일)는 하지 않음")


if __name__ == "__main__":
    if "--inspect" in sys.argv:
        inspect()
    else:
        collect()
