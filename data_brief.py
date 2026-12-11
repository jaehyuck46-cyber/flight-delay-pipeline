"""
data_brief.py — 데이터 분석 브리핑

쌓인 항공편·날씨 데이터로 커버리지, 지연 요약, 항공사별/시간대별 지연율,
날씨 × 지연 결합 분석, 최근 이상치(2시간+ 지연)를 한 화면에 요약한다.
DB를 읽기만 하고 아무것도 쓰지 않는다.

사용법:
  py data_brief.py
"""

import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from airlines import SQL_GROUP_KEY, SQL_JOIN, SQL_LABEL, attach_airline_map
from config import DELAY_THRESHOLD_MIN

DB_PATH = Path(__file__).parent / "data" / "flights.db"
MIN_AIRLINE_SAMPLE = 30   # 항공사별 지연율은 이 편수 이상인 항공사만 (표본이 적으면 비율이 튐)
OUTLIER_MIN = 120         # 이 분 이상 지연이면 이상치
OUTLIER_DAYS = 7
WEATHER_STN = "108"       # 서울 ASOS (김포 대체 지점)
D15_MIN = DELAY_THRESHOLD_MIN  # D15 지연율 기준(≥15분). 값은 config.py 한곳에서 정한다
KST_OFFSET = timedelta(hours=9)

# 비 효과의 기본 수치는 이 날짜(YYYYMMDD)를 뺀 값이다. 포함한 값은 '참고'로 한 줄 더 보여준다.
# 2026-10-18은 서울에 51.4mm가 온 날이라, 이 하루가 비 효과를 혼자 끌어올리는 것을 막으려는 것.
SENSITIVITY_EXCLUDE_DATES = ("20261018",)

# 시간대별 비 효과 확인용 구간 (계획 시각 KST, 양끝 포함). 예: "07-11"은 7~11시.
# 비 온 편이 지연 많은 시간대(예: 14시)에 몰려서 비 효과가 과장된 건 아닌지 보려는 것.
# 비 올 때 결항 날짜별 분포: 많은 날 몇 개를 보여줄지, 그 비중이 몇 % 이상이면 '몰림'으로 볼지.
RAIN_CANCEL_TOP_DAYS = 2
RAIN_CANCEL_CLUSTER_PCT = 50

HOUR_BANDS = [("07-11", 7, 11), ("12-15", 12, 15), ("16-19", 16, 19), ("20-22", 20, 22)]
HOUR_BAND_MIN_SAMPLE = 30   # 구간 안에서 이 편수 미만인 그룹은 '⚠ 표본 부족'

# 유령 행 판별 조건 (flights 테이블 별칭 f 기준). brief.py의 GHOST_COND와 같은 조건이다.
# API가 같은 편에 고유번호(fid)를 새로 매기면, 옛 번호 행이 상태가 빈 채로 남는다 (BACKLOG 3번).
# "상태가 비었는데, 편명·계획 시각이 같고 상태가 있는 다른 행이 있으면" 유령 행으로 본다.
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

# 기상청 ASOS 시정(vs)은 10m 단위로 저장돼 있다 (예: 2557 -> 25,570m).
# 그래서 m 기준 구간과 비교하기 전에 이 값을 곱한다.
VIS_UNIT_M = 10

# 시정 구간 (m 환산 후 기준): (라벨, 이상, 미만). None이면 그쪽 끝이 없다는 뜻.
# weather_delay.py의 VIS_BINS와 같은 경계를 쓴다 (서울 관측값 분포 기준).
VIS_BINS = [
    ("흐림·박무", None, 10000),
    ("보통", 10000, 20000),
    ("양호", 20000, 30000),
    ("매우 좋음", 30000, None),
]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def _to_ts(col):
    """'YYYYMMDDHHMM' 컬럼을 julianday가 읽을 수 있는 'YYYY-MM-DD HH:MM'로 바꾸는 SQL 조각."""
    return (f"substr({col},1,4)||'-'||substr({col},5,2)||'-'||substr({col},7,2)||' '||"
            f"substr({col},9,2)||':'||substr({col},11,2)")


# 지연(분) = (예상 시각 - 계획 시각) × 1440.
# julianday 차이는 소수라서 1분 차이가 0.9999… 처럼 나올 수 있다.
# 그러면 '120분 이상' 같은 비교가 경계에서 빠지므로 ROUND로 정수 분으로 맞춘다.
DELAY_EXPR = f"ROUND((julianday({_to_ts('estimated_dt')}) - julianday({_to_ts('scheduled_dt')})) * 1440)"

# 지연 분석 대상: 실제로 도착했고, 두 시각이 모두 12자리로 온전한 편만.
BASE_WHERE = ("io_type = 'I' AND status = '도착' AND estimated_dt IS NOT NULL "
              "AND length(scheduled_dt) = 12 AND length(estimated_dt) = 12")


def kstnow():
    """지금 한국시간(KST). DB 시각이 전부 KST라 브리핑 표시·비교도 KST로 통일한다."""
    return utcnow() + KST_OFFSET


def utcnow():
    """datetime.utcnow()와 같은 값(시간대 정보 없는 UTC 시각).
    utcnow()는 Python 3.12부터 사용 중단 경고가 떠서 이 방식으로 대체한다."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ── 출력 정렬 도우미 (한글은 화면에서 두 칸이라 '보이는 폭' 기준으로 맞춘다) ──
def _width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _ljust(s, width):
    s = str(s)
    return s + " " * max(width - _width(s), 0)


def _rjust(s, width):
    s = str(s)
    return " " * max(width - _width(s), 0) + s


def row(label, value):
    print("  " + _ljust(label, 30) + _rjust(value, 24))


def section(title):
    print()
    print("■ " + title)
    print("  " + "-" * 54)


def fmt_dt12(s):
    if not s or len(s) != 12:
        return str(s)
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}"


def fmt_ymd(s):
    if not s or len(s) != 8:
        return str(s)
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"


def fmt_range_km(low, high):
    """구간 경계(m)를 읽기 쉬운 km 표기로 바꾼다. 예: (10000, 20000) -> '10~20km'"""
    if low is None:
        return f"<{high / 1000:g}km"
    if high is None:
        return f"≥{low / 1000:g}km"
    return f"{low / 1000:g}~{high / 1000:g}km"


def vis_case_sql():
    """VIS_BINS를 SQL의 CASE 문으로 바꾼다. 결과는 구간 번호(0, 1, 2, ...).

    visibility는 10m 단위라 VIS_UNIT_M을 곱해 m로 바꾼 뒤 '이상 ~ 미만'으로 비교한다.
    """
    vis_m = f"(visibility * {VIS_UNIT_M})"
    whens = []
    for i, (_, low, high) in enumerate(VIS_BINS):
        conds = []
        if low is not None:
            conds.append(f"{vis_m} >= {low}")
        if high is not None:
            conds.append(f"{vis_m} < {high}")
        whens.append(f"WHEN {' AND '.join(conds)} THEN {i}")
    return "CASE " + " ".join(whens) + " END"


def median(values):
    """중앙값: 줄 세웠을 때 한가운데 값. SQLite엔 MEDIAN 함수가 없어 파이썬에서 계산한다.

    평균은 452분 같은 큰 지연 몇 건에 끌려가지만, 중앙값은 '보통 편'의 지연을 보여준다.
    """
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2


def delay_stats(delays):
    """지연(분) 목록으로 편수·평균·중앙값·지연율(>0분)·D15 지연율(≥15분)을 계산한다. 비면 None."""
    n = len(delays)
    if n == 0:
        return None
    return {
        "n": n,
        "avg": sum(delays) / n,
        "med": median(delays),
        "r0": 100.0 * sum(1 for d in delays if d > 0) / n,
        "r15": 100.0 * sum(1 for d in delays if d >= D15_MIN) / n,
    }


def stat_header():
    """stat_line 표의 머리글."""
    print("  " + _ljust("", 30)
          + _rjust("편수", 9) + _rjust("평균", 10) + _rjust("중앙값", 10)
          + _rjust(">0분", 9) + _rjust("D15", 9))


def stat_line(label, s):
    """그룹 하나(편수·평균·중앙값·지연율·D15 지연율)를 한 줄로. s가 None이면 '데이터 부족'."""
    if s is None:
        print("  " + _ljust(label, 30) + "⚠ 데이터 부족")
        return
    print("  " + _ljust(label, 30)
          + _rjust(f"{s['n']:,}편", 9)
          + _rjust(f"{s['avg']:+.1f}분", 10)
          + _rjust(f"{s['med']:+.0f}분", 10)
          + _rjust(f"{s['r0']:.1f}%", 9)
          + _rjust(f"{s['r15']:.1f}%", 9))


def d15_rate(delays):
    """지연(분) 목록의 D15 지연율(%)만 계산한다. 비면 None."""
    n = len(delays)
    return None if n == 0 else 100.0 * sum(1 for v in delays if v >= D15_MIN) / n


def hourband_header():
    """[시간대별 비 효과] 표의 머리글."""
    print("  " + _ljust("", 10)
          + _rjust("비 편수", 9) + _rjust("비 D15", 8)
          + _rjust("안옴 편수", 10) + _rjust("안옴 D15", 9)
          + _rjust("배수", 7) + _rjust("배수(포함)", 11))


def hourband_row(label, rainy, dry, rainy_ex, dry_ex):
    """시간대 구간 하나를 한 줄로. 편수·D15·배수는 민감도 날짜를 뺀 값(기본),
    마지막 '배수(포함)'만 그 날짜를 포함한 참고값이다.

    rainy/dry: 그 구간의 비 옴/안 옴 delay_min 리스트(포함). *_ex는 민감도 날짜를 뺀 버전.
    배수 = 비 옴 D15 ÷ 안 옴 D15. 안 옴 쪽이 비어 있으면(0건) 배수를 구할 수 없어 '-'.
    """
    r_rate_in, dr_rate_in = d15_rate(rainy), d15_rate(dry)
    ratio_in = f"{r_rate_in / dr_rate_in:.1f}배" if (r_rate_in is not None and dr_rate_in) else "-"
    r_rate, dr_rate = d15_rate(rainy_ex), d15_rate(dry_ex)
    ratio = f"{r_rate / dr_rate:.1f}배" if (r_rate is not None and dr_rate) else "-"

    line = ("  " + _ljust(label, 10)
            + _rjust(f"{len(rainy_ex):,}편", 9)
            + _rjust(f"{r_rate:.1f}%" if r_rate is not None else "-", 8)
            + _rjust(f"{len(dry_ex):,}편", 10)
            + _rjust(f"{dr_rate:.1f}%" if dr_rate is not None else "-", 9)
            + _rjust(ratio, 7)
            + _rjust(ratio_in, 11))
    if min(len(rainy_ex), len(dry_ex)) < HOUR_BAND_MIN_SAMPLE:
        line += "   ⚠ 표본 부족"
    print(line)


# ── 1. 커버리지 ────────────────────────────────────────────
def brief_coverage(conn):
    section("1. 데이터 커버리지")
    f = conn.execute("""
        SELECT MIN(substr(scheduled_dt,1,8)) AS d0, MAX(substr(scheduled_dt,1,8)) AS d1, COUNT(*) AS n
        FROM flights
        WHERE io_type = 'I'
    """).fetchone()
    w = conn.execute("""
        SELECT MIN(substr(obs_time,1,8)) AS d0, MAX(substr(obs_time,1,8)) AS d1, COUNT(*) AS n
        FROM weather
    """).fetchone()

    if f["n"] == 0:
        row("flights", "⚠ 데이터 부족")
    else:
        ghost = conn.execute(f"SELECT COUNT(*) FROM flights f WHERE f.io_type = 'I' AND {GHOST_COND}").fetchone()[0]
        row("flights 기간", f"{fmt_ymd(f['d0'])} ~ {fmt_ymd(f['d1'])}")
        row("flights 행수", f"{f['n']:,}편")
        row("flights 실제 편수 (유령 제외)", f"{f['n'] - ghost:,}편")
    if w["n"] == 0:
        row("weather", "⚠ 데이터 부족")
    else:
        row("weather 기간", f"{fmt_ymd(w['d0'])} ~ {fmt_ymd(w['d1'])}")
        row("weather 행수", f"{w['n']:,}행")


# ── 2. 지연 요약 ───────────────────────────────────────────
def brief_delay_summary(conn):
    section("2. 지연 요약 (도착편 기준)")
    r = conn.execute(f"""
        WITH base AS (
            SELECT {DELAY_EXPR} AS delay_min FROM flights WHERE {BASE_WHERE}
        )
        SELECT COUNT(*)            AS n,
               AVG(delay_min)      AS avg_delay,
               SUM(delay_min > 0)  AS delayed,
               SUM(delay_min >= {D15_MIN}) AS delayed15,
               MAX(delay_min)      AS max_delay
        FROM base
    """).fetchone()
    if r["n"] == 0:
        print("  ⚠ 데이터 부족")
        return
    rate = 100.0 * r["delayed"] / r["n"]
    rate15 = 100.0 * r["delayed15"] / r["n"]
    row("분석 대상 편수", f"{r['n']:,}편")
    row("평균 지연", f"{r['avg_delay']:+.1f}분")
    row("지연 편수 (>0분)", f"{r['delayed']:,}편")
    row("지연율", f"{rate:.1f}%")
    row(f"D15 지연 편수 (≥{D15_MIN}분)", f"{r['delayed15']:,}편")
    row(f"D15 지연율 (≥{D15_MIN}분)", f"{rate15:.1f}%")
    row("최대 지연", f"{r['max_delay']:.0f}분")
    print("  ※ 평균이 음수면 계획보다 일찍 도착한 편이 더 많다는 뜻")


# ── 3. 항공사별 지연율 TOP 5 ──────────────────────────────
def brief_airline(conn):
    section(f"3. 항공사별 지연율 TOP 5 (표본 ≥ {MIN_AIRLINE_SAMPLE}편)")
    # 항공사는 IATA 코드 기준으로 묶는다 (airlines.csv, 티웨이·트리니티 = TW 하나)
    attach_airline_map(conn)
    rows = conn.execute(f"""
        WITH base AS (
            SELECT {SQL_GROUP_KEY} AS grp, {SQL_LABEL} AS airline, {DELAY_EXPR} AS delay_min
            FROM flights {SQL_JOIN}
            WHERE {BASE_WHERE}
        )
        SELECT MAX(airline)                            AS airline,
               COUNT(*)                                AS n,
               AVG(delay_min)                          AS avg_delay,
               100.0 * SUM(delay_min > 0) / COUNT(*)   AS delay_rate
        FROM base
        GROUP BY grp
        HAVING COUNT(*) >= {MIN_AIRLINE_SAMPLE}
        ORDER BY delay_rate DESC
        LIMIT 5
    """).fetchall()
    if not rows:
        print("  ⚠ 데이터 부족")
        return
    for r in rows:
        bar = "█" * int(r["delay_rate"] / 5)
        print("  " + _ljust(r["airline"] or "(미상)", 14)
              + _rjust(f"{r['n']:,}편", 8)
              + _rjust(f"{r['delay_rate']:.1f}%", 8) + "  " + bar)


# ── 4. 시간대별 지연율 ─────────────────────────────────────
def brief_hourly(conn):
    section("4. 시간대별 지연율 (계획 시각 기준, KST)")
    rows = conn.execute(f"""
        WITH base AS (
            SELECT substr(scheduled_dt, 9, 2) AS hour, {DELAY_EXPR} AS delay_min
            FROM flights WHERE {BASE_WHERE}
        )
        SELECT hour,
               COUNT(*)                                AS n,
               100.0 * SUM(delay_min > 0) / COUNT(*)   AS delay_rate
        FROM base
        GROUP BY hour
        ORDER BY hour
    """).fetchall()
    if not rows:
        print("  ⚠ 데이터 부족")
        return
    for r in rows:
        bar = "█" * int(r["delay_rate"] / 2.5)
        print(f"  {r['hour']}시" + _rjust(f"{r['n']:,}편", 9)
              + _rjust(f"{r['delay_rate']:.1f}%", 8) + "  " + bar)


# ── 5. 날씨 × 지연 ─────────────────────────────────────────
def brief_weather_join(conn):
    section("5. 날씨 × 지연 결합 분석")
    # 계획 시각의 '시(YYYYMMDDHH)'와 같은 시각의 관측을 붙인다.
    # LEFT JOIN이라 관측이 없는 편도 남고, 그 편은 obs_time이 NULL이 된다.
    joined_cte = f"""
        WITH base AS (
            SELECT substr(scheduled_dt, 1, 10) AS hh, {DELAY_EXPR} AS delay_min
            FROM flights WHERE {BASE_WHERE}
        ),
        joined AS (
            SELECT b.hh, b.delay_min, w.obs_time, w.rain, w.visibility
            FROM base b
            LEFT JOIN weather w
              ON w.stn_id = '{WEATHER_STN}' AND substr(w.obs_time, 1, 10) = b.hh
        )
    """

    m = conn.execute(joined_cte + """
        SELECT COUNT(*) AS total, COUNT(obs_time) AS matched FROM joined
    """).fetchone()
    if m["total"] == 0:
        print("  ⚠ 데이터 부족")
        return
    match_rate = 100.0 * m["matched"] / m["total"]
    row("날씨 매칭률 (도착편 기준)", f"{m['matched']:,} / {m['total']:,}편 ({match_rate:.1f}%)")
    if m["matched"] == 0:
        print("  ⚠ 데이터 부족 — 날씨와 겹치는 기간의 항공편이 없습니다")
        return

    # 중앙값은 SQL로 못 구해서, 날씨가 붙은 편을 한 번에 가져와 파이썬에서 묶는다.
    matched = conn.execute(joined_cte + f"""
        SELECT hh, delay_min, rain, visibility, {vis_case_sql()} AS bucket
        FROM joined
        WHERE obs_time IS NOT NULL
    """).fetchall()

    # 기본 수치는 민감도 날짜(10/18)를 양쪽 그룹에서 모두 뺀 값이다.
    # 그 하루가 비 효과를 혼자 끌어올리지 않게 하려는 것이고, 포함한 값은 참고로 아래에 둔다.
    rain_known = [r for r in matched if r["rain"] is not None]
    excluded = [r for r in rain_known if r["hh"][:8] not in SENSITIVITY_EXCLUDE_DATES]
    days = ",".join(f"{d[4:6]}/{d[6:8]}" for d in SENSITIVITY_EXCLUDE_DATES)
    print(f"  [비 유무별] 기본 = {days} 제외")
    stat_header()
    stat_line("    비 옴 (rain > 0)",
              delay_stats([r["delay_min"] for r in excluded if r["rain"] > 0]))
    stat_line("    비 안 옴 (rain = 0)",
              delay_stats([r["delay_min"] for r in excluded if r["rain"] <= 0]))
    stat_line(f"    참고: 비 옴 ({days} 포함)",
              delay_stats([r["delay_min"] for r in rain_known if r["rain"] > 0]))
    stat_line(f"    참고: 비 안 옴 ({days} 포함)",
              delay_stats([r["delay_min"] for r in rain_known if r["rain"] <= 0]))

    # ── 비 × 시간대 교란 확인 ──
    # 목적: "비 효과"가 사실은 "비 온 편이 지연 많은 시간대(14시 등)에 몰려서" 생긴
    # 착시인지 보는 것. 시간대를 고정하고 비교해도 배수가 살아 있으면 착시가 아니다.
    print(f"  [시간대별 비 효과] 기본 = {days} 제외, 마지막 열만 포함")
    hourband_header()
    for label, lo, hi in HOUR_BANDS:
        band = [r for r in rain_known if lo <= int(r["hh"][8:10]) <= hi]
        band_ex = [r for r in band if r["hh"][:8] not in SENSITIVITY_EXCLUDE_DATES]
        hourband_row(
            label,
            [r["delay_min"] for r in band if r["rain"] > 0],
            [r["delay_min"] for r in band if r["rain"] <= 0],
            [r["delay_min"] for r in band_ex if r["rain"] > 0],
            [r["delay_min"] for r in band_ex if r["rain"] <= 0],
        )

    # 시간대 보정: 비 그룹의 '시(hour)'별 편수 구성에, 안 옴 그룹의 시간별 D15를
    # 가중평균해서 "비가 전혀 지연에 영향이 없고 시간대 구성 차이만 있었다면" 나왔을
    # D15를 구한다. 이 값이 실제 비 그룹 D15보다 많이 낮으면, 시간대 착시가 아니라
    # 비 자체가 지연을 늘린다는 뜻이다.
    # 기본 수치와 맞추려고 민감도 날짜를 뺀 편(excluded)으로 계산한다.
    dry_hour_total, dry_hour_d15 = {}, {}
    for r in excluded:
        if r["rain"] is not None and r["rain"] <= 0:
            h = int(r["hh"][8:10])
            dry_hour_total[h] = dry_hour_total.get(h, 0) + 1
            if r["delay_min"] >= D15_MIN:
                dry_hour_d15[h] = dry_hour_d15.get(h, 0) + 1

    rainy_all = [r for r in excluded if r["rain"] > 0]
    weighted_sum, weighted_n = 0.0, 0
    for r in rainy_all:
        h = int(r["hh"][8:10])
        if dry_hour_total.get(h):
            weighted_sum += dry_hour_d15.get(h, 0) / dry_hour_total[h]
            weighted_n += 1
    expected = 100.0 * weighted_sum / weighted_n if weighted_n else None
    actual = d15_rate([r["delay_min"] for r in rainy_all])
    row(f"시간대 보정: 기대 vs 실제 D15 ({days} 제외)",
        f"{expected:.1f}% vs {actual:.1f}%" if expected is not None and actual is not None
        else "⚠ 데이터 부족")

    # 비 온 날짜 수: 편수(711편)가 많아 보여도 실제로는 며칠 안 되는 비에 몰려 있을 수
    # 있어서, 표본이 '며칠 치'인지를 따로 보여준다.
    rain_dates = {r["hh"][:8] for r in excluded if r["rain"] > 0}
    rain_dates_all = {r["hh"][:8] for r in rain_known if r["rain"] > 0}
    row(f"비 온 날짜 수 ({days} 제외)", f"{len(rain_dates)}일 (포함 {len(rain_dates_all)}일)")

    # 결항률: 결항한 편은 도착 시각이 없어 위 지연 표에 안 들어가므로 따로 센다.
    # 분모는 상태가 기록된 편 전체(빈 상태 = 아직 안 온 편·중복 유령 행은 제외, BACKLOG 3번).
    # 날씨는 위와 같이 '계획 시각의 정시 관측'에 붙인다.
    # 그룹 크기가 18배쯤 달라 건수끼리 비교하면 안 되므로, 결항률과 그 배수로 비교한다.
    # 비 효과 기본값과 맞춰 민감도 날짜를 뺀 값이 기본이고, 포함 배수는 참고로 둔다.
    def cancel_rates(exclude):
        marks = ",".join("?" * len(exclude)) if exclude else "''"
        return {r["grp"]: r for r in conn.execute(f"""
            WITH base AS (
                SELECT substr(scheduled_dt, 1, 10) AS hh, status
                FROM flights
                WHERE io_type = 'I' AND status IS NOT NULL AND status != '' AND length(scheduled_dt) = 12
                  AND substr(scheduled_dt, 1, 8) NOT IN ({marks})
            )
            SELECT CASE WHEN w.rain > 0 THEN 'rain' ELSE 'dry' END   AS grp,
                   COUNT(*)                                          AS n,
                   SUM(b.status = '결항')                             AS cancelled,
                   SUM(b.status = '사전결항')                         AS pre_cancelled
            FROM base b
            JOIN weather w
              ON w.stn_id = '{WEATHER_STN}' AND substr(w.obs_time, 1, 10) = b.hh
            WHERE w.rain IS NOT NULL
            GROUP BY grp
        """, tuple(exclude))}

    def rate(r, col):
        return None if r is None or r["n"] == 0 else 100.0 * r[col] / r["n"]

    def ratio_txt(grp, col):
        a, b = rate(grp.get("rain"), col), rate(grp.get("dry"), col)
        return f"{a / b:.1f}배" if (a is not None and b) else "-"

    cancel = cancel_rates(SENSITIVITY_EXCLUDE_DATES)
    cancel_all = cancel_rates(())
    print(f"  [비 유무별 결항률] 분모 = 상태가 기록된 편, 기본 = {days} 제외")
    print("  " + _ljust("", 30) + _rjust("분모", 10) + _rjust("결항률", 16) + _rjust("사전결항률", 16))
    for key, label in (("rain", "    비 옴 (rain > 0)"), ("dry", "    비 안 옴 (rain = 0)")):
        r = cancel.get(key)
        if r is None or r["n"] == 0:
            print("  " + _ljust(label, 30) + "⚠ 데이터 부족")
        else:
            print("  " + _ljust(label, 30)
                  + _rjust(f"{r['n']:,}편", 10)
                  + _rjust(f"{rate(r, 'cancelled'):.2f}% ({r['cancelled']:,})", 16)
                  + _rjust(f"{rate(r, 'pre_cancelled'):.2f}% ({r['pre_cancelled']:,})", 16))
    print("  " + _ljust("    배수 (비 옴 ÷ 안 옴)", 30) + _rjust("", 10)
          + _rjust(ratio_txt(cancel, "cancelled"), 16) + _rjust(ratio_txt(cancel, "pre_cancelled"), 16))
    print("  " + _ljust(f"    참고: 배수 ({days} 포함)", 30) + _rjust("", 10)
          + _rjust(ratio_txt(cancel_all, "cancelled"), 16) + _rjust(ratio_txt(cancel_all, "pre_cancelled"), 16))
    # 사전결항은 보통 며칠 전에 확정돼서, 계획 시각의 날씨를 보고 정한 게 아닐 가능성이 크다.
    print("    (참고: 사전결항은 날씨 인과 약함 — 며칠 전 확정되는 경우가 많음)")

    # ── 비 올 때 결항의 날짜별 분포 ──
    # 결항 편수가 적어서, 한두 날의 사건(폭우·태풍 등)에 몰려 있으면 위 결항률 배수는
    # '편 단위로 독립'이라는 가정이 깨진다. 그래서 편수와 함께 '사건 일수'를 보여준다.
    # 날씨와 엮을 땐 당일 결항만 의미 있어서 사전결항은 뺀다. 민감도 날짜도 포함해 전부 센다.
    by_date = conn.execute(f"""
        SELECT substr(f.scheduled_dt, 1, 8) AS ymd, COUNT(*) AS n
        FROM flights f
        JOIN weather w
          ON w.stn_id = '{WEATHER_STN}' AND substr(w.obs_time, 1, 10) = substr(f.scheduled_dt, 1, 10)
        WHERE f.io_type = 'I' AND f.status = '결항' AND length(f.scheduled_dt) = 12 AND w.rain > 0
        GROUP BY ymd
        ORDER BY n DESC, ymd
    """).fetchall()
    total_rc = sum(r["n"] for r in by_date)
    print(f"  [비 올 때 결항(당일)의 날짜별 분포] {days} 포함")
    if total_rc == 0:
        print("    ⚠ 데이터 부족")
    else:
        top = by_date[:RAIN_CANCEL_TOP_DAYS]
        top_n = sum(r["n"] for r in top)
        row("    결항 편수 / 사건 일수", f"{total_rc:,}편 / {len(by_date)}일")
        row("    많은 날", ", ".join(f"{fmt_ymd(r['ymd'])} {r['n']}편" for r in top))
        share = 100.0 * top_n / total_rc
        row(f"    상위 {len(top)}일 비중", f"{share:.0f}%")
        if share >= RAIN_CANCEL_CLUSTER_PCT:
            print(f"    → 결항이 며칠에 몰려 있다. 결항률 배수는 '{total_rc}편'이 아니라 "
                  f"'{len(by_date)}일의 사건'으로 읽어야 한다.")

    print("  [시정 구간별]")
    stat_header()
    for i, (name, low, high) in enumerate(VIS_BINS):
        label = f"    {name} ({fmt_range_km(low, high)})"
        stat_line(label, delay_stats([r["delay_min"] for r in matched
                                      if r["visibility"] is not None and r["bucket"] == i]))


# ── 6. 이상치 ──────────────────────────────────────────────
def brief_outliers(conn):
    section(f"6. 이상치 — 최근 {OUTLIER_DAYS}일 {OUTLIER_MIN}분+ 지연 (계획 시각 KST)")
    # scheduled_dt가 KST라 기준 날짜도 KST로 잡는다.
    cutoff = (kstnow() - timedelta(days=OUTLIER_DAYS)).strftime("%Y%m%d")
    rows = conn.execute(f"""
        WITH base AS (
            SELECT flight_id, airline, scheduled_dt, {DELAY_EXPR} AS delay_min
            FROM flights
            WHERE {BASE_WHERE} AND substr(scheduled_dt, 1, 8) >= ?
        )
        SELECT * FROM base
        WHERE delay_min >= {OUTLIER_MIN}
        ORDER BY delay_min DESC
        LIMIT 10
    """, (cutoff,)).fetchall()
    if not rows:
        print(f"  ✅ 최근 {OUTLIER_DAYS}일 {OUTLIER_MIN}분+ 지연 없음")
        return
    for r in rows:
        print("  " + _ljust(r["flight_id"] or "-", 10)
              + _ljust(r["airline"] or "-", 14)
              + _ljust(fmt_dt12(r["scheduled_dt"]), 18)
              + _rjust(f"+{r['delay_min']:.0f}분", 8))


def main():
    # DB가 없을 때 sqlite3.connect를 하면 빈 파일이 새로 생겨버리므로 먼저 확인한다.
    if not DB_PATH.exists():
        print(f"❌ DB 파일이 없습니다: {DB_PATH}")
        sys.exit(1)

    print("=" * 50)
    print(f"  데이터 분석 브리핑  (KST {kstnow():%Y-%m-%d %H:%M})")
    print("=" * 50)

    conn = get_conn()
    try:
        # 한 섹션에서 에러가 나도 나머지 섹션은 계속 보여주기 위해 하나씩 감싼다.
        for fn in (brief_coverage, brief_delay_summary, brief_airline,
                   brief_hourly, brief_weather_join, brief_outliers):
            try:
                fn(conn)
            except Exception as e:
                print(f"  ❌ 오류 ({fn.__name__}): {e}")
    finally:
        conn.close()
    print()


if __name__ == "__main__":
    main()
