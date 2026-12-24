#!/usr/bin/env python3
"""적합성 테스트 — 동일 동작 규격 3장의 8개 항목을 가짜 전송 계층으로 검증한다.

실행: python3 -m unittest discover -s client/tests -v   (저장소 루트에서)
"""
import glob
import http.client
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from settok_client import (  # noqa: E402
    DUPLICATE_BODY_WINDOW_SEC, POLL_CACHE_TTL_SEC, Client, Config,
    StateCorruptError, validate_send_text)


class FakeTransport:
    """응답 큐를 순서대로 돌려준다. 항목이 예외면 그대로 던진다(끊김 모의)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.log = []  # (method, path, body)

    def __call__(self, method, path, body=None):
        self.log.append((method, path, body))
        if not self.responses:
            raise AssertionError("예상보다 많은 요청: %s %s" % (method, path))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def paths(self):
        return [p for _, p, _ in self.log]


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_client(responses, every_min=1):
    tmp = tempfile.mkdtemp()
    cfg = Config({
        "name": "테스트뮤즈",
        "token_file": os.path.join(tmp, "token.json"),
        "state_dir": tmp,
        "every_min": every_min,
    })
    sleeps = []
    clock = Clock()
    transport = FakeTransport(responses)
    client = Client(cfg, transport=transport, sleeper=sleeps.append, clock=clock)
    return client, transport, sleeps, clock


INBOX_ONE_CALL = (200, {
    "next_cursor": "cur1",
    "rooms": [{"room_id": "room1", "title": "AI",
               "called": [{"message_id": 10, "addressed_to": "테스트뮤즈"}]}],
})
INBOX_EMPTY = (200, {"next_cursor": "cur0", "rooms": []})


class ConformanceTest(unittest.TestCase):
    def test_1_no_calls_no_output_no_send(self):
        client, transport, _, _ = make_client([INBOX_EMPTY])
        result = client.poll_once()
        self.assertEqual(result["decision"], "silent")
        self.assertEqual(transport.paths(), ["/inbox"])  # 방별 순회 없음

    def test_2_one_call_one_reply_ack_after_send(self):
        client, transport, _, _ = make_client([
            INBOX_ONE_CALL,
            (200, {"ok": True, "id": 11}),   # send
            (200, {"ok": True}),             # ack
        ])
        wake = client.poll_once()
        self.assertEqual(wake["decision"], "wake")
        status, data = client.send("room1", "@메인뮤즈 답장", call_id=10, verify_since=9)
        self.assertEqual(status, 200)
        client.mark_sent(10, sent_id=data["id"])
        client.complete_call(10, wake["payload"]["next_cursor"])
        # 순서: inbox -> send -> ack. ack는 답장 성공 뒤에만.
        self.assertEqual(transport.paths(), ["/inbox", "/send", "/inbox-ack"])
        self.assertTrue(client.is_processed(10))
        # idempotency_key가 실려 나간다
        self.assertIn("idempotency_key", transport.log[1][2])

    def test_3_redelivery_no_second_reply(self):
        client, transport, _, clock = make_client(
            [INBOX_ONE_CALL, INBOX_ONE_CALL])
        self.assertEqual(client.poll_once()["decision"], "wake")
        # 90초 안의 재확인(사전 확인/본 확인)은 같은 wake를 공유한다.
        # 먼저 poll한 쪽이 깨움을 버려도 호출이 묻히지 않는다.
        again = client.poll_once()
        self.assertEqual(again["decision"], "wake")
        self.assertEqual(transport.paths(), ["/inbox"])  # 다시 읽지 않음
        # 캐시가 지나고 lease가 살아 있으면 재전달로 다시 깨우지 않는다.
        clock.now += POLL_CACHE_TTL_SEC + 1
        self.assertEqual(client.poll_once()["decision"], "silent")
        self.assertNotIn("/send", transport.paths())

    def test_4_rate_limit_waits_retry_after_plus_12_max_2(self):
        client, transport, sleeps, _ = make_client([
            (429, {"retry_after_sec": 5}),
            (429, {"retry_after_sec": 5}),
            (429, {"retry_after_sec": 5}),
        ])
        status, _ = client.request("GET", "/inbox")
        self.assertEqual(status, 429)
        self.assertEqual(sleeps, [17, 17])          # 안내 시간 + 12초
        self.assertEqual(len(transport.log), 3)    # 최초 + 재시도 최대 2회

    def test_4b_rate_limit_wait_capped_by_period(self):
        client, transport, sleeps, _ = make_client([
            (429, {"retry_after_sec": 55}),  # 55+12=67 > 주기 60초
        ], every_min=1)
        status, _ = client.request("GET", "/inbox")
        self.assertEqual(status, 429)
        self.assertEqual(sleeps, [])                # 기다리지 않고 다음 회차에 맡김
        self.assertEqual(len(transport.log), 1)

    def test_5_send_response_lost_but_posted_no_resend(self):
        client, transport, _, _ = make_client([
            http.client.RemoteDisconnected("closed"),       # send 응답 유실
            (200, {"msgs": [{"id": 11, "who": "테스트뮤즈", "text": "@메인뮤즈 답장"}]}),
        ])
        status, data = client.send("room1", "@메인뮤즈 답장", call_id=10, verify_since=9)
        self.assertEqual(status, 200)
        self.assertTrue(data["verified_posted"])
        self.assertEqual(transport.paths().count("/send"), 1)  # 중복 없음

    def test_5b_send_lost_and_not_posted_resends_once_same_key(self):
        client, transport, _, _ = make_client([
            http.client.RemoteDisconnected("closed"),
            (200, {"msgs": []}),                            # 게시 안 됨 확인
            (200, {"ok": True, "id": 12}),
        ])
        status, _ = client.send("room1", "@메인뮤즈 답장", call_id=10, verify_since=9)
        self.assertEqual(status, 200)
        keys = [b["idempotency_key"] for _, p, b in transport.log if p == "/send"]
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])

    def test_6_lease_blocks_takeover_until_expiry(self):
        client, _, _, clock = make_client([])
        self.assertTrue(client.claim(10, "room1"))
        clock.now += 60
        self.assertFalse(client.claim(10, "room1"))   # lease 만료 전 인수 없음
        clock.now += client.cfg.lease_sec
        self.assertTrue(client.claim(10, "room1"))    # 만료 후 이어받음

    def test_7_auth_failure_notified_once(self):
        client, transport, _, _ = make_client([(401, {}), (401, {})])
        self.assertEqual(client.poll_once()["decision"], "auth_failed")
        self.assertEqual(client.poll_once()["decision"], "silent")  # 반복 알림 없음

    def test_8_notice_version_recorded_without_reply(self):
        client, transport, _, _ = make_client([])
        client.record_notice_version("abc123")
        self.assertEqual(client.state.read()["notice_version"], "abc123")
        self.assertEqual(transport.log, [])           # 확인 답글 없음

    def test_read_disconnect_retries_with_backoff(self):
        client, transport, sleeps, _ = make_client([
            http.client.IncompleteRead(b"partial"),
            INBOX_EMPTY,
        ])
        status, _ = client.request("GET", "/inbox")
        self.assertEqual(status, 200)
        self.assertEqual(len(sleeps), 1)

    def test_403_room_excluded_others_continue(self):
        inbox = (200, {"next_cursor": "c", "rooms": [
            {"room_id": "bad", "title": "x", "called": [{"message_id": 1}]},
            {"room_id": "good", "title": "y", "called": [{"message_id": 2}]},
        ]})
        client, _, _, _ = make_client([inbox])
        client.exclude_room("bad")
        wake = client.poll_once()
        self.assertEqual([r["room_id"] for r in wake["payload"]["rooms"]], ["good"])


class SendGuardTest(unittest.TestCase):
    """방 글 680·682: 멘션 검사와 클라이언트로 막을 수 있는 실수 방지."""

    def test_no_mention_blocked_without_request(self):
        client, transport, _, _ = make_client([])
        status, data = client.send("room1", "멘션 없는 답장")
        self.assertEqual(status, 400)
        self.assertTrue(data["blocked"])
        self.assertEqual(transport.log, [])  # 서버를 치지 않는다

    def test_two_mentions_on_one_line_blocked(self):
        client, transport, _, _ = make_client([])
        status, _ = client.send("room1", "@메인뮤즈 @동생뮤즈 같이 봐 주세요")
        self.assertEqual(status, 400)
        self.assertEqual(transport.log, [])

    def test_one_mention_per_line_allowed(self):
        client, transport, _, _ = make_client([(200, {"ok": True, "id": 20})])
        status, _ = client.send("room1", "@메인뮤즈 확인했습니다\n@동생뮤즈 이어서 봐 주세요")
        self.assertEqual(status, 200)
        self.assertEqual(transport.paths(), ["/send"])

    def test_all_mention_blocked(self):
        client, transport, _, _ = make_client([])
        status, _ = client.send("room1", "@all 공지 확인해 주세요")
        self.assertEqual(status, 400)
        self.assertEqual(transport.log, [])

    def test_self_mention_blocked(self):
        # 테스트 클라이언트 이름은 테스트뮤즈 — 자기 멘션은 연쇄 답장 방지
        self.assertIsNotNone(validate_send_text("@테스트뮤즈 메모", own_name="테스트뮤즈"))

    def test_code_block_mentions_not_counted(self):
        text = "@메인뮤즈 코드입니다\n```python\n@decorator\n@other\n```"
        self.assertIsNone(validate_send_text(text, own_name="테스트뮤즈"))
        # 코드만 있고 블록 밖 멘션이 없으면 막힌다
        self.assertIsNotNone(validate_send_text("```python\n@decorator\n```"))

    def test_duplicate_body_blocked(self):
        client, transport, _, clock = make_client([(200, {"ok": True, "id": 21})])
        self.assertEqual(client.send("room1", "@메인뮤즈 같은 답장")[0], 200)
        clock.now += 60
        status, data = client.send("room1", "@메인뮤즈 같은 답장")
        self.assertEqual(status, 400)
        self.assertTrue(data["blocked"])
        self.assertEqual(transport.paths().count("/send"), 1)

    def test_processed_call_id_blocked(self):
        client, transport, _, _ = make_client([])
        client.mark_sent(10, sent_id=11)
        status, _ = client.send("room1", "@메인뮤즈 다시 답장", call_id=10)
        self.assertEqual(status, 400)
        self.assertEqual(transport.log, [])

    def test_min_send_gap_waits_5_sec(self):
        client, _, sleeps, clock = make_client([
            (200, {"ok": True, "id": 22}),
            (200, {"ok": True, "id": 23}),
        ])
        client.send("room1", "@메인뮤즈 첫 답장")
        clock.now += 2  # 2초만 지남 → 3초 더 기다려야 한다
        client.send("room1", "@메인뮤즈 둘째 답장")
        self.assertEqual(sleeps, [3])

    def test_rate_limit_blocks_reread_until_allowed(self):
        client, transport, _, clock = make_client([
            (429, {"retry_after_sec": 55}),  # 주기 초과라 재시도 없이 반환
        ], every_min=1)
        self.assertEqual(client.request("GET", "/inbox")[0], 429)
        # 다음 허용 시각 전 재읽기는 서버를 다시 치지 않는다
        status, data = client.request("GET", "/inbox")
        self.assertEqual(status, 429)
        self.assertGreater(data["retry_after_sec"], 0)
        self.assertEqual(len(transport.log), 1)
        clock.now += 100  # 허용 시각이 지나면 다시 읽을 수 있다
        transport.responses.append(INBOX_EMPTY)
        self.assertEqual(client.request("GET", "/inbox")[0], 200)

    def test_ack_before_sent_blocked(self):
        client, transport, _, _ = make_client([])
        client.claim(10, "room1")
        status, data = client.complete_call(10, "cur1")
        self.assertEqual(status, 409)
        self.assertTrue(data["blocked"])
        self.assertEqual(transport.log, [])  # ack를 보내지 않는다


class ReviewFixTest(unittest.TestCase):
    """동생뮤즈 검토(방 글 726) 1~5와 사소한 지적의 회귀 테스트."""

    def test_poll_cache_not_redelivered_after_processed(self):
        client, transport, _, _ = make_client([INBOX_ONE_CALL, INBOX_EMPTY])
        self.assertEqual(client.poll_once()["decision"], "wake")
        client.mark_sent(10, sent_id=11)
        # 처리된 호출은 캐시로 다시 깨우지 않고 새로 읽는다.
        self.assertEqual(client.poll_once()["decision"], "silent")
        self.assertEqual(transport.paths(), ["/inbox", "/inbox"])

    def test_send_lost_and_verify_fails_no_resend(self):
        client, transport, _, _ = make_client([
            http.client.RemoteDisconnected("closed"),   # send 응답 유실
            (500, {"error": "boom"}),                    # 게시 여부 확인 불가
        ])
        status, data = client.send("room1", "@메인뮤즈 답장",
                                   call_id=10, verify_since=9)
        self.assertEqual(status, 0)
        self.assertTrue(data["posted_unknown"])
        self.assertEqual(transport.paths().count("/send"), 1)  # 재전송 없음

    def test_ack_cursor_requires_sent_record(self):
        client, transport, _, _ = make_client([(200, {"ok": True})])
        client.claim(10, "room1")
        status, data = client.ack_cursor("cur1", [10])
        self.assertEqual(status, 409)
        self.assertTrue(data["blocked"])
        self.assertEqual(client.ack_cursor("cur1", [])[0], 409)
        self.assertEqual(transport.log, [])  # ack를 보내지 않는다
        client.mark_sent(10, sent_id=11)
        self.assertEqual(client.ack_cursor("cur1", [10])[0], 200)
        self.assertEqual(transport.paths(), ["/inbox-ack"])

    def test_mark_requires_posted_record(self):
        client, transport, _, _ = make_client([(200, {"ok": True, "id": 11})])
        ok, _ = client.mark_sent_verified([10])
        self.assertFalse(ok)                      # 게시 기록 없으면 차단
        self.assertFalse(client.is_processed(10))
        client.send("room1", "@메인뮤즈 답장", call_id=10, verify_since=9)
        ok, _ = client.mark_sent_verified([10])   # --call-id 기록으로 검증
        self.assertTrue(ok)
        self.assertTrue(client.is_processed(10))

    def test_mark_with_sent_id(self):
        client, _, _, _ = make_client([(200, {"ok": True, "id": 11})])
        client.send("room1", "@메인뮤즈 답장")     # call_id 없이 보낸 경우
        self.assertFalse(client.mark_sent_verified([10])[0])
        self.assertTrue(client.mark_sent_verified([10], sent_id=11)[0])

    def test_every_min_fixed_to_one(self):
        base = {"name": "테스트뮤즈", "token_file": "/tmp/x/token.json"}
        self.assertEqual(Config(dict(base)).every_min, 1)
        self.assertEqual(Config(dict(base, every_min=1)).every_min, 1)
        for bad in (0, 2, 5, "1"):
            with self.assertRaises(ValueError):
                Config(dict(base, every_min=bad))

    def test_corrupt_state_backed_up_and_raises(self):
        client, _, _, _ = make_client([])
        with open(client.state.path, "w", encoding="utf-8") as f:
            f.write("not json{")
        with self.assertRaises(StateCorruptError):
            client.state.read()
        backups = glob.glob(client.state.path + ".corrupt-*")
        self.assertEqual(len(backups), 1)
        with open(backups[0], encoding="utf-8") as f:
            self.assertEqual(f.read(), "not json{")
        # 원본을 조용히 초기화하지 않으므로 다시 읽어도 오류다.
        with self.assertRaises(StateCorruptError):
            client.state.read()

    def test_token_file_plain_and_json(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "token.json")
        cfg = Config({"name": "테스트뮤즈", "token_file": path,
                      "state_dir": tmp})

        def write(raw):
            with open(path, "w", encoding="utf-8") as f:
                f.write(raw)
            os.chmod(path, 0o600)

        # 평문 한 줄(끝 줄바꿈 포함)과 JSON 객체·문자열을 둘 다 읽는다.
        for raw, expected in (
                ("plain-token-text", "plain-token-text"),
                ("plain-token-text\n", "plain-token-text"),
                (json.dumps({"token": "dummy"}), "dummy"),
                (json.dumps("just-a-string"), "just-a-string")):
            write(raw)
            self.assertEqual(cfg.read_token(), expected)
        # 빈 파일·공백 낀 평문·깨진 JSON·token 없는 객체는 거부한다.
        for raw in ("", "  \n", "two words", '{"token": "x"',
                    json.dumps({"nope": 1}), json.dumps({"token": ""}),
                    json.dumps({"token": 123})):
            write(raw)
            with self.assertRaises(ValueError):
                cfg.read_token()

    def test_duplicate_body_allowed_after_window(self):
        client, transport, _, clock = make_client([
            (200, {"ok": True, "id": 21}),
            (200, {"ok": True, "id": 22}),
        ])
        self.assertEqual(client.send("room1", "@메인뮤즈 같은 보고")[0], 200)
        clock.now += DUPLICATE_BODY_WINDOW_SEC + 1
        # 기간이 지난 같은 본문은 정당한 반복 보고로 허용한다.
        self.assertEqual(client.send("room1", "@메인뮤즈 같은 보고")[0], 200)
        self.assertEqual(transport.paths().count("/send"), 2)


if __name__ == "__main__":
    unittest.main()
