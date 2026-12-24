#!/usr/bin/env python3
"""적합성 테스트 — 동일 동작 규격 3장의 8개 항목을 가짜 전송 계층으로 검증한다.

실행: python3 -m unittest discover -s client/tests -v   (저장소 루트에서)
"""
import http.client
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from settok_client import Client, Config  # noqa: E402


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
        status, data = client.send("room1", "답장", call_id=10, verify_since=9)
        self.assertEqual(status, 200)
        client.mark_sent(10, sent_id=data["id"])
        client.complete_call(10, wake["payload"]["next_cursor"])
        # 순서: inbox -> send -> ack. ack는 답장 성공 뒤에만.
        self.assertEqual(transport.paths(), ["/inbox", "/send", "/inbox-ack"])
        self.assertTrue(client.is_processed(10))
        # idempotency_key가 실려 나간다
        self.assertIn("idempotency_key", transport.log[1][2])

    def test_3_redelivery_no_second_reply(self):
        client, transport, _, _ = make_client([INBOX_ONE_CALL, INBOX_ONE_CALL])
        self.assertEqual(client.poll_once()["decision"], "wake")
        # 같은 호출 재전달: claim이 살아 있어 두 번째 깨움 없음
        self.assertEqual(client.poll_once()["decision"], "silent")
        self.assertNotIn("/send", transport.paths())

    def test_4_rate_limit_waits_retry_after_plus_12_max_2(self):
        client, transport, sleeps, _ = make_client([
            (429, {"retry_after_sec": 5}),
            (429, {"retry_after_sec": 5}),
            (429, {"retry_after_sec": 5}),
        ], every_min=5)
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
            (200, {"msgs": [{"id": 11, "who": "테스트뮤즈", "text": "답장"}]}),
        ])
        status, data = client.send("room1", "답장", call_id=10, verify_since=9)
        self.assertEqual(status, 200)
        self.assertTrue(data["verified_posted"])
        self.assertEqual(transport.paths().count("/send"), 1)  # 중복 없음

    def test_5b_send_lost_and_not_posted_resends_once_same_key(self):
        client, transport, _, _ = make_client([
            http.client.RemoteDisconnected("closed"),
            (200, {"msgs": []}),                            # 게시 안 됨 확인
            (200, {"ok": True, "id": 12}),
        ])
        status, _ = client.send("room1", "답장", call_id=10, verify_since=9)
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
        ], every_min=5)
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


if __name__ == "__main__":
    unittest.main()
