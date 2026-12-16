"""
net.py - 공공 API(GET) 호출 공통 규칙

collect.py(공항공사)와 weather.py(기상청)가 같이 쓴다.
  - 타임아웃: 연결(TLS 포함) 10초, 연결된 뒤 응답 읽기 30초로 따로 건다.
    예전엔 하나의 timeout=60이라 서버가 안 받아도 60초씩 기다렸다.
  - 재시도: 실패하면 1초 → 5초 → 15초 쉬고 다시 (최대 4번 시도).
    매번 ±20% 지터를 섞어서, 서버가 회복되는 순간에 요청이 몰리지 않게 한다.
    첫 재시도를 1초로 짧게 둔 이유(12/14 진단): 게이트웨이가 연결의 35~40%를 10초쯤 붙잡았다가
    끊는데, 끊김은 연결마다 따로 일어나서 바로 다시 연결하면 대부분 붙는다. 길게 쉬어 봐야 시간만 쓴다.
    서버가 통째로 죽은 경우는 2·3번째 재시도(5·15초)와 시간 예산이 막는다.
  - 시간 예산(Deadline): 외부 cron이 30분마다 돌리므로 한 회차가 너무 길어지면 안 된다.
    남은 예산으로 '한 번 더 시도(최대 40초)'를 못 하면 기다리지 않고 바로 포기한다.

재시도 대상: 연결 실패·타임아웃·SSL 끊김·응답 도중 끊김(RemoteDisconnected 등),
HTTP 5xx와 429. 그 밖의 HTTP 4xx는 다시 해도 같으므로 바로 실패시킨다.
주의: URL에 인증키가 들어 있으므로 로그에는 URL을 찍지 않는다.
"""

import http.client
import random
import time
import urllib.error
import urllib.request

CONNECT_TIMEOUT = 10                     # 초: TCP 연결 + TLS 핸드셰이크
READ_TIMEOUT = 30                        # 초: 연결된 뒤 응답을 기다리는/읽는 한 번의 대기
ATTEMPT_MAX_SEC = CONNECT_TIMEOUT + READ_TIMEOUT
BACKOFF_SEC = (1, 5, 15)                 # 1·2·3번째 실패 뒤 쉬는 시간
JITTER = 0.2                             # ±20%
MAX_ATTEMPTS = len(BACKOFF_SEC) + 1      # 4번


class Deadline:
    """회차(또는 한 엔드포인트)에 쓸 수 있는 시간. None이면 제한 없음."""

    def __init__(self, seconds):
        self.end = None if seconds is None else time.monotonic() + seconds

    def left(self):
        return float("inf") if self.end is None else self.end - time.monotonic()


class _SplitTimeoutHTTPSConnection(http.client.HTTPSConnection):
    """연결은 timeout(=CONNECT_TIMEOUT)으로, 연결 뒤 읽기는 READ_TIMEOUT으로."""

    def connect(self):
        super().connect()
        self.sock.settimeout(READ_TIMEOUT)


class _SplitTimeoutHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_SplitTimeoutHTTPSConnection, req, context=self._context)


# 프록시·리다이렉트 처리 등 urllib 기본 동작은 그대로 두고 HTTPS 연결만 바꾼다.
_opener = urllib.request.build_opener(_SplitTimeoutHTTPSHandler)

# 재시도할 통신 에러. URLError·TimeoutError·ConnectionError·SSLError는 모두 OSError 계열이고,
# RemoteDisconnected·IncompleteRead 등은 http.client.HTTPException 계열이다.
RETRYABLE = (OSError, http.client.HTTPException)


def _retryable_http(e):
    return e.code >= 500 or e.code == 429


def get_text(url, label, deadline=None, headers=None):
    """url을 GET해서 본문(str)을 돌려준다. 규칙은 파일 맨 위 설명 참고.

    label: 로그에 찍을 이름 (예: "arrivals page 3"). URL은 찍지 않는다.
    deadline: Deadline 또는 None. 예산이 모자라면 마지막 에러를 그대로 던진다.
    """
    deadline = deadline or Deadline(None)
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})

    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt == 1 and deadline.left() < ATTEMPT_MAX_SEC:
            raise TimeoutError(label + ": 시간 예산을 다 써서 호출하지 않음")
        t0 = time.monotonic()
        try:
            with _opener.open(req, timeout=CONNECT_TIMEOUT) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:      # URLError(OSError)보다 먼저 잡아야 한다
            if not _retryable_http(e):
                raise
            err = e
        except RETRYABLE as e:
            err = e

        # 몇 초 만에 실패했는지도 남긴다 (10초 끊김인지, 즉시 거절인지 가르려고)
        print("[retry] " + label + " attempt " + str(attempt) + " failed after "
              + format(time.monotonic() - t0, ".1f") + "s: " + type(err).__name__ + ": " + str(err))
        if attempt == MAX_ATTEMPTS:
            raise err
        wait = BACKOFF_SEC[attempt - 1] * random.uniform(1 - JITTER, 1 + JITTER)
        if deadline.left() < wait + ATTEMPT_MAX_SEC:
            print("[retry] " + label + ": 시간 예산 부족으로 재시도 중단")
            raise err
        time.sleep(wait)
