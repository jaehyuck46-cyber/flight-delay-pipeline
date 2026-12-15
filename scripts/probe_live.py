"""임시: collect-resilience 코드로 실제 API를 받아 보기만 한다 (DB 저장 없음)."""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import collect
for label, url in (("arrivals", collect.BASE_URL), ("departures", collect.DEPART_URL)):
    t = time.monotonic()
    try:
        f = collect.fetch_all(url, label)
        print(f"[live] {label} FULL {len(f)} rows in {time.monotonic()-t:.0f}s", flush=True)
    except collect.PartialFetch as p:
        print(f"[live] {label} PARTIAL {len(p.flights)}/{p.total_count} in {time.monotonic()-t:.0f}s: {p}", flush=True)
    except Exception as e:
        print(f"[live] {label} FAIL in {time.monotonic()-t:.0f}s: {type(e).__name__}: {e}", flush=True)
