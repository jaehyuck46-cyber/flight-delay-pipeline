"""
brief.py — 파이프라인 상태 브리핑

수집 로그 · 항공편 · 날씨 · 항공기 위치 테이블의 현재 상태를 한 화면에 요약한다.
DB를 읽기만 하고 아무것도 쓰지 않는다.

사용법:
  py brief.py
"""

import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import log_arrival_cond

DB_PATH = Path(__file__).parent / "data" / "flights.db"
STALE_HOURS = 12          # 마지막 수집이 이 시간 이상 지났으면 경고 (실제 수집 간격 중앙값 5~9시간 반영)
# 시정이 이 값(m) 미만이면 경고.
# weather_delay.py 분석 결과 10km 미만에서만 지연율 상승(17.7% vs 10~12%)이라 이 기준 사용
LOW_VISIBILITY_M = 10000
# 기상청 ASOS 시정(vs)은 10m 단위로 저장돼 있다 (예: 2557 -> 25,570m).
# 그래서 m로 보여주거나 비교하기 전에 이 값을 곱한다.
VIS_UNIT_M = 10
KST_OFFSET = timedelta(hours=9)

# 유령 행 판별 조건 (flights 테이블 별칭 f 기준, WHERE나 CASE에 그대로 넣어 쓴다).
# collect.py가 API의 fid를 flight_key로 쓰는데, API가 같은 편에 fid를 새로 매기면
# 새 행이 생기고 옛 fid 행은 상태가 빈 채로 남는다 (BACKLOG 3번).
# 그래서 "상태가 비었는데, 편명·계획 시각이 같고 상태가 있는 다른 행이 있으면" 유령 행으로 본다.
# data_brief.py에도 같은 조건이 있으니, 고칠 때는 두 곳을 함께 고친다.
GHOST_COND = """(
    (f.status IS NULL OR f.status = '')
    AND EXISTS (
        SELECT 1 FROM flights g
        WHERE g.flight_id = f.flight_id
          AND g.scheduled_dt = f.scheduled_dt
          AND g.io_type = f.io_type
          AND g.flight_key <> f.flight_key
          AND g.status IS NOT NULL AND g.status <> ''
    )
)"""

# 파이프로 출력될 때(예: 다른 프로그램이 결과를 받아갈 때) 윈도우 기본 인코딩(cp949)은
# ⚠ 같은 기호를 못 찍고 에러가 난다. 그래서 출력 인코딩을 UTF-8로 고정한다.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def utcnow():
    """datetime.utcnow()와 같은 값(시간대 정보 없는 UTC 시각).
    utcnow()는 Python 3.12부터 사용 중단 경고가 떠서 이 방식으로 대체한다."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ── 출력 정렬 도우미 ───────────────────────────────────────
# 한글은 터미널에서 두 칸을 차지해서, 글자 수 기준으로 맞추면 줄이 어긋난다.
# 그래서 '화면에 보이는 폭' 기준으로 칸을 채운다.
def _width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _ljust(s, width):
    s = str(s)
    return s + " " * max(width - _width(s), 0)


def _rjust(s, width):
    s = str(s)
    return " " * max(width - _width(s), 0) + s


def row(label, value):
    print("  " + _ljust(label, 30) + _rjust(value, 20))


def section(title):
    print()
    print("■ " + title)
    print("  " + "-" * 50)


def fmt_elapsed(delta):
    total_min = int(delta.total_seconds() // 60)
    if total_min < 0:
        return "방금 전"
    days, rem = divmod(total_min, 1440)
    hours, minutes = divmod(rem, 60)
    if days:
        return f"{days}일 {hours}시간 {minutes}분 전"
    if hours:
        return f"{hours}시간 {minutes}분 전"
    return f"{minutes}분 전"


def fmt_dt12(s):
    """'YYYYMMDDHHMM' 또는 'YYYYMMDDHHMMSS' -> 'YYYY-MM-DD HH:MM(:SS)'."""
    if not s or not s.isdigit() or len(s) not in (12, 14):
        return str(s)
    out = f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}"
    if len(s) == 14:
        out += ":" + s[12:14]
    return out


def table_exists(conn, name):
    r = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return r is not None


# ── 1. 수집 로그 ───────────────────────────────────────────
def brief_collection_log(conn):
    section("수집 로그 (collection_log)")
    # 실패한 실행도 collection_log에 남기 때문에, '마지막 수집'은 성공한 실행만 본다.
    # (실패 행까지 MAX로 잡으면 수집이 멈춰도 경과 시간이 짧게 나와 경고가 안 뜬다)
    arr = log_arrival_cond(conn)   # 도착 수집 실행만 (출발편은 아래에 따로)
    r = conn.execute(f"""
        SELECT MAX(CASE WHEN success = 1 THEN collected_at END) AS last_ok,
               MAX(CASE WHEN success = 0 THEN collected_at END) AS last_fail,
               COUNT(*)                       AS total,
               COALESCE(SUM(success), 0)      AS ok,
               COALESCE(SUM(1 - success), 0)  AS fail
        FROM collection_log
        WHERE {arr}
    """).fetchone()
    if r["total"] == 0:
        print("  ⚠ 데이터 없음")
        return

    row("총 실행 횟수", f"{r['total']:,}회")
    row("성공", f"{r['ok']:,}회")
    row("실패", f"{r['fail']:,}회")

    if r["last_ok"] is None:
        print("  ⚠ 경고: 성공한 수집 기록이 없습니다.")
    else:
        # collected_at은 수집 스크립트가 한국시간(KST)으로 기록한다.
        # 비교 기준은 UTC라서, 9시간을 빼서 UTC로 맞춘 뒤 경과 시간을 계산한다.
        last_kst = datetime.strptime(r["last_ok"], "%Y-%m-%d %H:%M:%S")
        elapsed = utcnow() - (last_kst - KST_OFFSET)
        row("마지막 성공 수집 (KST)", r["last_ok"])
        row("경과 시간", fmt_elapsed(elapsed))
        if elapsed >= timedelta(hours=STALE_HOURS):
            print(f"  ⚠ 경고: 마지막 성공 수집 후 {STALE_HOURS}시간 이상 지났습니다. 수집이 멈췄는지 확인하세요.")

    # 가장 최근 실패가 마지막 성공보다 뒤라면, 지금 실패가 이어지는 중일 수 있다.
    if r["last_fail"] is not None and (r["last_ok"] is None or r["last_fail"] > r["last_ok"]):
        msg = conn.execute(
            f"SELECT error_message FROM collection_log WHERE {arr} AND success = 0 "
            "ORDER BY collected_at DESC LIMIT 1"
        ).fetchone()["error_message"]
        row("마지막 실패 (KST)", r["last_fail"])
        print(f"  ⚠ 최근 실행이 실패했습니다: {msg}")

    # 출발편 수집(v1.1)은 위 도착 수치와 섞지 않고 한 줄로 따로 보여준다.
    if arr == "1=1":
        row("출발편 수집", "아직 기록 없음")
        return
    d = conn.execute("""
        SELECT COUNT(*) AS total, COALESCE(SUM(success), 0) AS ok,
               MAX(CASE WHEN success = 1 THEN collected_at END) AS last_ok,
               (SELECT rows_fetched FROM collection_log
                 WHERE io_type = 'O' AND success = 1 ORDER BY id DESC LIMIT 1) AS last_rows,
               (SELECT success FROM collection_log
                 WHERE io_type = 'O' ORDER BY id DESC LIMIT 1) AS last_success
        FROM collection_log
        WHERE io_type = 'O'
    """).fetchone()
    if d["total"] == 0:
        row("출발편 수집", "아직 기록 없음")
    else:
        row("출발편 수집 (성공/전체)", f"{d['ok']:,}/{d['total']:,}회")
        row("출발편 마지막 성공 (KST)", f"{d['last_ok'] or '-'} ({d['last_rows'] or 0}편)")
        if d["last_success"] == 0:
            print("  ⚠ 출발편 최근 실행이 실패했습니다.")


# ── 2. 항공편 ──────────────────────────────────────────────
def brief_flights(conn):
    section("항공편 (flights)")
    total = conn.execute("SELECT COUNT(*) FROM flights WHERE io_type = 'I'").fetchone()[0]
    if total == 0:
        print("  ⚠ 데이터 없음")
        return

    today = utcnow().strftime("%Y%m%d")
    today_cnt = conn.execute(
        "SELECT COUNT(*) FROM flights WHERE io_type = 'I' AND substr(scheduled_dt,1,8) = ?", (today,)
    ).fetchone()[0]

    # 상태가 빈 행을 세 종류로 나눈다. 위에서부터 먼저 맞는 쪽으로 분류하므로 서로 겹치지 않는다.
    #   ghost  : 유령 행 (같은 편의 진짜 행이 따로 있음)
    #   future : 아직 오지 않은 편 (상태가 없는 게 정상)
    #   past   : 계획 시각이 지났는데 상태도 짝도 없는 편 (진짜 누락 후보)
    # scheduled_dt는 한국시간이라, '지금'도 한국시간(UTC+9)으로 만들어 비교한다.
    now_kst = (utcnow() + KST_OFFSET).strftime("%Y%m%d%H%M")
    blank = {r["kind"]: r["n"] for r in conn.execute(f"""
        SELECT CASE
                 WHEN {GHOST_COND} THEN 'ghost'
                 WHEN f.scheduled_dt >= ? THEN 'future'
                 ELSE 'past'
               END AS kind,
               COUNT(*) AS n
        FROM flights f
        WHERE f.io_type = 'I' AND (f.status IS NULL OR f.status = '')
        GROUP BY kind
    """, (now_kst,))}
    ghost = blank.get("ghost", 0)

    row("전체 행수 (유령 포함)", f"{total:,}행")
    row("  └ 유령 행", f"{ghost:,}행")
    row("실제 편수 (유령 제외)", f"{total - ghost:,}편")
    row(f"오늘 편수 ({today}, UTC 기준)", f"{today_cnt:,}편")

    print("  [상태별]")
    for r in conn.execute("""
        SELECT status AS st, COUNT(*) AS n
        FROM flights
        WHERE io_type = 'I' AND status IS NOT NULL AND status != ''
        GROUP BY st
        ORDER BY n DESC
    """):
        row("    " + r["st"], f"{r['n']:,}편")
    row("    (빈값) 유령 행", f"{ghost:,}편")
    row("    (빈값) 미래 편", f"{blank.get('future', 0):,}편")
    row("    (빈값) 과거·짝 없음", f"{blank.get('past', 0):,}편")


# ── 3. 날씨 ────────────────────────────────────────────────
def brief_weather(conn):
    section("날씨 최신 관측 (weather)")
    r = conn.execute("""
        SELECT stn_id, obs_time, temp, rain, wind_speed, humidity, cloud, visibility
        FROM weather
        ORDER BY obs_time DESC
        LIMIT 1
    """).fetchone()
    if r is None:
        print("  ⚠ 데이터 없음")
        return

    def val(v, unit):
        return "-" if v is None else f"{v}{unit}"

    row("관측 시각 (KST)", fmt_dt12(r["obs_time"]))
    row("지점", r["stn_id"])
    row("기온", val(r["temp"], "℃"))
    row("강수량", val(r["rain"], "mm"))
    row("풍속", val(r["wind_speed"], "m/s"))
    row("습도", val(r["humidity"], "%"))
    row("전운량 (0~10)", val(r["cloud"], ""))
    vis_m = None if r["visibility"] is None else r["visibility"] * VIS_UNIT_M
    row("시정", "-" if vis_m is None else f"{vis_m:,}m")
    if vis_m is not None and vis_m < LOW_VISIBILITY_M:
        print(f"  ⚠ 경고: 시정 {vis_m:,}m — {LOW_VISIBILITY_M:,}m 미만으로 지연 가능성이 높습니다.")

    # 오래됨 경고: ASOS는 어제(D-1) 자료가 오늘 늦게 올라와서, 오전에는 최신 관측이
    # '그저께 23시'인 게 정상이다. 그래서 그보다 더 오래됐을 때만 날씨 수집이 밀린 것으로 본다.
    # obs_time은 한국시간이라 기준 시각도 한국시간(UTC+9)으로 만든다.
    today_kst = (utcnow() + KST_OFFSET).date()
    cutoff = (today_kst - timedelta(days=2)).strftime("%Y%m%d") + "2300"
    if r["obs_time"] < cutoff:
        print(f"  ⚠ 경고: 최신 관측이 그저께 23시({fmt_dt12(cutoff)})보다 오래됐습니다. 날씨 수집을 확인하세요.")


# ── 4. 항공기 위치 ─────────────────────────────────────────
def brief_tracks(conn):
    # 위치 수집은 나중에 추가된 기능이라, 테이블이 없는 DB면 조용히 넘어간다.
    if not table_exists(conn, "flight_tracks"):
        return
    section("항공기 위치 (flight_tracks)")
    r = conn.execute("""
        SELECT COUNT(*)               AS n,
               COUNT(DISTINCT icao24) AS planes,
               MAX(captured_at)       AS last_at
        FROM flight_tracks
    """).fetchone()
    if r["n"] == 0:
        print("  ⚠ 데이터 없음")
        return
    row("누적 행수", f"{r['n']:,}행")
    row("고유 기체 수 (icao24)", f"{r['planes']:,}대")
    row("마지막 스냅샷", fmt_dt12(r["last_at"]))


def main():
    # DB가 없을 때 sqlite3.connect를 하면 빈 파일이 새로 생겨버리므로 먼저 확인한다.
    if not DB_PATH.exists():
        print(f"❌ DB 파일이 없습니다: {DB_PATH}")
        sys.exit(1)

    print("=" * 50)
    print(f"  파이프라인 상태 브리핑  (UTC {utcnow():%Y-%m-%d %H:%M})")
    print("=" * 50)

    conn = get_conn()
    try:
        # 한 섹션에서 에러가 나도 나머지 섹션은 계속 보여주기 위해 하나씩 감싼다.
        for fn in (brief_collection_log, brief_flights, brief_weather, brief_tracks):
            try:
                fn(conn)
            except Exception as e:
                print(f"  ❌ 오류 ({fn.__name__}): {e}")
    finally:
        conn.close()
    print()


if __name__ == "__main__":
    main()
