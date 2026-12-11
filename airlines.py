"""
airlines.py — 항공사 이름(한글) → IATA 코드 매핑 (v1.1 3단계)

API의 airline 칸은 한글 이름만 오고, 같은 회사가 이름을 바꾸면 집계가 둘로 쪼개진다.
(예: 티웨이항공 ~9/16 → 트리니티항공 9/11~, 둘 다 IATA TW)
그래서 항공사별 집계는 airlines.csv로 IATA 코드를 붙여 IATA 기준으로 묶는다.

- airlines.csv에 없는 새 이름은 원래 이름 그대로 한 그룹이 된다 (집계에서 빠지지 않음).
  새 항공사가 보이면 airlines.csv에 한 줄 추가하면 된다.
"""

import csv
from pathlib import Path

CSV_PATH = Path(__file__).parent / "airlines.csv"
UNKNOWN = "(미상)"


def load_airlines():
    """{한글 이름: (IATA, 표시 이름)} 딕셔너리."""
    with open(CSV_PATH, encoding="utf-8", newline="") as f:
        return {r["airline"]: (r["iata"], r["display_name"]) for r in csv.DictReader(f)}


_MAP = None


def airline_label(name):
    """집계용 표시 이름. 같은 IATA는 같은 이름이 된다. 매핑에 없으면 원래 이름."""
    global _MAP
    if _MAP is None:
        _MAP = load_airlines()
    if not name:
        return UNKNOWN
    return _MAP.get(name, (None, name))[1]


def attach_airline_map(conn):
    """SQL에서 JOIN할 수 있게 연결에 임시 테이블 airline_map을 만든다 (DB 파일은 안 바뀜)."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS airline_map "
                 "(airline TEXT PRIMARY KEY, iata TEXT, display_name TEXT)")
    conn.execute("DELETE FROM airline_map")
    conn.executemany("INSERT INTO airline_map VALUES (?,?,?)",
                     [(k, v[0], v[1]) for k, v in load_airlines().items()])


# SQL에서 flights 별칭 없이 쓰는 그룹 키·표시 이름. airline_map을 m으로 LEFT JOIN한 뒤 사용.
SQL_GROUP_KEY = "COALESCE(m.iata, flights.airline)"
SQL_LABEL = "COALESCE(m.display_name, NULLIF(flights.airline, ''))"
SQL_JOIN = "LEFT JOIN airline_map m ON m.airline = flights.airline"
