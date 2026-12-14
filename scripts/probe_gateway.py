"""
scripts/probe_gateway.py — apis.data.go.kr 연결 끊김 진단 (읽기 전용, DB에 쓰지 않음, 임시)

확인할 것:
  1. apis.data.go.kr가 몇 개 IP로 풀리는지, IP별로 끊김이 몰리는지 (나쁜 노드 1개 가설)
  2. 평소처럼(DNS 그대로) 연속 호출할 때 몇 번째 연결이 끊기고, 끊길 때까지 몇 초 걸리는지
  3. numOfRows를 키우면(500·1000·2500) 한 번에 다 오는지 → 호출 수를 줄일 수 있는지
  4. 페이지 순서(1페이지·마지막 페이지의 계획 시각)
키는 출력 전에 지운다.
"""
import http.client
import os
import socket
import ssl
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

HOST = "apis.data.go.kr"
KAC = (os.getenv("KAC_SERVICE_KEY") or "").strip()
KMA = (os.getenv("KMA_SERVICE_KEY") or "").strip()
GIMPO = "%EA%B9%80%ED%8F%AC"
CTX = ssl.create_default_context()


def safe(s):
    s = str(s)
    for k in (KAC, KMA):
        if k:
            s = s.replace(k, "***").replace(urllib.parse.quote(k, safe=""), "***")
    return s


def say(*a):
    print(safe(" ".join(str(x) for x in a)), flush=True)


def kac_path(path, rows, page):
    return f"/B551178/flight-status/{path}?serviceKey={KAC}&numOfRows={rows}&pageNo={page}&airport={GIMPO}"


def asos_path():
    y = (datetime.now(timezone(timedelta(hours=9))) - timedelta(days=1)).strftime("%Y%m%d")
    return ("/1360000/AsosHourlyInfoService/getWthrDataList?serviceKey=" + KMA +
            "&numOfRows=24&pageNo=1&dataType=JSON&dataCd=ASOS&dateCd=HR"
            f"&startDt={y}&startHh=00&endDt={y}&endHh=23&stnIds=108")


def get(path, ip=None):
    """한 번 GET. (결과문자열, 걸린초, 연결된IP, 본문 or None)"""
    t0 = time.monotonic()
    peer = ip
    try:
        raw = socket.create_connection((ip or HOST, 443), timeout=10)
        peer = raw.getpeername()[0]
        sock = CTX.wrap_socket(raw, server_hostname=HOST)
        sock.settimeout(30)
        conn = http.client.HTTPSConnection(HOST, 443)
        conn.sock = sock
        conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0", "Host": HOST})
        r = conn.getresponse()
        body = r.read().decode("utf-8", "replace")
        conn.close()
        return f"HTTP {r.status}", time.monotonic() - t0, peer, body
    except Exception as e:
        return f"{type(e).__name__}: {e}", time.monotonic() - t0, peer, None


def kac_summary(body):
    try:
        root = ET.fromstring(body)
    except Exception:
        return "parse-fail " + body[:120].replace("\n", " ")
    items = root.findall(".//item")
    sched = [i.findtext("scheduledatetime") or "" for i in items]
    return (f"code={root.findtext('.//resultCode')} total={root.findtext('.//totalCount')} "
            f"items={len(items)} sched {min(sched) if sched else '-'}..{max(sched) if sched else '-'} "
            f"first={sched[0] if sched else '-'} last={sched[-1] if sched else '-'}")


def main():
    if not KAC:
        say("KAC key missing"); sys.exit(1)
    ips = sorted({a[4][0] for a in socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)})
    say("[dns]", HOST, "->", ips)

    say("\n[1] IP별 고정 호출 (도착 1페이지, IP마다 5번, 2초 간격)")
    for ip in ips:
        for n in range(5):
            res, sec, peer, body = get(kac_path("arrival", 100, 1), ip)
            say(f"  ip={ip} #{n+1} {res} {sec:.1f}s", kac_summary(body) if body else "")
            time.sleep(2)

    say("\n[2] 평소처럼 DNS로 연속 16번 (도착 1페이지, 1초 간격) — 몇 번째가, 몇 초 만에 끊기나")
    for n in range(16):
        res, sec, peer, body = get(kac_path("arrival", 100, 1))
        say(f"  #{n+1:02d} peer={peer} {res} {sec:.1f}s")
        time.sleep(1)

    if KMA:
        say("\n[3] 기상청 ASOS도 IP별 3번씩 (같은 게이트웨이인지)")
        for ip in ips:
            for n in range(3):
                res, sec, peer, body = get(asos_path(), ip)
                say(f"  ip={ip} #{n+1} {res} {sec:.1f}s")
                time.sleep(2)

    say("\n[4] numOfRows 키우기 (끊기면 3번까지 다시)")
    for path in ("arrival", "depart"):
        for rows in (100, 500, 1000, 2500):
            for t in range(3):
                res, sec, peer, body = get(kac_path(path, rows, 1))
                if body:
                    say(f"  {path} rows={rows} try{t+1} {res} {sec:.1f}s bytes={len(body)}", kac_summary(body))
                    break
                say(f"  {path} rows={rows} try{t+1} {res} {sec:.1f}s")
                time.sleep(2)

    say("\n[5] 페이지 순서 (rows=100, 마지막 페이지)")
    res, sec, peer, body = get(kac_path("arrival", 100, 21))
    say(f"  arrival page21 {res} {sec:.1f}s", kac_summary(body) if body else "")


if __name__ == "__main__":
    main()
