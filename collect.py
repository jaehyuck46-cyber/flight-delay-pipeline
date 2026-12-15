"""
collect.py - Gimpo airport flight collector
Fetches Korea Airports Corp real-time arrival + departure APIs, keeps Gimpo(GMP) only, saves to DB.
  도착편: /arrival, arrAirportCode == GMP  -> io_type 'I'
  출발편: /depart,  depAirportCode == GMP  -> io_type 'O' (v1.1)
  도착·출발은 따로 받아 따로 저장한다. 한쪽이 실패해도 다른 쪽은 저장된다.
Usage:
  py collect.py --inspect   # print Gimpo flights (no save)
  py collect.py             # collect Gimpo flights -> save to DB
"""

import http.client
import math
import os
import random
import sys
import time
import urllib.error
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timezone, timedelta

from db import get_connection, init_db
from net import ATTEMPT_MAX_SEC, JITTER, Deadline, get_text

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
PAGE_ROWS = 100                      # 한 페이지에 받는 행 수
# 도착·출발 각각 쓸 수 있는 시간(초). 평소 한 방향(21페이지)은 1~3분.
# 마지막 40초(ATTEMPT_MAX_SEC)는 새 호출을 시작하지 않는 예비 시간이라 실제로 쓰는 건 200초다.
# 2 × 240초 = 8분. 날씨·항공기위치·커밋까지 합쳐도 다음 30분 회차와 겹치지 않는다.
ENDPOINT_BUDGET_SEC = 240
# 페이지가 '연속으로' 실패할 때 쉬는 시간(초). 한 번 성공하면 처음(2초)으로 돌아간다.
# 한 페이지만 끊긴 거면 2초만 쉬고 넘어가고, 서버가 통째로 죽은 거면 점점 길게 기다린다.
PAGE_BACKOFF_SEC = (2, 5, 15, 45)


class PartialFetch(Exception):
    """일부 페이지를 끝내 못 받았을 때. 받은 만큼은 flights에 담아 넘긴다."""

    def __init__(self, message, flights):
        super().__init__(message)
        self.flights = flights


def now_kst():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def fetch_all_arrivals(max_pages=25):
    return fetch_all(BASE_URL, "arrivals", max_pages)


def fetch_all_departures(max_pages=25):
    return fetch_all(DEPART_URL, "departures", max_pages)


def parse_page(text):
    """응답 XML 한 페이지 -> (전체 행 수, 항공편 목록)."""
    root = ET.fromstring(text)
    result_code = root.findtext(".//resultCode")
    if result_code and result_code != "00":
        msg = root.findtext(".//resultMsg")
        raise RuntimeError("API error: " + str(result_code) + " / " + str(msg))

    flights = []
    for item in root.findall(".//item"):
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
    return int(root.findtext(".//totalCount") or 0), flights


def fetch_all(base_url, label, max_pages=25, budget_sec=ENDPOINT_BUDGET_SEC):
    """모든 페이지를 받아 항공편 목록을 돌려준다.

    서버가 요청을 가끔 끊어서(RemoteDisconnected), 실패한 페이지는 줄 맨 뒤로 보내고
    다음 페이지부터 받는다. 한 페이지 때문에 나머지를 버리지 않으려는 것.
    시간 안에 다 못 받으면 PartialFetch로 '받은 만큼'을 넘기고,
    한 페이지도 못 받았으면 마지막 에러를 그대로 던진다.
    """
    if not SERVICE_KEY:
        raise RuntimeError("KAC_SERVICE_KEY is missing")

    deadline = Deadline(budget_sec)
    todo = deque([1])        # 받아야 할 페이지 번호 줄. 1페이지를 받아야 전체 페이지 수를 안다.
    pages = {}               # 페이지 번호 -> 항공편 목록
    total_count = None
    streak = 0               # 연속 실패 횟수
    last_error = None

    while todo:
        if deadline.left() < ATTEMPT_MAX_SEC:
            last_error = last_error or TimeoutError("시간 예산을 다 씀")
            print("[collect] " + label + ": 시간 예산 부족으로 중단")
            break

        page = todo.popleft()
        url = (
            f"{base_url}?serviceKey={SERVICE_KEY}"
            f"&numOfRows={PAGE_ROWS}&pageNo={page}&airport={GIMPO_ENCODED}"
        )
        try:
            # 여기선 한 번만 시도한다. 재시도는 아래에서 '줄 맨 뒤로 보내기'로 한다.
            text = get_text(url, label + " page " + str(page), deadline, max_attempts=1)
            total, pages[page] = parse_page(text)
        except urllib.error.HTTPError as e:
            last_error = e
            if e.code < 500 and e.code != 429:
                break                            # 키 오류 등: 다시 해도 같다
        except RuntimeError as e:
            last_error = e
            break                                # API가 에러 코드를 준 경우(한도 초과 등)
        except (OSError, http.client.HTTPException, ET.ParseError) as e:
            last_error = e                       # 끊김·타임아웃·깨진 응답: 나중에 다시
        else:
            streak = 0
            if total_count is None:
                total_count = total
                n_pages = math.ceil(total / PAGE_ROWS)
                if n_pages > max_pages:
                    print("[collect] " + label + ": 전체 " + str(n_pages) + "쪽 중 "
                          + str(max_pages) + "쪽까지만 받음")
                todo.extend(range(2, min(n_pages, max_pages) + 1))
            continue

        todo.append(page)
        streak += 1
        if streak > len(PAGE_BACKOFF_SEC):
            print("[collect] " + label + ": " + str(streak) + "번 연속 실패, 서버 장애로 보고 중단")
            break
        wait = PAGE_BACKOFF_SEC[streak - 1] * random.uniform(1 - JITTER, 1 + JITTER)
        # 남은 시간이 적으면 덜 쉬어서, 한 번이라도 더 시도할 시간을 남긴다.
        time.sleep(max(0, min(wait, (deadline.left() - ATTEMPT_MAX_SEC) / 2)))

    if not pages:
        raise last_error

    # 나중에 다시 받은 페이지도 원래 순서대로 붙인다 (같은 fid가 여러 행이면 첫 행이 저장되므로).
    flights = [f for page in sorted(pages) for f in pages[page]]
    n_pages = min(math.ceil(total_count / PAGE_ROWS), max_pages)
    missing = [p for p in range(1, n_pages + 1) if p not in pages]
    print("[collect] " + label + ": fetched " + str(len(flights)) + " rows (total="
          + str(total_count) + ", pages " + str(len(pages)) + "/" + str(max(n_pages, 1)) + ")")
    if missing:
        raise PartialFetch(
            "부분 저장 " + str(len(pages)) + "/" + str(n_pages) + "쪽, 못 받은 쪽 " + str(missing)
            + " (" + type(last_error).__name__ + ": " + str(last_error) + ")", flights)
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


def save(flights, io_type="I", partial=None):
    """flights를 저장하고 collection_log에 1행 남긴다.

    io_type 'I'(도착)이면 airport 칸에 도착 공항 코드, 'O'(출발)이면 GMP를 넣는다.

    partial: 일부 페이지를 못 받았으면 그 설명(PartialFetch). 이때는
      - 이미 DB에 있는 편만 갱신한다. 새 편은 코드셰어 중 운항사 행이 못 받은 페이지에 있을 수 있어,
        지금 넣으면 판매사 편명으로 굳는다(편명·항공사는 첫 저장 때만 들어감). 다음 완전한 회차가 넣는다.
      - collection_log에는 success=0으로 남긴다. 다 받은 게 아니므로 성공으로 세지 않는다.
    """
    conn = get_connection()
    cur = conn.cursor()
    now = now_kst()
    changed = 0
    saved = 0

    for f in flights:
        key = f["fid"]
        cur.execute("SELECT status, estimated_dt FROM flights WHERE flight_key=?", (key,))
        row = cur.fetchone()
        if partial and row is None:
            continue
        saved += 1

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
    """, (now, TARGET_AIRPORT, saved, changed, 0 if partial else 1,
          str(partial) if partial else None, io_type))

    conn.commit()
    conn.close()
    kind = "arrivals" if io_type == "I" else "departures"
    print("[save] " + ("partial" if partial else "done") + ": Gimpo " + kind + " " + str(saved) + " (changed " + str(changed) + ") @ " + now)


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
    """한 방향(도착 'I' / 출발 'O')을 받아 저장한다. 전부 받았으면 True."""
    partial = None
    try:
        rows = fetch_all_arrivals() if io_type == "I" else fetch_all_departures()
    except PartialFetch as e:
        rows, partial = e.flights, e
        print("[collect] " + io_type + " partial: " + str(e))
    except Exception as e:
        # 한 페이지도 못 받음, API 에러 코드, 키 누락 등. 저장할 게 없는 실패.
        log_failure(e, io_type)
        print("[collect] " + io_type + " failed: " + type(e).__name__ + ": " + str(e))
        return False
    if io_type == "I":
        gmp = filter_gimpo(rows)
    else:
        gmp = dedup_codeshare(filter_gimpo_departures(rows))
    save(gmp, io_type, partial)
    return partial is None


def collect():
    init_db()
    # 도착을 먼저, 출발을 나중에. 서로 독립이라 한쪽이 실패해도 다른 쪽은 저장된다.
    ok_arr = collect_one("I")
    ok_dep = collect_one("O")
    # 하나라도 실패하면 exit 1로 끝내야 Actions 단계도 빨간불로 남는다.
    if not (ok_arr and ok_dep):
        sys.exit(1)


if __name__ == "__main__":
    if "--inspect" in sys.argv:
        inspect()
    else:
        collect()
