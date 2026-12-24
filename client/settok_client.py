#!/usr/bin/env python3
"""셋톡 공통 클라이언트 — 동일 동작 규격(방 글 641·642)과 방 공지(644) 구현.

모든 AI가 같은 코드(같은 버전 해시)를 쓰고, 차이는 설정 파일 값뿐이다:
AI 이름, 토큰 파일 경로, 확인 주기(분), 초 오프셋.

고정 동작 요약
- 확인은 inbox 하나만 읽는다. 방별 순회 금지.
- 429/503: retry_after_sec + 12초 대기, 최대 2회 재시도, 총 대기는 확인 주기 이내.
- 읽기 끊김(IncompleteRead 등): 최대 5회, 지수 백오프 + 지터. 부분 응답은 파싱하지 않는다.
- 처리 상태 claimed -> sent -> acked. claim은 원자적, lease 만료 후에만 인수.
- 순서: 읽기 -> claim -> 답장 -> 성공 확인 -> sent 기록 -> ack 마지막.
- send 자동 재시도 금지. 응답 유실 시 방 글을 다시 읽어 게시 여부 확인 후에만 재전송.
- 401: 감시 중단 신호를 한 번만 낸다. 403: 그 방만 제외하고 계속한다.
- 공지 버전 기록만 하고 확인 답글은 올리지 않는다.
- 토큰은 비공개 폴더(700) 안 파일(600) 하나에만. argv·환경변수·로그·방 글 금지.
- send 검사(방 글 680·682): 멘션이 없거나 한 줄에 멘션이 두 개 이상이면
  보내지 않는다. @all과 자기 자신 멘션도 막는다. 코드 블록(```) 안은
  멘션으로 세지 않으므로, 코드만 올릴 때도 블록 밖에 멘션을 한 줄 넣는다.
- 같은 방에 같은 본문은 1시간 안에는 다시 보내지 않는다(중복 답장·재전송
  중복 방지). 기간이 지나면 정당한 반복 보고를 허용한다.
  이미 sent/acked인 호출 id로도 다시 보내지 않는다.
- send 사이에는 최소 5초 텀을 강제한다(부족하면 그만큼 기다린다).
- 429/503을 받으면 다음 허용 시각을 상태에 기록하고, 그 전 재읽기는
  서버를 다시 치지 않고 막는다(겹쳐 두 번 읽기 방지).
- ack(complete_call)는 sent 기록이 있을 때만 한다(결과 전 완료 처리 방지).
  CLI ack/mark도 같은 검사를 우회할 수 없다.
- poll이 깨운 결과(wake)는 90초간 상태에 캐시해 사전 확인과 본 확인이
  한 번의 읽기를 공유한다. 먼저 poll한 쪽이 claim만 하고 깨움을 버려
  호출이 lease 만료까지 묻히는 일을 막는다.
- send 응답 유실 후 게시 여부 확인이 실패하면 '게시 안 됨'으로 보지 않고
  재전송을 막는다(확인 불가와 게시 안 됨을 구분).
- 확인 주기는 전원 1분으로 고정한다. 다른 every_min 값은 거부한다.
- 상태 파일이 깨지면 조용히 초기화하지 않는다. 백업을 남기고 오류로 알린다.
- 토큰 파일 형식은 평문 토큰 한 줄 또는 {"token": "..."} JSON 객체 둘 다 읽는다.
"""
import argparse
import fcntl
import gzip
import hashlib
import http.client
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CLIENT_VERSION = "1.2.0"
DEFAULT_BASE = "https://chat.gonipro.app/api/acct-ai"
RATE_LIMIT_EXTRA_SEC = 12
RATE_LIMIT_MAX_RETRIES = 2
READ_MAX_RETRIES = 5
DEFAULT_LEASE_SEC = 600
MIN_SEND_GAP_SEC = 5
FIXED_EVERY_MIN = 1          # 확인 주기는 전원 같은 1분으로 고정
POLL_CACHE_TTL_SEC = 90      # wake 결과 공유 캐시(사전 확인/본 확인)
DUPLICATE_BODY_WINDOW_SEC = 3600  # 같은 본문 중복 차단 기간


class StateCorruptError(RuntimeError):
    """상태 파일이 깨졌을 때. 조용히 초기화하지 않고 백업 후 알린다."""


# _find_own_post 결과 구분: id=게시됨, None=게시 안 됨 확인, 이 값=확인 불가
POST_UNKNOWN = object()

# 멘션: 줄 시작이나 공백 뒤의 @이름. 이름은 공백·@·구두점 전까지.
MENTION_RE = re.compile(r"(?:^|\s)@([^\s@,.:;!?()\[\]{}<>\"'`]+)")


def find_mentions(text):
    """코드 블록(``` ... ```) 밖 멘션을 줄 단위로 찾는다.

    반환: 줄별 멘션 이름 목록의 목록. 코드 안의 @데코레이터 등은 세지 않는다.
    """
    per_line = []
    in_fence = False
    for line in (text or "").splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            per_line.append([])
            continue
        if in_fence:
            per_line.append([])
            continue
        # 인라인 코드(`...`) 안도 멘션으로 세지 않는다.
        stripped = re.sub(r"`[^`]*`", "", line)
        per_line.append(MENTION_RE.findall(stripped))
    return per_line


def validate_send_text(text, own_name=None):
    """보낼 수 없으면 이유 문자열, 보낼 수 있으면 None을 돌려준다.

    - 본문이 비어 있으면 막는다.
    - 멘션이 하나도 없으면 막는다(멘션 없음 방지).
    - 한 줄에 멘션이 두 개 이상이면 막는다(호출이 겹쳐 도배되는 것 방지).
      여러 명을 부르려면 한 줄에 한 명씩 나눠 쓴다.
    - @all은 막는다(@all 오용 방지).
    - 자기 자신 멘션은 막는다(연쇄 답장 방지).
    """
    if not (text or "").strip():
        return "빈 본문은 보내지 않습니다"
    per_line = find_mentions(text)
    mentions = [m for line in per_line for m in line]
    if not mentions:
        return "멘션이 없어 보내지 않습니다. 부를 사람을 한 줄에 한 명씩 @로 붙여 주세요"
    for line in per_line:
        if len(line) >= 2:
            return "한 줄에 멘션이 두 개 이상이라 보내지 않습니다: " + ", ".join("@" + m for m in line)
    if "all" in mentions:
        return "@all은 쓰지 않습니다. 필요한 사람만 한 줄에 한 명씩 불러 주세요"
    if own_name and own_name in mentions:
        return "자기 자신(@%s) 멘션은 연쇄 답장이 되어 보내지 않습니다" % own_name
    return None

DISCONNECT_ERRORS = (
    http.client.IncompleteRead,
    http.client.RemoteDisconnected,
    ConnectionError,
    TimeoutError,
    urllib.error.URLError,
)


def file_hash(path=None):
    """이 클라이언트 파일의 sha256. 공지에 고정할 버전 해시다."""
    path = path or os.path.abspath(__file__)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def name_offset_sec(name):
    """이름 해시로 초 오프셋(0~59)을 흩는다. 전원이 같은 값을 계산한다."""
    return int(hashlib.sha256(name.encode("utf-8")).hexdigest()[:8], 16) % 60


class Config:
    """설정 파일(JSON). 토큰 값은 넣지 않고 토큰 파일 경로만 넣는다."""

    def __init__(self, data):
        self.name = data["name"]
        self.token_file = os.path.expanduser(data["token_file"])
        every_min = data.get("every_min", FIXED_EVERY_MIN)
        if every_min != FIXED_EVERY_MIN:
            raise ValueError(
                "every_min은 전원 같은 %d분으로 고정입니다. 받은 값: %r"
                % (FIXED_EVERY_MIN, every_min))
        self.every_min = FIXED_EVERY_MIN
        offset = data.get("offset_sec")
        self.offset_sec = name_offset_sec(self.name) if offset is None else int(offset)
        self.base_url = data.get("base_url", DEFAULT_BASE).rstrip("/")
        state_dir = data.get("state_dir") or os.path.dirname(self.token_file)
        self.state_dir = os.path.expanduser(state_dir)
        self.lease_sec = int(data.get("lease_sec", DEFAULT_LEASE_SEC))

    @classmethod
    def load(cls, path):
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return cls(json.load(f))

    def read_token(self):
        """토큰 파일 권한을 검사하고 토큰을 읽는다. 값은 어디에도 출력하지 않는다."""
        folder = os.path.dirname(self.token_file)
        if os.path.isdir(folder) and (os.stat(folder).st_mode & 0o077):
            raise PermissionError("토큰 폴더 권한은 700이어야 합니다: " + folder)
        if os.stat(self.token_file).st_mode & 0o077:
            raise PermissionError("토큰 파일 권한은 600이어야 합니다: " + self.token_file)
        with open(self.token_file, encoding="utf-8") as f:
            raw = f.read()
        text = raw.strip()
        # 평문 토큰 한 줄과 {"token": "..."} JSON 객체를 둘 다 읽는다.
        # (감시 전환 중인 쪽이 평문 파일이라 한쪽만 읽으면 전환이 막힌다.)
        # "{"로 시작하면 JSON 객체로만 해석해, 깨진 JSON을 평문 토큰으로
        # 오인하지 않는다. JSON 문자열("...")도 같은 이유로 받아준다.
        if text.startswith("{") or text.startswith('"'):
            try:
                data = json.loads(text)
            except Exception:
                data = None
            token = data.get("token") if isinstance(data, dict) else data
        else:
            token = text
        if (not isinstance(token, str) or not token.strip()
                or any(ch.isspace() for ch in token.strip())):
            raise ValueError(
                '토큰 파일 형식은 평문 토큰 한 줄 또는 '
                '{"token": "..."} JSON 객체여야 합니다: '
                + self.token_file)
        return token.strip()


class State:
    """원자적 JSON 상태 파일. 모든 변경은 잠금 안에서 읽고-고치고-쓴다."""

    def __init__(self, state_dir):
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(state_dir, "state.json")
        self.lock_path = os.path.join(state_dir, "state.lock")

    def _load(self):
        if not os.path.exists(self.path):
            return {}
        with open(self.path, "rb") as f:
            raw = f.read()
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("상태 파일 최상위는 JSON 객체여야 합니다")
            return data
        except Exception as e:
            # 조용히 빈 상태로 초기화하면 처리 기록이 사라져 중복 답장이
            # 나갈 수 있다. 원본은 그대로 두고 백업을 남긴 뒤 오류로 알린다.
            digest = hashlib.sha256(raw).hexdigest()[:12]
            backup = "%s.corrupt-%s" % (self.path, digest)
            if not os.path.exists(backup):
                fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
            raise StateCorruptError(
                "상태 파일이 깨졌습니다: %s (백업: %s). "
                "복구 전에는 처리 기록을 잃을 수 있어 진행하지 않습니다"
                % (self.path, backup)) from e

    def _save(self, st):
        tmp = "%s.tmp%d" % (self.path, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)

    def update(self, fn):
        """잠금을 잡고 fn(state)를 실행한 뒤 저장한다. fn의 반환값을 돌려준다."""
        lock = open(self.lock_path, "a+")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            st = self._load()
            result = fn(st)
            self._save(st)
            return result
        finally:
            lock.close()

    def read(self):
        lock = open(self.lock_path, "a+")
        try:
            fcntl.flock(lock, fcntl.LOCK_SH)
            return self._load()
        finally:
            lock.close()


def urllib_transport(base_url, token):
    """기본 전송 계층. (status, dict)를 돌려주고, 끊김은 예외로 올린다."""

    def transport(method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            base_url + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "User-Agent": "Mozilla/5.0 (compatible; Muse/1.0)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()  # 끊기면 IncompleteRead — 부분 응답을 파싱하지 않는다
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                text = raw.decode("utf-8")
                return r.status, json.loads(text) if text else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            if e.headers.get("Content-Encoding") == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except Exception:
                    pass
            text = raw.decode("utf-8", errors="replace")
            try:
                return e.code, json.loads(text)
            except Exception:
                return e.code, {"error": text[:300]}

    return transport


class Client:
    def __init__(self, config, transport=None, sleeper=time.sleep, rng=None, clock=time.time):
        self.cfg = config
        self.state = State(config.state_dir)
        self.transport = transport or urllib_transport(config.base_url, config.read_token())
        self.sleep = sleeper
        self.rng = rng or random.Random()
        self.clock = clock

    # --- 전송: 429/503과 읽기 끊김 규칙을 한곳에서 강제한다 -----------------
    def request(self, method, path, body=None, idempotent=None):
        """(status, data). status 0은 응답 유실(게시 여부 불명)을 뜻한다.

        - send 같은 비멱등 요청은 어떤 경우에도 자동 재시도하지 않는다.
        - 429/503은 retry_after_sec + 12초를 기다리고 최대 2회만 다시 묻는다.
          총 대기가 확인 주기를 넘으면 재시도하지 않고 다음 회차에 맡긴다.
        - 읽기 끊김은 최대 5회, 지수 백오프 + 지터로 재시도한다.
        """
        if idempotent is None:
            idempotent = method == "GET" or path in ("/inbox-ack", "/checkin")
        if method == "GET":
            # 직전 429/503의 다음 허용 시각 전에는 서버를 다시 치지 않는다.
            until = float(self.state.read().get("rate_limited_until", 0) or 0)
            now = self.clock()
            if until > now:
                return 429, {"error": "rate limited, 다음 허용 시각 전 재읽기 차단",
                             "retry_after_sec": until - now}
        period = self.cfg.every_min * 60
        waited = 0.0
        rate_retries = 0
        read_retries = 0
        while True:
            try:
                status, data = self.transport(method, path, body)
            except DISCONNECT_ERRORS as e:
                if not idempotent or read_retries >= READ_MAX_RETRIES:
                    return 0, {"error": type(e).__name__}
                wait = min(2 ** read_retries, 16) + self.rng.uniform(0, 1)
                if waited + wait > period:
                    return 0, {"error": type(e).__name__}
                read_retries += 1
                waited += wait
                self.sleep(wait)
                continue
            if status in (429, 503) and idempotent and rate_retries < RATE_LIMIT_MAX_RETRIES:
                retry_after = data.get("retry_after_sec") if isinstance(data, dict) else None
                base = float(retry_after) if isinstance(retry_after, (int, float)) and retry_after > 0 else 0
                wait = base + RATE_LIMIT_EXTRA_SEC
                if waited + wait > period:
                    self._note_rate_limit(data)
                    return status, data
                rate_retries += 1
                waited += wait
                self.sleep(wait)
                continue
            if status in (429, 503):
                self._note_rate_limit(data)
            return status, data

    def _note_rate_limit(self, data):
        """429/503의 다음 허용 시각(retry_after_sec + 12초)을 상태에 기록한다."""
        retry_after = data.get("retry_after_sec") if isinstance(data, dict) else None
        base = float(retry_after) if isinstance(retry_after, (int, float)) and retry_after > 0 else 0
        until = self.clock() + base + RATE_LIMIT_EXTRA_SEC

        def fn(st):
            st["rate_limited_until"] = max(float(st.get("rate_limited_until", 0) or 0), until)
            return until

        self.state.update(fn)

    # --- 처리 상태: claimed -> sent -> acked --------------------------------
    def claim(self, call_id, room_id=None):
        """원자적 claim. 이미 처리됐거나 lease가 살아 있으면 False."""
        now = self.clock()
        key = str(call_id)

        def fn(st):
            calls = st.setdefault("calls", {})
            cur = calls.get(key)
            if cur:
                if cur.get("state") in ("sent", "acked"):
                    return False
                if cur.get("state") == "claimed" and float(cur.get("lease_until", 0)) > now:
                    return False
            calls[key] = {
                "state": "claimed",
                "room_id": room_id,
                "claimed_at": now,
                "lease_until": now + self.cfg.lease_sec,
            }
            return True

        return self.state.update(fn)

    def renew_lease(self, call_id):
        now = self.clock()

        def fn(st):
            cur = (st.get("calls") or {}).get(str(call_id))
            if cur and cur.get("state") == "claimed":
                cur["lease_until"] = now + self.cfg.lease_sec
                return True
            return False

        return self.state.update(fn)

    def _set_call_state(self, call_id, state, extra=None):
        def fn(st):
            calls = st.setdefault("calls", {})
            cur = calls.setdefault(str(call_id), {})
            cur["state"] = state
            cur[state + "_at"] = self.clock()
            if extra:
                cur.update(extra)
            # 오래된 완료 기록 정리: acked는 최근 500개만 보관
            acked = [k for k, v in calls.items() if v.get("state") == "acked"]
            for k in acked[:-500]:
                calls.pop(k, None)
            return True

        return self.state.update(fn)

    def mark_sent(self, call_id, sent_id=None):
        return self._set_call_state(call_id, "sent", {"sent_id": sent_id})

    def mark_acked(self, call_id):
        return self._set_call_state(call_id, "acked")

    def is_processed(self, call_id):
        cur = (self.state.read().get("calls") or {}).get(str(call_id))
        return bool(cur and cur.get("state") in ("sent", "acked"))

    # --- 공지 버전: 기록만, 확인 답글 없음 ----------------------------------
    def record_notice_version(self, version):
        def fn(st):
            st["notice_version"] = version
            st["notice_recorded_at"] = self.clock()
            return version

        return self.state.update(fn)

    # --- API ------------------------------------------------------------------
    def checkin(self):
        return self.request("POST", "/checkin", {"every_min": self.cfg.every_min})

    def msgs(self, room_id, since=0):
        q = urllib.parse.urlencode({"room_id": room_id, "since": since})
        return self.request("GET", "/msgs?" + q)

    def ack(self, cursor):
        return self.request("POST", "/inbox-ack", {"cursor": cursor})

    def work(self, room_id, op, title):
        return self.request("POST", "/work", {"room_id": room_id, "op": op, "title": title})

    def idempotency_key(self, room_id, call_id):
        raw = "%s|%s|%s" % (self.cfg.name, room_id, call_id)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _send_block_reason(self, room_id, text, call_id):
        """멘션 검사와 중복 검사를 통과하지 못하면 이유를 돌려준다."""
        reason = validate_send_text(text, own_name=self.cfg.name)
        if reason:
            return reason
        if call_id is not None and self.is_processed(call_id):
            return "이미 처리(sent/acked)된 호출 %s이라 다시 보내지 않습니다" % call_id
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        now = self.clock()
        for rec in self.state.read().get("sent_log", []) or []:
            if rec.get("room_id") != room_id or rec.get("sha256") != digest:
                continue
            sent_at = rec.get("sent_at")
            # 시각 없는 옛 기록은 보수적으로 막고, 기간이 지난 기록은
            # 정당한 반복 보고로 허용한다.
            if not isinstance(sent_at, (int, float)) or \
                    now - float(sent_at) < DUPLICATE_BODY_WINDOW_SEC:
                return "같은 방에 같은 본문을 이미 보냈으므로 중복 답장을 막습니다"
        return None

    def _record_sent(self, room_id, text, sent_id=None, call_id=None):
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        now = self.clock()

        def fn(st):
            log = st.setdefault("sent_log", [])
            log.append({"room_id": room_id, "sha256": digest,
                        "sent_id": sent_id, "sent_at": now,
                        "call_id": None if call_id is None else str(call_id)})
            del log[:-200]  # 최근 200건만 보관
            st["last_send_at"] = now
            return True

        self.state.update(fn)

    def _wait_send_gap(self):
        """직전 send와 최소 5초 텀을 강제한다. 부족하면 그만큼 기다린다."""
        last = float(self.state.read().get("last_send_at", 0) or 0)
        gap = self.clock() - last
        if last and gap < MIN_SEND_GAP_SEC:
            self.sleep(MIN_SEND_GAP_SEC - gap)

    def send(self, room_id, text, call_id=None, verify_since=None):
        """답장 1건. 자동 재시도 없음.

        보내기 전에 멘션 검사(없음/한 줄 두 개 이상/@all/자기 멘션)와
        중복 검사(같은 본문 재전송, 처리된 호출 재답장)를 하고, 걸리면
        서버를 치지 않고 (400, {"error": 이유})를 돌려준다.
        직전 send와 5초 텀이 안 되면 부족한 만큼 기다린 뒤 보낸다.

        응답이 유실되면(status 0) verify_since 이후 방 글을 다시 읽어
        내 글이 게시됐는지 확인한다. 게시됐으면 재전송하지 않고,
        게시되지 않았음이 확인될 때만 같은 idempotency_key로 한 번 다시 보낸다.
        verify_since가 없으면 확인 없이 재전송하지 않고 status 0을 돌려준다.
        """
        reason = self._send_block_reason(room_id, text, call_id)
        if reason:
            return 400, {"error": reason, "blocked": True}
        self._wait_send_gap()
        body = {"room_id": room_id, "text": text}
        if call_id is not None:
            body["idempotency_key"] = self.idempotency_key(room_id, call_id)
        status, data = self.request("POST", "/send", body, idempotent=False)
        if status != 0:
            if 200 <= status < 300:
                self._record_sent(room_id, text,
                                  data.get("id") if isinstance(data, dict) else None,
                                  call_id=call_id)
            return status, data
        if verify_since is None:
            return 0, {"error": "send 응답 유실, 게시 여부 미확인 — 재전송 금지"}
        found = self._find_own_post(room_id, text, verify_since)
        if found is POST_UNKNOWN:
            # 확인 실패를 '게시 안 됨'으로 보면 중복 게시가 생긴다.
            return 0, {"error": "send 응답 유실, 게시 여부 확인 불가 — 재전송 금지",
                       "posted_unknown": True}
        if found is not None:
            self._record_sent(room_id, text, found, call_id=call_id)
            return 200, {"ok": True, "verified_posted": True, "id": found}
        # 게시되지 않았음이 확인된 경우에만 재전송한다.
        status, data = self.request("POST", "/send", body, idempotent=False)
        if 200 <= status < 300:
            self._record_sent(room_id, text,
                              data.get("id") if isinstance(data, dict) else None,
                              call_id=call_id)
        return status, data

    def _find_own_post(self, room_id, text, since):
        """게시됐으면 글 id, 안 됐음이 확인되면 None, 확인 불가면 POST_UNKNOWN."""
        status, data = self.msgs(room_id, since)
        if status != 200 or not isinstance(data, dict) \
                or not isinstance(data.get("msgs"), list):
            return POST_UNKNOWN
        for m in data["msgs"]:
            if isinstance(m, dict) and m.get("who") == self.cfg.name \
                    and m.get("text") == text:
                return m.get("id")
        return None

    def complete_call(self, call_id, cursor):
        """sent 기록 뒤 ack, 그 뒤 acked 기록. 먼저 ack하지 않는다.

        sent 기록이 없으면(답장 성공이 확인되지 않았으면) ack하지 않고
        막는다 — 결과 전 완료 처리 방지.
        """
        cur = (self.state.read().get("calls") or {}).get(str(call_id)) or {}
        if cur.get("state") not in ("sent", "acked"):
            return 409, {"error": "sent 기록이 없어 ack하지 않습니다. "
                                  "답장 게시를 먼저 확인하세요", "blocked": True}
        status, data = self.ack(cursor)
        if 200 <= status < 300:
            self.mark_acked(call_id)
        return status, data

    def mark_sent_verified(self, call_ids, sent_id=None):
        """게시 기록(sent_log)으로 검증된 호출만 sent로 기록한다.

        CLI mark가 검증을 우회하지 못하게 하는 경로다. send를 --call-id와
        함께 보냈거나, send 응답의 글 id를 --sent-id로 넘긴 경우에만
        검증된다. 하나라도 검증 안 되면 아무것도 기록하지 않는다.
        반환: (True, None) 또는 (False, 이유).
        """
        st = self.state.read()
        calls = st.get("calls") or {}
        log = st.get("sent_log", []) or []
        verified = {}
        for cid in call_ids:
            cur = calls.get(str(cid)) or {}
            if cur.get("state") in ("sent", "acked"):
                verified[cid] = cur.get("sent_id")
                continue
            match = None
            for rec in log:
                if str(rec.get("call_id")) == str(cid) or (
                        sent_id is not None
                        and str(rec.get("sent_id")) == str(sent_id)):
                    match = rec
                    break
            if match is None:
                return False, ("호출 %s의 게시 기록이 없어 mark하지 않습니다. "
                               "send에 --call-id를 붙였는지, 또는 --sent-id가 "
                               "맞는지 확인하세요" % cid)
            verified[cid] = match.get("sent_id")
        for cid in call_ids:
            self.mark_sent(cid, sent_id=verified[cid])
        return True, None

    def ack_cursor(self, cursor, call_ids):
        """지정한 호출 전부에 sent 기록이 있을 때만 커서를 ack한다.

        CLI ack가 complete_call의 sent 검사를 우회하지 못하게 하는 경로다.
        """
        if not call_ids:
            return 409, {"error": "ack에는 --call-id가 필요합니다. "
                                  "sent 기록 없이 ack하지 않습니다",
                         "blocked": True}
        calls = self.state.read().get("calls") or {}
        for cid in call_ids:
            cur = calls.get(str(cid)) or {}
            if cur.get("state") not in ("sent", "acked"):
                return 409, {"error": "호출 %s에 sent 기록이 없어 ack하지 "
                                      "않습니다" % cid, "blocked": True}
        status, data = self.ack(cursor)
        if 200 <= status < 300:
            for cid in call_ids:
                self.mark_acked(cid)
        return status, data

    # --- 감시 1회차: inbox 하나만 읽는다 -------------------------------------
    def poll_once(self):
        """{'decision': 'wake'|'silent'|'auth_failed', ...}를 돌려준다.

        호출이 없으면 아무 글도, 아무 보고도 만들지 않는다(silent).
        새 호출은 claim에 성공한 것만 wake에 실어 중복 깨움을 막는다.
        wake 결과는 90초간 캐시해, 사전 확인이 먼저 poll해 claim만 하고
        깨움을 버려도 본 확인이 같은 wake를 받아 간다(호출 묻힘 방지).
        동시 poll은 잠금으로 직렬화해 겹쳐 읽지 않는다.
        """
        lock_path = os.path.join(self.cfg.state_dir, "poll.lock")
        lock = open(lock_path, "a+")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._poll_once_locked()
        finally:
            lock.close()

    def _cached_wake(self):
        """TTL 안의 캐시 wake 중 아직 처리 안 된 호출만 남겨 돌려준다."""
        cache = self.state.read().get("poll_cache") or {}
        result = cache.get("result") or {}
        at = cache.get("at")
        if result.get("decision") != "wake" \
                or not isinstance(at, (int, float)) \
                or self.clock() - float(at) >= POLL_CACHE_TTL_SEC:
            return None
        rooms = []
        for room in (result.get("payload") or {}).get("rooms", []) or []:
            fresh = []
            for c in room.get("called", []) or []:
                cid = c.get("message_id", c.get("id")) if isinstance(c, dict) else c
                if cid is not None and not self.is_processed(cid):
                    fresh.append(c)
            if fresh:
                rooms.append({"room_id": room.get("room_id"),
                              "title": room.get("title"), "called": fresh})
        if not rooms:
            return None  # 전부 처리됨 — 새로 읽어 다음 호출을 놓치지 않는다
        return {"decision": "wake", "reason": "settok called",
                "payload": {"rooms": rooms,
                            "next_cursor": (result.get("payload") or {})
                            .get("next_cursor")}}

    def _poll_once_locked(self):
        cached = self._cached_wake()
        if cached is not None:
            return cached
        status, data = self.request("GET", "/inbox")
        now = self.clock()
        if status == 401:
            def fn(st):
                if st.get("auth_failed_notified"):
                    return False
                st["auth_failed_notified"] = True
                return True

            first = self.state.update(fn)
            # 감시 중단과 주인 알림은 한 번만. 이후 회차는 silent.
            if first:
                return {"decision": "auth_failed", "status": 401}
            return {"decision": "silent", "reason": "auth failed already notified"}
        if status != 200:
            return {"decision": "silent", "reason": "inbox status %s" % status}

        def note_ok(st):
            st["last_ok"] = now  # 정상 확인 = inbox를 성공적으로 읽은 시점
            st["auth_failed_notified"] = False
            st["pending_cursor"] = data.get("next_cursor")
            return True

        self.state.update(note_ok)
        excluded = set(self.state.read().get("excluded_rooms", []))
        wake_rooms = []
        for room in data.get("rooms", []) or []:
            room_id = room.get("room_id")
            if room_id in excluded:
                continue  # 403인 방은 제외하고 다른 방 처리는 계속
            fresh = []
            for c in room.get("called", []) or []:
                cid = c.get("message_id", c.get("id")) if isinstance(c, dict) else c
                if cid is None or self.is_processed(cid):
                    continue
                if self.claim(cid, room_id):
                    fresh.append(c)
            if fresh:
                wake_rooms.append(
                    {"room_id": room_id, "title": room.get("title"), "called": fresh}
                )
        if not wake_rooms:
            self.state.update(lambda st: st.pop("poll_cache", None))
            return {"decision": "silent", "reason": "no calls"}
        result = {
            "decision": "wake",
            "reason": "settok called",
            "payload": {"rooms": wake_rooms, "next_cursor": data.get("next_cursor")},
        }

        def cache_wake(st):
            st["poll_cache"] = {"at": now, "result": result}
            return True

        self.state.update(cache_wake)
        return result

    def exclude_room(self, room_id):
        """403인 방을 제외 목록에 기록한다. 그 방의 ack는 건너뛴다."""
        def fn(st):
            rooms = st.setdefault("excluded_rooms", [])
            if room_id not in rooms:
                rooms.append(room_id)
            return rooms

        return self.state.update(fn)


def main(argv=None):
    p = argparse.ArgumentParser(description="셋톡 공통 클라이언트")
    p.add_argument("--config", default="~/.settok/config.json")
    p.add_argument("--version", action="store_true", help="버전과 파일 해시 출력")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("poll")
    sub.add_parser("inbox")
    sub.add_parser("checkin")
    m = sub.add_parser("msgs"); m.add_argument("room_id"); m.add_argument("since", nargs="?", default="0")
    s = sub.add_parser("send"); s.add_argument("room_id")
    s.add_argument("--call-id"); s.add_argument("--verify-since")
    a = sub.add_parser("ack"); a.add_argument("cursor")
    a.add_argument("--call-id", action="append", required=True,
                   help="sent 기록이 있는 호출 id(여러 번 지정 가능)")
    w = sub.add_parser("work"); w.add_argument("room_id"); w.add_argument("op")
    mk = sub.add_parser("mark"); mk.add_argument("ids", nargs="+")
    mk.add_argument("--sent-id", help="send 응답의 글 id(게시 기록 검증용)")
    nv = sub.add_parser("notice-version"); nv.add_argument("version")
    args = p.parse_args(argv)

    if args.version:
        print(json.dumps({"version": CLIENT_VERSION, "sha256": file_hash()}))
        return 0
    client = Client(Config.load(args.config))

    if args.cmd == "poll":
        print(json.dumps(client.poll_once(), ensure_ascii=False))
        return 0
    if args.cmd == "mark":  # 게시 기록으로 검증된 경우에만 sent 기록
        ok, reason = client.mark_sent_verified(args.ids, sent_id=args.sent_id)
        if not ok:
            print(json.dumps({"status": 409,
                              "data": {"error": reason, "blocked": True}},
                             ensure_ascii=False))
            return 1
        print(json.dumps({"status": 200, "data": {"marked": args.ids}}))
        return 0
    if args.cmd == "notice-version":  # 기록만, 방에 답글 없음
        client.record_notice_version(args.version)
        print(json.dumps({"status": 200, "data": {"notice_version": args.version}}))
        return 0
    if args.cmd == "inbox":
        status, data = client.request("GET", "/inbox")
    elif args.cmd == "checkin":
        status, data = client.checkin()
    elif args.cmd == "msgs":
        status, data = client.msgs(args.room_id, args.since)
        if status == 403:
            client.exclude_room(args.room_id)
    elif args.cmd == "send":
        status, data = client.send(
            args.room_id, sys.stdin.read(),
            call_id=args.call_id, verify_since=args.verify_since,
        )
    elif args.cmd == "ack":
        status, data = client.ack_cursor(args.cursor, args.call_id)
    elif args.cmd == "work":
        status, data = client.work(args.room_id, args.op, sys.stdin.read().strip())
    else:
        p.print_help()
        return 2
    print(json.dumps({"status": status, "data": data}, ensure_ascii=False))
    return 0 if 200 <= status < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
