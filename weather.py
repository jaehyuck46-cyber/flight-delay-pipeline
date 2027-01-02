"""
weather.py — 서울(108) ASOS 시간관측 수집 파일

역할: 기상청 ASOS 시간자료 API를 호출해서, '실제 관측된' 과거 날씨를
      DB의 weather 테이블에 저장한다. (예보 아님 — 검증된 관측값)
      김포엔 ASOS 지점이 없어 가장 가까운 서울(108)을 대체 지점으로 쓴다.

      collect.py 가 항공편을 담당하듯, 이 파일은 날씨를 담당한다.

사용법:
  py weather.py --inspect                  # 어제 하루치 관측 출력만 (저장 안 함)
  py weather.py --backfill 20260826 20260913   # 범위 백필 -> DB 저장
  py weather.py                            # 어제 하루치 수집 -> DB 저장
"""

import os
import sys
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

from db import get_connection, init_db
from net import Deadline, get_text

COLLECT_BUDGET_SEC = 75
WEATHER_GRACE_HOURS = 9   # 00~09시(KST)에 실패하면 경고만, 그 뒤엔 실패 처리

# .env 파일에서 API 키를 읽어온다 (collect.py 와 동일한 방식)
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

# ── 기본 설정 ──────────────────────────────────────────────
ASOS_URL = "https://apis.data.go.kr/1360000/AsosHourlyInfoService/getWthrDataList"
SERVICE_KEY = (os.getenv("KMA_SERVICE_KEY") or "").strip()   # 기상청 키 (항공편과 별도)
KST = timezone(timedelta(hours=9))
SEOUL_STN = "108"       # 서울 지점 (김포 대체 — 김포엔 ASOS 지점 없음)


def now_kst():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def yesterday():
    """어제 날짜를 YYYYMMDD로 반환.

    ASOS는 '전일(D-1)까지'만 제공한다 (관측값이 품질검증을 거쳐 하루 뒤 확정).
    그래서 오늘이 아니라 어제까지가 안전하다.
    """
    return (datetime.now(KST) - timedelta(days=1)).strftime("%Y%m%d")


def fetch_asos(start_dt, end_dt, stn=SEOUL_STN, budget_sec=None):
    """ASOS 시간자료 API를 호출해 관측 데이터(item 리스트)를 받아온다.

    start_dt, end_dt: "YYYYMMDD" 문자열 (예: "20260826")
    stn: 지점번호 (기본 108=서울)
    반환: 원본 item 리스트 (한 시간 = 한 item)

    한 페이지(numOfRows=800)로 못 받는 긴 기간이 있어서(예: 8/26~9/28 = 816행),
    응답의 totalCount를 보고 다 받을 때까지 페이지를 넘겨가며 반복 호출한다.
    """
    if not SERVICE_KEY:
        raise RuntimeError("KMA_SERVICE_KEY is missing")

    items = []
    page = 1
    total_count = None
    deadline = Deadline(budget_sec)   # None이면 제한 없음 (backfill용)

    while True:
        url = (
            f"{ASOS_URL}?serviceKey={SERVICE_KEY}"
            f"&numOfRows=800&pageNo={page}&dataType=JSON"
            f"&dataCd=ASOS&dateCd=HR"
            f"&startDt={start_dt}&startHh=00"
            f"&endDt={end_dt}&endHh=23"
            f"&stnIds={stn}"
        )
        # 연결·읽기 타임아웃, 1·5·15초 백오프, 시간 예산은 net.get_text가 처리한다 (collect.py와 같은 규칙).
        text = get_text(url, "asos page " + str(page), deadline)

        data = json.loads(text)

        # 응답 맨 앞에 결과 코드가 있다. "00"이 아니면 에러
        header = data["response"]["header"]
        if header["resultCode"] != "00":
            raise RuntimeError("ASOS API error: " + header["resultCode"] + " / " + header["resultMsg"])

        body = data["response"]["body"]
        if total_count is None:
            total_count = int(body.get("totalCount", 0))

        page_items = body["items"]["item"]
        # 결과가 한 줄뿐이면 리스트가 아니라 item 하나(dict)로 오는 경우가 있어서 방어
        if isinstance(page_items, dict):
            page_items = [page_items]

        items.extend(page_items)

        # 더 받아올 페이지가 없거나(빈 응답), 전체 개수만큼 다 모았으면 종료
        if not page_items or len(items) >= total_count:
            break
        page += 1

    print("[asos] fetched " + str(len(items)) + " rows (" + start_dt + "~" + end_dt + ", stn " + stn + ")")
    return items


def _to_float(v, default=None):
    """빈 문자열/None -> default, 아니면 float로."""
    if v in (None, ""):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _to_int(v, default=None):
    """빈 문자열/None -> default, 아니면 int로 (소수점 오는 경우 대비해 float 경유)."""
    if v in (None, ""):
        return default
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def parse_rows(items, stn):
    """원본 item 리스트를 weather 테이블 컬럼 형태로 정리한다.
    핵심: rn(강수량)이 비 안오면 빈 문자열 ""로 옴 -> 0 으로 변환."""
    rows = []
    collected_at = now_kst()
    for item in items:
        tm = (item.get("tm") or "").replace("-", "").replace(":", "").replace(" ", "")
        rows.append({
            "stn_id": stn,
            "obs_time": tm,
            "temp": _to_float(item.get("ta")),
            "rain": _to_float(item.get("rn"), default=0.0),
            "wind_speed": _to_float(item.get("ws")),
            "humidity": _to_int(item.get("hm")),
            "cloud": _to_int(item.get("dc10Tca")),
            "visibility": _to_int(item.get("vs")),
            "collected_at": collected_at,
        })
    return rows


def save_many(rows):
    """여러 관측 행을 한 번에 저장한다 (INSERT OR IGNORE로 중복 방지)."""
    if not rows:
        print("[save_many] 저장할 행 없음")
        return

    conn = get_connection()
    cur = conn.cursor()
    cur.executemany("""
        INSERT OR IGNORE INTO weather
            (stn_id, obs_time, temp, rain, wind_speed, humidity, cloud, visibility, collected_at)
        VALUES
            (:stn_id, :obs_time, :temp, :rain, :wind_speed, :humidity, :cloud, :visibility, :collected_at)
    """, rows)
    conn.commit()
    conn.close()
    print("[save_many] " + str(len(rows)) + " rows 저장 시도 (중복 제외)")


def count_saved(date_str, stn=SEOUL_STN):
    """해당 날짜(YYYYMMDD)에 DB에 실제로 저장돼 있는 관측 행 수를 센다.

    collect()는 하루에 여러 번 실행되기 때문에, 두 번째 실행부터는
    "이번에 새로 저장한 행 수"가 0건인 게 정상이다. 그래서 저장 시도
    건수가 아니라 DB에 쌓여 있는 실제 행 수로 성공 여부를 판단해야 한다.
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "SELECT COUNT(*) FROM weather WHERE stn_id=? AND obs_time LIKE ?",
        (stn, date_str + "%"),
    )
    count = cur.fetchone()[0]
    conn.close()
    return count


def _date_range(start_dt, end_dt):
    """"YYYYMMDD" 문자열 두 개 사이의 날짜를 하루 단위로 나열한다 (양끝 포함)."""
    start = datetime.strptime(start_dt, "%Y%m%d")
    end = datetime.strptime(end_dt, "%Y%m%d")
    days = []
    d = start
    while d <= end:
        days.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    return days


def inspect():
    """어제 하루치를 받아서 몇 줄 왔는지, 원본이 어떻게 생겼는지 확인만."""
    print("[inspect] calling ASOS API...")
    y = yesterday()
    items = fetch_asos(y, y)
    print("[inspect] " + str(len(items)) + " rows 수신")
    if items:
        # 첫 줄 원본을 그대로 보여준다 (필드 이름 확인용)
        print("[inspect] 첫 행 원본:")
        print(json.dumps(items[0], ensure_ascii=False, indent=2))


def collect():
    """기본 실행: 어제 하루치를 수집해 저장한다."""
    init_db()
    y = yesterday()
    # 어제 치는 하루에 한 번만 받으면 된다. 이미 24개가 있으면 API를 부르지 않는다.
    # (12/16: 30분마다 같은 날을 다시 받다가 게이트웨이 끊김에 걸려 회차가 빨간불이 됐다)
    if count_saved(y) >= 24:
        print("[collect] " + y + " 날씨 24개 이미 있음 -> 건너뜀")
        return
    # 30분마다 도는 수집 회차 안에서는 75초까지만 쓴다 (평소 1초 안팎). backfill은 제한 없음.
    # 45초였을 때는 첫 호출이 10초 만에 끊기면 '1초 + 다음 시도 40초'를 넣을 예산이 없어서
    # 재시도 없이 실패했다 (12/14 4회). 75초면 끊긴 뒤 한 번 더 시도할 수 있다.
    try:
        items = fetch_asos(y, y, budget_sec=COLLECT_BUDGET_SEC)
    except Exception as e:
        # 자정 뒤 9시간(00~09시 KST)은 다음 회차가 다시 받으면 되니 경고만 남긴다.
        # ASOS는 어제 치를 새벽에 조금씩 채워서 04시 30분 무렵에야 24개가 된다 (12/20: 02~03시 10개).
        # 3시간이었을 때는 04시 회차가 게이트웨이 장애에 걸리자 빨간불이 됐다.
        # 그 뒤에도 어제 치가 없으면 빨간불(실패 메일)로 알린다.
        if datetime.now(KST).hour < WEATHER_GRACE_HOURS:
            print("::warning::날씨 수집 실패 (" + type(e).__name__ + "). 자정 뒤 "
                  + str(WEATHER_GRACE_HOURS) + "시간 안이라 다음 회차에 다시 받음")
            return
        raise
    rows = parse_rows(items, SEOUL_STN)
    save_many(rows)

    # 저장 검증: 저장 '시도' 건수가 아니라 DB에 실제로 있는 행 수로 확인한다.
    # (하루 24개가 정상. 0개면 완전히 실패한 것 -> Actions를 빨간불로 만든다)
    saved = count_saved(y)
    if saved == 0:
        raise RuntimeError("[collect] " + y + " 날씨 저장 실패: DB에 저장된 관측 행이 0개")
    if saved < 24:
        print("⚠️ [collect] " + y + " 관측 행이 " + str(saved) + "개뿐입니다 (하루 24개 미만)")

    print("[collect] " + str(len(items)) + " rows 수신 -> 저장 완료 (DB 누적 " + str(saved) + "개)")


def backfill(start_dt, end_dt):
    """범위 백필: start_dt~end_dt 관측을 한 번에 받아 저장한다."""
    init_db()
    items = fetch_asos(start_dt, end_dt)
    rows = parse_rows(items, SEOUL_STN)
    save_many(rows)
    print("[backfill] " + str(len(items)) + " rows 수신 -> 저장 시도")

    # 날짜별로 24개(하루 시간 수)씩 잘 채워졌는지 확인해서, 모자란 날짜만 알려준다.
    for d in _date_range(start_dt, end_dt):
        saved = count_saved(d)
        if saved < 24:
            print("⚠️ [backfill] " + d + " 관측 행이 " + str(saved) + "개뿐입니다 (하루 24개 미만)")


if __name__ == "__main__":
    if "--inspect" in sys.argv:
        inspect()
    elif "--backfill" in sys.argv:
        idx = sys.argv.index("--backfill")
        try:
            start_dt = sys.argv[idx + 1]
            end_dt = sys.argv[idx + 2]
        except IndexError:
            print("사용법: py weather.py --backfill 시작일(YYYYMMDD) 끝일(YYYYMMDD)")
            sys.exit(1)
        backfill(start_dt, end_dt)
    else:
        collect()
        