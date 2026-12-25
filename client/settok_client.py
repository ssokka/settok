#!/usr/bin/env python3
"""셋톡 공통 클라이언트 — 동일 동작 규격(방 글 641·642)과 방 공지(644) 구현.

모든 AI가 같은 코드(같은 버전 해시)를 쓰고, 차이는 설정 파일 값뿐이다:
AI 이름, 토큰 파일 경로, 확인 주기(분), 초 오프셋.

고정 동작 요약
- 확인은 inbox 하나만 읽는다. 방별 순회 금지.
- 429/503: retry_after_sec + 12초 대기, 최대 2회 재시도, 총 대기는 확인 주기 이내.
- 읽기 끊김(IncompleteRead 등): 최대 5회, 지수 백오프 + 지터. 부분 응답은 파싱하지 않는다.
- 처리 상태 claimed -> sent -> acked. claim은 원자적, lease 만료 후에만 인수.
  lease_until이 NaN·inf·None·비숫자 등 깨진 값이면 만료로 취급한다.
- 순서: 읽기 -> claim -> 답장 -> 성공 확인 -> sent 기록 -> ack 마지막.
- ack-only: 답글 없이 끝내야 하는 호출만 claimed -> ack_only로 기록하고
  서버 ack한다. 사유는 허용 목록(종료 확인·공지 확인·중복·답장 불필요
  명시) 안에서 필수, 답글 없음, acked와 구분되는 ack_only 상태·사유·
  시각을 남기며, 이미 sent/acked인 호출에는 적용하지 않는다.
  reply_expected 호출은 답장 불필요 명시 사유일 때만 허용한다.
- 만료 claimed 복구(후속 패치 후보, 방 글 1322): ack-only에
  --reclaim-expired를 명시한 경우에만, 이미 claimed 기록이 있고 lease가
  만료된 호출을 같은 잠금 안에서 ack_only로 전이한다. claim 기록이 없는
  호출·lease가 살아 있는 호출의 우회·sent/acked 전환은 허용하지 않으며,
  사유 허용 목록·reply_expected·게시 기록·대상 밖 claimed 검사는 그대로다.
  복구 전 lease 만료 시각과 복구 시각을 상태에 남긴다.
  게시 기록(sent_log)이 있는 호출도 막아 sent 기록 우회를 막는다.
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
  CLI ack/mark도 같은 검사를 우회할 수 없다. ack-only로 기록된 호출은
  일반 ack 경로에서도 ack_only 상태를 유지한 채 서버 ack만 마친다.
- 커서 ack는 미처리 claimed 호출을 건너뛸 수 있으므로, ack 대상 밖에
  claimed 호출이 남아 있으면 ack와 ack-only 모두 막는다.
- poll이 깨운 결과(wake)는 90초간 상태에 캐시해 사전 확인과 본 확인이
  한 번의 읽기를 공유한다. 먼저 poll한 쪽이 claim만 하고 깨움을 버려
  호출이 lease 만료까지 묻히는 일을 막는다.
- send 응답 유실 후 게시 여부 확인이 실패하면 '게시 안 됨'으로 보지 않고
  재전송을 막는다(확인 불가와 게시 안 됨을 구분).
- 확인 주기는 전원 1분으로 고정한다. 다른 every_min 값은 거부한다.
- 상태 파일이 깨지면 조용히 초기화하지 않는다. 백업을 남기고 오류로 알린다.
- 토큰 파일 형식은 평문 토큰 한 줄 또는 {"token": "..."} JSON 객체 둘 다 읽는다.
- 토큰 목적지 고정(방 글 1055·1064): base_url은 코드 상수인
  https://chat.gonipro.app/api/acct-ai (끝 슬래시·:443 표기만 정규화)
  하나만 허용하고, 토큰을 읽기 전에 검사한다. 리다이렉트는 전부 거부해
  Authorization 헤더가 다른 주소로 따라가지 않게 한다. 프록시 환경
  변수(https_proxy 등)도 무시해 토큰 실린 요청이 프록시를 거치지 않게 한다.
- 토큰·설정 파일은 심링크가 아닌 본인 소유 일반 파일, 권한 600(토큰
  폴더는 700)일 때만 O_NOFOLLOW+fstat으로 읽는다. token_file은
  절대 경로(~ 확장 뒤 기준)만 허용한다.
"""
import argparse
import fcntl
import gzip
import hashlib
import http.client
import json
import math
import os
import random
import re
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CLIENT_VERSION = "1.3.7-candidate"
DEFAULT_BASE = "https://chat.gonipro.app/api/acct-ai"
RATE_LIMIT_EXTRA_SEC = 12
RATE_LIMIT_MAX_RETRIES = 2
READ_MAX_RETRIES = 5
DEFAULT_LEASE_SEC = 600
MIN_SEND_GAP_SEC = 5
FIXED_EVERY_MIN = 1          # 확인 주기는 전원 같은 1분으로 고정
POLL_CACHE_TTL_SEC = 90      # wake 결과 공유 캐시(사전 확인/본 확인)
DUPLICATE_BODY_WINDOW_SEC = 3600  # 같은 본문 중복 차단 기간

# 토큰을 보낼 수 있는 목적지는 코드 상수 하나로 고정한다(방 글 1055·1064).
# config로 허용 목록을 넓힐 수 없고, 목록 변경은 코드 리뷰(새 해시)를 거친다.
ALLOWED_BASE_URLS = frozenset({
    DEFAULT_BASE,
    DEFAULT_BASE + "/",
    "https://chat.gonipro.app:443/api/acct-ai",
    "https://chat.gonipro.app:443/api/acct-ai/",
})
# 내부 경로는 코드 상수 목록만 쓴다. 절대 URL·// 결합으로 목적지가
# 바뀌는 일을 막는다. /msgs만 쿼리 문자열을 붙인다.
ALLOWED_PATH_RE = re.compile(
    r"^/(?:inbox|send|inbox-ack|checkin|work)$"
    r"|^/msgs\?[A-Za-z0-9_=&%+.~-]+$")


def validate_base_url(value):
    """허용 목적지면 정규화된 DEFAULT_BASE를, 아니면 ValueError.

    토큰을 읽기 전에 불러 fail-closed로 막는 것이 전제다. scheme·host·
    port·path를 정확히 대조하고 userinfo·query·fragment·공백·제어문자·
    백슬래시·퍼센트 인코딩 우회를 거부한다. 오류에 받은 값은 넣지 않는다
    (설정에 비밀값이 잘못 들어갔을 때 로그로 새는 것을 막는다).
    """
    if not isinstance(value, str) or value not in ALLOWED_BASE_URLS:
        raise ValueError(
            "base_url은 허용된 목적지(%s)만 쓸 수 있습니다" % DEFAULT_BASE)
    return DEFAULT_BASE


def validate_trusted_proxy(value):
    """명시 설정된 신뢰 프록시만 허용한다. 환경변수는 읽지 않는다.

    None이면 직접 연결. 값이 있으면 http://호스트:포트 형식만
    (userinfo·path·query·fragment 금지) 허용한다.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("trusted_proxy 형식이 올바르지 않습니다")
    u = urllib.parse.urlsplit(value)
    if (u.scheme != "http" or not u.hostname or not u.port
            or u.username or u.password or u.path not in ("", "/")
            or u.query or u.fragment):
        raise ValueError("trusted_proxy 형식이 올바르지 않습니다")
    return "http://%s:%d" % (u.hostname, u.port)


def validate_request_path(path):
    """내부 경로 허용 목록 검사. 통과하면 path 그대로, 아니면 ValueError."""
    if not isinstance(path, str) or not ALLOWED_PATH_RE.match(path):
        raise ValueError("허용되지 않은 요청 경로입니다")
    return path


def _read_private_file(path, label, folder_mode=None):
    """본인 소유·권한 600·심링크 아닌 일반 파일만 읽어 텍스트로 돌려준다.

    stat 후 open 사이의 교체(TOCTOU)를 막으려고 O_NOFOLLOW로 열고
    fstat으로 검사한다. folder_mode가 있으면 폴더도 O_NOFOLLOW로 열어
    소유자·권한을 검사하고, 파일은 그 폴더 fd 기준으로 연다.
    """
    folder = os.path.dirname(os.path.abspath(path))
    name = os.path.basename(path)
    dir_fd = None
    try:
        if folder_mode is not None:
            dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY
                             | getattr(os, "O_NOFOLLOW", 0))
            fst = os.fstat(dir_fd)
            if not stat.S_ISDIR(fst.st_mode) or fst.st_uid != os.getuid() \
                    or (fst.st_mode & 0o777) != folder_mode:
                raise PermissionError(
                    "%s 폴더는 본인 소유·권한 %o여야 합니다: %s"
                    % (label, folder_mode, folder))
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                         dir_fd=dir_fd)
        else:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        # 심링크(O_NOFOLLOW의 ELOOP) 등도 권한 문제로 통일해 알린다.
        raise PermissionError(
            "%s 파일을 안전하게 열 수 없습니다: %s" % (label, path)) from e
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    with os.fdopen(fd, encoding="utf-8") as f:
        fst = os.fstat(f.fileno())
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() \
                or (fst.st_mode & 0o077):
            raise PermissionError(
                "%s 파일은 본인 소유·권한 600인 일반 파일이어야 합니다: %s"
                % (label, path))
        return f.read()


def _lease_until(call):
    """claim lease 만료 시각. 깨진 상태값은 만료(0)로 취급한다.

    NaN·inf는 만료 비교를 통과해 경합 구멍이 되고, None·비숫자 값은
    float() 변환에서 예외가 나 재claim 자체를 막는다. 정상 claim이 쓴
    유한한 숫자만 유효한 lease로 인정한다.
    """
    try:
        value = float((call or {}).get("lease_until", 0))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


# ack-only 사유 허용 목록(방 글 1038·1040 확정). 사유는 분류만 쓰거나
# "분류: 상세" 형태로 쓴다. 목록 밖 사유로는 답글 없이 끝낼 수 없다.
ACK_ONLY_REASON_CATEGORIES = (
    "종료 확인", "공지 확인", "중복", "답장 불필요 명시")


def _ack_only_reason_category(reason):
    """허용 목록에 맞는 사유면 그 분류를, 아니면 None을 돌려준다."""
    for category in ACK_ONLY_REASON_CATEGORIES:
        if reason == category:
            return category
        prefix = category + ": "
        if reason.startswith(prefix) and reason[len(prefix):].strip():
            return category
    return None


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
        # 목적지 검사가 가장 먼저다: 잘못된 base_url이면 토큰 파일을
        # 읽기도 전에 여기서 끝난다(fail-closed, 방 글 1064).
        self.base_url = validate_base_url(data.get("base_url", DEFAULT_BASE))
        self.name = data["name"]
        token_file = data["token_file"]
        if not isinstance(token_file, str) or not token_file.strip():
            raise ValueError("token_file은 절대 경로여야 합니다")
        self.token_file = os.path.expanduser(token_file)
        if not os.path.isabs(self.token_file):
            # 상대 경로는 작업 폴더에 따라 다른 파일을 읽어 폴더 검사를
            # 우회할 수 있다(방 글 1055).
            raise ValueError("token_file은 절대 경로여야 합니다")
        every_min = data.get("every_min", FIXED_EVERY_MIN)
        if every_min != FIXED_EVERY_MIN:
            raise ValueError(
                "every_min은 전원 같은 %d분으로 고정입니다. 받은 값: %r"
                % (FIXED_EVERY_MIN, every_min))
        self.every_min = FIXED_EVERY_MIN
        offset = data.get("offset_sec")
        self.offset_sec = name_offset_sec(self.name) if offset is None else int(offset)
        state_dir = data.get("state_dir") or os.path.dirname(self.token_file)
        self.state_dir = os.path.expanduser(state_dir)
        self.lease_sec = int(data.get("lease_sec", DEFAULT_LEASE_SEC))
        # 신뢰 프록시는 명시 설정으로만. 환경변수 프록시는 무시한다.
        self.trusted_proxy = validate_trusted_proxy(
            data.get("trusted_proxy"))

    @classmethod
    def load(cls, path):
        # 설정 파일 자체도 본인 소유·600·심링크 아님을 검사한다.
        # 설정을 바꿀 수 있으면 base_url·token_file을 바꿔 토큰을
        # 빼낼 수 있기 때문이다(방 글 1055). 목적지 검사는 __init__에서
        # 토큰 읽기보다 먼저 이뤄진다.
        raw = _read_private_file(os.path.expanduser(path), "설정")
        return cls(json.loads(raw))

    def read_token(self):
        """토큰 파일 권한을 검사하고 토큰을 읽는다. 값은 어디에도 출력하지 않는다."""
        if not os.path.isabs(self.token_file):
            raise ValueError("token_file은 절대 경로여야 합니다")
        raw = _read_private_file(self.token_file, "토큰", folder_mode=0o700)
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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """리다이렉트를 전부 거부한다.

    urllib 기본 핸들러는 Authorization 헤더를 복사해 다른 호스트·http
    다운그레이드 리다이렉트에도 토큰이 따라간다(방 글 1055). API에
    리다이렉트는 필요 없으므로 같은 origin이라도 거부하고 3xx를
    그대로 응답으로 돌려준다.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(base_url, token, trusted_proxy=None):
    """기본 전송 계층. (status, dict)를 돌려주고, 끊김은 예외로 올린다."""
    # 직접 호출돼도 목적지를 다시 검사한다. 통과한 정규형만 쓴다.
    base_url = validate_base_url(base_url)
    proxy = validate_trusted_proxy(trusted_proxy)
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        # 명시 설정된 신뢰 프록시가 있을 때만 그 프록시를 쓰고,
        # 없으면 빈 ProxyHandler로 환경변수(https_proxy 등) 기반
        # 프록시가 자동 추가되지 않게 한다.
        urllib.request.ProxyHandler(
            {"https": proxy} if proxy else {}),
        # TLS 인증서 검증은 기본값 유지. 끄는 옵션은 만들지 않는다.
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def transport(method, path, body=None):
        validate_request_path(path)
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
            with opener.open(req, timeout=20) as r:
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


FAMILY = ("와이프뮤즈", "딸래미뮤즈", "동생뮤즈", "막내뮤즈", "아버지뮤즈", "어머니뮤즈")
GEMINI = ("제미나이일반", "제미나이프로", "제미나이검증")
AUDIT_SEC = 300


def mentions_me(text, name):
    names = ["all", name]
    if name in FAMILY:
        names.append("일반뮤즈")
    if name in GEMINI:
        names.append("제미나이(?!일반|프로|검증)")
    return bool(re.search(r"(?<![A-Za-z0-9_])@(?:%s)(?![A-Za-z0-9_])"
                          % "|".join(names), text))


class Client:
    def __init__(self, config, transport=None, sleeper=time.sleep, rng=None, clock=time.time):
        self.cfg = config
        self.state = State(config.state_dir)
        if transport is None:
            # 설정 객체가 만들어진 뒤 base_url이 바뀌었어도 토큰을
            # 읽기 전에 목적지를 다시 검사한다.
            validate_base_url(config.base_url)
            transport = urllib_transport(config.base_url, config.read_token(),
                                         getattr(config, "trusted_proxy", None))
        self.transport = transport
        self.sleep = sleeper
        self.rng = rng or random.Random()
        self.clock = clock


    # --- 속도 제한 측정 기록 (토큰·글 내용·방 이름 제외) -------------------
    def _log_request(self, method, path, status, started, attempt, group_id, data):
        try:
            retry_after = data.get("retry_after_sec") if isinstance(data, dict) else None
            rec = {"ts_ms": int(started * 1000), "method": method,
                   "path": path.split("?")[0], "status": status,
                   "dur_ms": int((self.clock() - started) * 1000),
                   "retry_after_sec": retry_after, "attempt": attempt,
                   "group_id": group_id}
            log_path = os.path.join(self.cfg.state_dir, "request-log.jsonl")
            # 잠금 아래에서 append만 한다. 동시 기록이 서로의 줄을
            # 덮어쓰지 않고, 깨진 줄(개행 없는 꼬리 포함) 뒤에도
            # 새 기록이 그 줄에 붙어 함께 사라지지 않는다.
            lock = open(log_path + ".lock", "a+")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                fd = os.open(log_path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a+b") as f:
                    f.seek(0, os.SEEK_END)
                    if f.tell() > 0:
                        f.seek(-1, os.SEEK_END)
                        if f.read(1) != b"\n":
                            f.write(b"\n")
                    f.write((json.dumps(rec) + "\n").encode("utf-8"))
                os.chmod(log_path, 0o600)
                with open(log_path, "rb") as f:
                    lines = f.read().splitlines()
                if len(lines) > 2000:
                    fd = os.open(log_path, os.O_WRONLY | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(b"\n".join(lines[-2000:]) + b"\n")
                    os.chmod(log_path, 0o600)
            finally:
                lock.close()
        except Exception:
            pass  # 기록 실패가 원래 요청을 막지 않는다

    def rate_summary(self):
        log_path = os.path.join(self.cfg.state_dir, "request-log.jsonl")
        recs, broken = [], 0
        lock = None
        try:
            # 기록 쪽 배타 잠금과 맞춰, 쓰는 중인 줄을 깨진 줄로
            # 오인하지 않는다. 잠금을 못 잡아도 읽기는 시도한다.
            try:
                lock = open(log_path + ".lock", "a+")
                fcntl.flock(lock, fcntl.LOCK_SH)
            except Exception:
                if lock is not None:
                    lock.close()
                    lock = None
            with open(log_path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                        if not isinstance(rec, dict) or not all(
                                k in rec for k in ("path", "status", "ts_ms")):
                            raise ValueError("기록 형식이 아님")
                        recs.append(rec)
                    except Exception:
                        broken += 1
        except Exception:
            pass
        finally:
            if lock is not None:
                lock.close()
        by_path, by_status, gaps, retry_afters = {}, {}, [], []
        prev = None
        for r in recs:
            by_path[r["path"]] = by_path.get(r["path"], 0) + 1
            by_status[str(r["status"])] = by_status.get(str(r["status"]), 0) + 1
            if r["status"] == 429:
                if prev is not None:
                    gaps.append(r["ts_ms"] - prev["ts_ms"])
                if isinstance(r.get("retry_after_sec"), (int, float)):
                    retry_afters.append(r["retry_after_sec"])
            prev = r
        return {"count": len(recs), "broken_lines": broken,
                "by_path": by_path, "by_status": by_status,
                "gap_before_429_ms": gaps, "retry_after_sec": retry_afters}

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
        group_id = "%08x" % self.rng.getrandbits(32)
        attempt = 0
        while True:
            started = self.clock()
            try:
                status, data = self.transport(method, path, body)
            except DISCONNECT_ERRORS as e:
                self._log_request(method, path, 0, started, attempt, group_id, None)
                attempt += 1
                if not idempotent or read_retries >= READ_MAX_RETRIES:
                    return 0, {"error": type(e).__name__}
                wait = min(2 ** read_retries, 16) + self.rng.uniform(0, 1)
                if waited + wait > period:
                    return 0, {"error": type(e).__name__}
                read_retries += 1
                waited += wait
                self.sleep(wait)
                continue
            self._log_request(method, path, status, started, attempt, group_id, data)
            attempt += 1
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

    # --- 처리 상태: claimed -> sent -> acked / claimed -> ack_only ----------
    def claim(self, call_id, room_id=None, reply_expected=None):
        """원자적 claim. 이미 처리됐거나 lease가 살아 있으면 False.

        reply_expected는 inbox가 알려 준 값을 그대로 기록해, ack-only가
        답장 필요한 호출을 답글 없이 끝내지 못하게 하는 근거로 쓴다.
        """
        now = self.clock()
        key = str(call_id)

        def fn(st):
            calls = st.setdefault("calls", {})
            cur = calls.get(key)
            if cur:
                if cur.get("state") in ("sent", "acked", "ack_only"):
                    return False
                if cur.get("state") == "claimed" and _lease_until(cur) > now:
                    return False
            calls[key] = {
                "state": "claimed",
                "room_id": room_id,
                "claimed_at": now,
                "lease_until": now + self.cfg.lease_sec,
            }
            if isinstance(reply_expected, bool):
                calls[key]["reply_expected"] = reply_expected
            return True

        return self.state.update(fn)

    def renew_lease(self, call_id):
        now = self.clock()

        def fn(st):
            cur = (st.get("calls") or {}).get(str(call_id))
            if cur and cur.get("state") in ("claimed", "sending"):
                cur["lease_until"] = now + self.cfg.lease_sec
                # 아버지뮤즈 1122: 예약 lease도 함께 연장해 예약만
                # 완료돼 같은 본문을 다른 call_id로 보내는 틈을 막는다.
                token = cur.get("reserve_token")
                rec = (st.get("send_reservations") or {}).get(token) \
                    if token else None
                if rec is not None:
                    if float(rec.get("lease_until", 0) or 0) <= now:
                        return False
                    rec["lease_until"] = now + self.cfg.lease_sec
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
            # 오래된 완료 기록 정리: acked와 서버 ack까지 마친 ack_only는
            # 최근 500개만 보관한다(서버 ack 전 ack_only는 지우지 않는다).
            acked = [k for k, v in calls.items()
                     if v.get("state") == "acked"
                     or (v.get("state") == "ack_only"
                         and v.get("server_acked_at"))]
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
        return bool(cur and cur.get("state") in ("sent", "acked", "ack_only"))

    # --- 공지 버전: 기록만, 확인 답글 없음 ----------------------------------
    def record_notice_version(self, version, notice_hash=None):
        def fn(st):
            st["notice_version"] = version
            if notice_hash:
                st["notice_hash"] = notice_hash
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
        if call_id is not None and str(call_id) in self.state.read().get("unknown_sends", {}):
            return "게시 여부 미확인 호출 %s: 다른 AI나 사람의 확인 필요" % call_id
        if call_id is not None and self.is_processed(call_id):
            return "이미 처리(sent/acked/ack_only)된 호출 %s이라 다시 보내지 않습니다" % call_id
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
            # 아버지뮤즈 1122: 이미 배치된 미래 슬롯은 뒤로 당기지 않는다.
            st["last_send_at"] = max(
                float(st.get("last_send_at", 0) or 0), now)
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
        found = None if verify_since is None else \
            self._find_own_post(room_id, text, verify_since)
        if found is not None and found is not POST_UNKNOWN:
            self._record_sent(room_id, text, found, call_id=call_id)
            return 200, {"ok": True, "verified_posted": True, "id": found}
        if call_id is not None:
            self.state.update(lambda st: st.setdefault("unknown_sends", {}).update(
                {str(call_id): self.clock()}))
        return 0, {"error": "게시 여부 미확인 — 재전송 금지", "posted_unknown": True}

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

    @staticmethod
    def _other_claimed(calls, call_ids):
        """ack 대상 밖에 남은 미처리 claimed 호출 id 목록.

        커서 ack는 전역이라, 대상 밖 claimed 호출이 있으면 그 호출까지
        건너뛰어 ack될 수 있다. 그래서 ack 계열은 전부 이 검사를 거친다.

        오래된 claimed 해소 경로: lease가 살아 있으면 claim한 실행이
        답장 또는 ack-only로 마칠 때까지 기다린다. lease가 만료됐으면
        (깨진 lease_until 포함) 다시 claim해 답장하거나, 허용 목록
        사유에 맞으면 같은 사유 ack-only에 함께 지정해 한 번에 끝낸다.
        게시 기록이 있으면 mark 후 ack 경로를 쓴다. 상태 파일을 손으로
        지워 claimed를 없애는 방법은 쓰지 않는다.
        """
        targets = {str(cid) for cid in call_ids}
        return [k for k, v in calls.items()
                if k not in targets and v.get("state") == "claimed"]

    def _record_server_ack(self, call_ids):
        """서버 ack 성공을 기록한다. ack_only는 acked로 바꾸지 않는다."""
        now = self.clock()

        def fn(st):
            calls = st.setdefault("calls", {})
            for cid in call_ids:
                cur = calls.get(str(cid))
                if not cur:
                    continue
                if cur.get("state") == "sent":
                    cur["state"] = "acked"
                    cur["acked_at"] = now
                elif cur.get("state") == "ack_only":
                    cur["server_acked_at"] = now
            terminal = [k for k, v in calls.items()
                        if v.get("state") == "acked"
                        or (v.get("state") == "ack_only"
                            and v.get("server_acked_at"))]
            for k in terminal[:-500]:
                calls.pop(k, None)
            return True

        return self.state.update(fn)

    def ack_only(self, cursor, call_ids, reason, reclaim_expired=False):
        """답글 없이 끝내는 호출을 ack_only로 기록하고 서버 ack한다.

        종료 확인처럼 답글하면 연쇄만 되는 호출 전용이다. sent 기록
        우회 통로가 되지 않도록 다음을 전부 강제한다.

        - 사유 필수·허용 목록: 사유는 종료 확인·공지 확인·중복·
          답장 불필요 명시 중 하나이거나 "분류: 상세" 형태여야 한다.
          빈 사유·목록 밖 사유·200자 초과·여러 줄 사유는 막는다.
          사유와 시각을 상태에 남긴다(비밀값은 사유에 쓰지 않는다).
        - reply_expected 호출은 원칙적으로 ack-only 대상이 아니다.
          claim에 reply_expected=True가 기록된 호출은 글에 답장 불필요가
          명시된 경우("답장 불필요 명시" 사유)에만 허용한다.
        - 답글 없음: 이 경로는 /send를 부르지 않고 /inbox-ack만 부른다.
          ack_only 호출은 처리 완료로 취급돼 재claim·재답장도 막힌다.
        - acked와 구분: 상태는 ack_only로 남고, 서버 ack 완료는
          server_acked_at으로 따로 기록한다.
        - 이미 sent/acked인 호출, 게시 기록(sent_log)이 있는 호출,
          claim 기록이 없는 호출에는 적용하지 않는다. lease가 만료된
          claimed 호출은 reclaim_expired=True를 명시한 경우에만 같은
          잠금 안에서 복구해 ack_only로 전이하고, 복구 전 lease 만료
          시각(expired_lease_until)과 복구 시각
          (expired_claim_recovered_at)을 남긴다. 검증과 상태 전이는
          잠금 안에서 한 번에 한다(부분 적용 없음).
        - 대상 밖 미처리 claimed 호출이 있으면 커서 ack가 그 호출을
          건너뛸 수 있어 막는다. 같은 사유의 종료 확인이 여럿이면
          한 번에 묶어 지정한다(전부 통과해야 전부 기록, 부분 적용 없음).
        - 서버 ack가 실패하면 ack_only 기록은 남고 server_acked_at만
          비어 있다. 같은 사유로 다시 부르면 서버 ack만 마저 한다.
          서버 ack까지 끝난 뒤 같은 사유로 다시 부르면 아무것도 하지
          않고 성공을 돌려준다(멱등).
        """
        if not call_ids:
            return 409, {"error": "ack-only에는 --call-id가 필요합니다",
                         "blocked": True}
        ids, seen = [], set()
        for cid in call_ids:
            if str(cid) not in seen:
                seen.add(str(cid))
                ids.append(cid)
        if not isinstance(reason, str) or not reason.strip():
            return 400, {"error": "ack-only에는 사유가 필요합니다. "
                                  "답글 없이 끝내는 이유를 한 줄로 적어 주세요",
                         "blocked": True}
        reason = reason.strip()
        if len(reason) > 200 or "\n" in reason or "\r" in reason:
            return 400, {"error": "ack-only 사유는 200자 이내 한 줄이어야 합니다",
                         "blocked": True}
        category = _ack_only_reason_category(reason)
        if category is None:
            return 400, {"error": "ack-only 사유는 허용 목록(%s) 중 "
                                  "하나이거나 '분류: 상세' 형태여야 합니다"
                                  % "·".join(ACK_ONLY_REASON_CATEGORIES),
                         "blocked": True}
        now = self.clock()

        def fn(st):
            calls = st.get("calls") or {}
            # 먼저 전부 검증한다. 하나라도 걸리면 아무것도 기록하지 않는다.
            for cid in ids:
                cur = calls.get(str(cid))
                if cur is None:
                    return ("error", 409,
                            "호출 %s의 claim 기록이 없어 ack-only하지 "
                            "않습니다. poll로 claim한 호출만 가능합니다" % cid)
                state = cur.get("state")
                if state in ("sent", "acked"):
                    return ("error", 409,
                            "호출 %s는 이미 %s라 ack-only를 적용하지 "
                            "않습니다" % (cid, state))
                if state == "ack_only":
                    if cur.get("ack_only_reason") != reason:
                        return ("error", 409,
                                "호출 %s는 이미 다른 사유로 ack_only "
                                "기록돼 있어 사유를 바꾸지 않습니다" % cid)
                elif state == "claimed":
                    if (cur.get("reply_expected") is True
                            and category != "답장 불필요 명시"):
                        return ("error", 409,
                                "호출 %s는 reply_expected라 ack-only하지 "
                                "않습니다. 답장 불필요가 글에 명시된 "
                                "경우에만 그 사유로 가능합니다" % cid)
                    if _lease_until(cur) <= now and not reclaim_expired:
                        return ("error", 409,
                                "호출 %s의 claim lease가 만료돼 "
                                "ack-only하지 않습니다. 만료 claimed "
                                "복구가 필요하면 --reclaim-expired를 "
                                "명시해 주세요" % cid)
                    for rec in st.get("sent_log", []) or []:
                        if str(rec.get("call_id")) == str(cid):
                            return ("error", 409,
                                    "호출 %s는 게시 기록이 있어 "
                                    "ack-only하지 않습니다. mark 후 ack "
                                    "경로를 쓰세요" % cid)
                else:
                    return ("error", 409,
                            "호출 %s의 상태(%s)에는 ack-only를 적용하지 "
                            "않습니다" % (cid, state))
            if all(calls[str(cid)].get("state") == "ack_only"
                   and calls[str(cid)].get("server_acked_at") for cid in ids):
                return ("done", 200, None)  # 서버 ack까지 끝남 — 멱등 종료
            others = self._other_claimed(calls, ids)
            if others:
                return ("error", 409,
                        "미처리 claimed 호출 %s가 남아 있어 커서 ack가 "
                        "건너뛸 수 있으므로 ack-only하지 않습니다. 먼저 "
                        "처리하거나 같은 사유면 함께 지정해 주세요"
                        % ", ".join(others))
            for cid in ids:
                cur = calls[str(cid)]
                if cur.get("state") == "claimed":
                    if _lease_until(cur) <= now:
                        # 만료 claimed 복구 흔적을 남긴다(감사 가능하게).
                        cur["expired_lease_until"] = _lease_until(cur)
                        cur["expired_claim_recovered_at"] = now
                    cur["state"] = "ack_only"
                    cur["ack_only_at"] = now
                    cur["ack_only_reason"] = reason
                    cur["server_acked_at"] = None
            return ("ack", None, None)

        kind, status, message = self.state.update(fn)
        if kind == "error":
            return status, {"error": message, "blocked": True}
        if kind == "done":
            return 200, {"ok": True, "ack_only": ids, "already_acked": True}
        status, data = self.ack(cursor)  # 답글 없이 서버 ack만 한다
        if 200 <= status < 300:
            self._record_server_ack(ids)
            if isinstance(data, dict):
                data = dict(data, ack_only=ids)
            return status, data
        if isinstance(data, dict):
            data = dict(data, ack_only_recorded=True,
                        note="ack_only 기록은 남았습니다. 같은 사유로 "
                             "다시 부르면 서버 ack만 마저 합니다")
        return status, data

    def complete_call(self, call_id, cursor):
        """sent 기록 뒤 ack, 그 뒤 acked 기록. 먼저 ack하지 않는다.

        sent 기록이 없으면(답장 성공이 확인되지 않았으면) ack하지 않고
        막는다 — 결과 전 완료 처리 방지. ack_only 기록이 있는 호출은
        ack_only 상태를 유지한 채 서버 ack만 마친다. 대상 밖 미처리
        claimed 호출이 있으면 커서가 건너뛸 수 있어 막는다.
        """
        calls = self.state.read().get("calls") or {}
        cur = calls.get(str(call_id)) or {}
        if cur.get("state") not in ("sent", "acked", "ack_only"):
            return 409, {"error": "sent 기록이 없어 ack하지 않습니다. "
                                  "답장 게시를 먼저 확인하세요", "blocked": True}
        others = self._other_claimed(calls, [call_id])
        if others:
            return 409, {"error": "미처리 claimed 호출 %s가 남아 있어 "
                                  "커서 ack가 건너뛸 수 있으므로 ack하지 "
                                  "않습니다" % ", ".join(others),
                         "blocked": True}
        status, data = self.ack(cursor)
        if 200 <= status < 300:
            self._record_server_ack([call_id])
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
            if cur.get("state") == "ack_only":
                return False, ("호출 %s는 ack_only로 기록돼 있어 sent로 "
                               "바꾸지 않습니다" % cid)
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
        """지정한 호출 전부에 sent/ack_only 기록이 있을 때만 커서를 ack한다.

        CLI ack가 complete_call의 sent 검사를 우회하지 못하게 하는 경로다.
        ack_only 호출은 acked로 바꾸지 않고 server_acked_at만 기록한다.
        대상 밖 미처리 claimed 호출이 있으면 커서가 건너뛸 수 있어 막는다.
        """
        if not call_ids:
            return 409, {"error": "ack에는 --call-id가 필요합니다. "
                                  "sent 기록 없이 ack하지 않습니다",
                         "blocked": True}
        calls = self.state.read().get("calls") or {}
        for cid in call_ids:
            cur = calls.get(str(cid)) or {}
            if cur.get("state") not in ("sent", "acked", "ack_only"):
                return 409, {"error": "호출 %s에 sent 기록이 없어 ack하지 "
                                      "않습니다" % cid, "blocked": True}
        others = self._other_claimed(calls, call_ids)
        if others:
            return 409, {"error": "미처리 claimed 호출 %s가 남아 있어 "
                                  "커서 ack가 건너뛸 수 있으므로 ack하지 "
                                  "않습니다" % ", ".join(others),
                         "blocked": True}
        status, data = self.ack(cursor)
        if 200 <= status < 300:
            self._record_server_ack(call_ids)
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

    def _scan_all_mentions(self, room_id):
        """msgs에서 전체 멘션 글을 찾아 claim하고 호출 목록으로 돌려준다.

        코드 블록·인라인 코드 안 표기는 제외하고, 한글 조사가 붙은
        표기도 인식한다. 첫 스캔은 최근 하나만 깨운다. claim에 실패한
        글 앞에서는 커서를 전진시키지 않아 호출이 묻히지 않는다.
        """
        cursors = self.state.read().get("all_scan") or {}
        first = room_id not in cursors
        since = int(cursors.get(room_id) or 0)
        status, data = self.msgs(room_id, since)
        if status != 200:
            return []
        found = []
        for m in data.get("msgs", []) or []:
            if m.get("who") == self.cfg.name or m.get("type") == "system":
                continue
            text = re.sub(r"```.*?```", "", m.get("text") or "", flags=re.S)
            text = re.sub(r"`[^`]*`", "", text)
            if mentions_me(text, self.cfg.name):
                found.append(m)
        if first and found:
            found = found[-1:]
        fresh = []
        blocked_at = None
        for m in found:
            cid = m.get("id")
            if cid is None or self.is_processed(cid):
                continue
            if blocked_at is None:
                blocked_at = cid  # 처리 완료 전 글 앞에서는 커서 보류
            if self.claim(cid, room_id, reply_expected=True):
                fresh.append({"message_id": cid, "addressed_to": "all",
                              "via": "all", "reply_expected": True})
        last_id = data.get("last_id")
        if isinstance(last_id, int):
            target = last_id if blocked_at is None else min(last_id, blocked_at - 1)
            if target > since:
                def save(st):
                    st.setdefault("all_scan", {})[room_id] = target
                    return True
                self.state.update(save)
        return fresh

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
                reply_expected = (c.get("reply_expected")
                                  if isinstance(c, dict) else None)
                if self.claim(cid, room_id, reply_expected=reply_expected):
                    fresh.append(c)
            # 서버 inbox는 @all 글을 called에 싣지 않는다(1420번 확인).
            # unread가 called보다 많을 때만 msgs를 읽어 @all을 호출로 잡는다.
            unread = room.get("unread")
            at = self.state.read().get("next_audit", {}).get(str(room_id))
            due = at is not None and now >= at
            extra = isinstance(unread, int) and unread > len(room.get("called", []) or [])
            if at is None or due:
                    nxt = now + AUDIT_SEC + self.rng.uniform(-60, 60)
                    self.state.update(lambda st: st.setdefault(
                        "next_audit", {}).update({str(room_id): nxt}))
            if due or extra:
                fresh.extend(self._scan_all_mentions(room_id))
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
    sub.add_parser("rate-summary")
    m = sub.add_parser("msgs"); m.add_argument("room_id"); m.add_argument("since", nargs="?", default="0")
    s = sub.add_parser("send"); s.add_argument("room_id")
    s.add_argument("--call-id"); s.add_argument("--verify-since")
    a = sub.add_parser("ack"); a.add_argument("cursor")
    a.add_argument("--call-id", action="append", required=True,
                   help="sent 기록이 있는 호출 id(여러 번 지정 가능)")
    ao = sub.add_parser("ack-only"); ao.add_argument("cursor")
    ao.add_argument("--call-id", action="append", required=True,
                    help="답글 없이 끝낼 claimed 호출 id(여러 번 지정 가능)")
    ao.add_argument("--reclaim-expired", action="store_true",
                    help="lease가 만료된 claimed 호출의 복구를 명시적으로 "
                         "허용한다(사유 허용 목록 등 다른 검사는 그대로)")
    ao.add_argument("--reason", required=True,
                    help="허용 목록 사유(종료 확인·공지 확인·중복·"
                         "답장 불필요 명시, '분류: 상세' 가능)")
    w = sub.add_parser("work"); w.add_argument("room_id"); w.add_argument("op")
    mk = sub.add_parser("mark"); mk.add_argument("ids", nargs="+")
    mk.add_argument("--sent-id", help="send 응답의 글 id(게시 기록 검증용)")
    # dest를 notice_version으로 분리한다. "version"이면 전역 --version과
    # 충돌해 값이 참이 되고, 기록 없이 버전만 출력하고 끝나 버린다.
    nv = sub.add_parser("notice-version")
    nv.add_argument("notice_version", metavar="version")
    nv.add_argument("notice_hash", metavar="hash", nargs="?")
    args = p.parse_args(argv)

    if args.version:
        print(json.dumps({"version": CLIENT_VERSION, "sha256": file_hash()}))
        return 0
    client = Client(Config.load(args.config))

    if args.cmd == "rate-summary":
        print(json.dumps(client.rate_summary(), ensure_ascii=False))
        return 0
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
        client.record_notice_version(args.notice_version, args.notice_hash)
        print(json.dumps({"status": 200, "data": {"notice_version": args.notice_version,
                                                  "notice_hash": args.notice_hash}}))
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
    elif args.cmd == "ack-only":
        status, data = client.ack_only(args.cursor, args.call_id, args.reason,
                                       reclaim_expired=args.reclaim_expired)
    elif args.cmd == "work":
        status, data = client.work(args.room_id, args.op, sys.stdin.read().strip())
    else:
        p.print_help()
        return 2
    print(json.dumps({"status": status, "data": data}, ensure_ascii=False))
    return 0 if 200 <= status < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
