import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from collectors import codex_resets


class RedeemCreditTest(unittest.TestCase):
    attempt = "437fcda2-2021-46fd-af0d-d604c83ae524"

    def setUp(self):
        # An unmocked test path must never run the installed CLI.
        binary = patch.object(codex_resets, "_binary", return_value=None)
        self.binary = binary.start()
        self.addCleanup(binary.stop)
        self.deadline = int(time.time()) + 3600
        self.card = dict(id="private-card", status="available", resetType="codexRateLimits",
                         expiresAt=self.deadline)
        self.week = dict(windowDurationMins=10080, usedPercent=66, resetsAt=self.deadline)
        self.limits = dict(limitId="codex", primary=self.week, secondary=None)
        self.account = dict(accountId="private-account", rateLimits=self.limits,
                            rateLimitResetCredits=dict(availableCount=1, credits=[self.card]))

    def session(self, result):
        session = patch.object(codex_resets, "_session")
        connection = Mock()
        session.start().return_value.__enter__.return_value = (connection, result)
        self.addCleanup(session.stop)
        return connection

    def test_protocol_binds_earliest_card_to_one_request_and_rereads_without_a_turn(self):
        cards = [dict(self.card, id="permanent", expiresAt=None),
                 dict(self.card, id="later", expiresAt=self.deadline + 600), self.card]
        self.account["rateLimitResetCredits"] = dict(availableCount=3, credits=cards)
        restored = dict(self.limits, primary=dict(self.week, usedPercent=0))
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "requests"
            exe = Path(directory) / "codex"
            exe.write_text(f"""#!/usr/bin/env python3
import json
import sys
assert sys.argv[1:] == ['app-server', '--listen', 'stdio://']
for line in sys.stdin:
    with open({str(log)!r}, "a") as handle:
        handle.write(line)
    request = json.loads(line)
    if 'id' not in request:
        continue
    results = {{1: {{}}, 2: {self.account!r}, 3: {{'outcome':'reset'}},
               4: {{'accountId':'private-account', 'rateLimits':{restored!r}}}}}
    print(json.dumps({{'method':'unrelated', 'params':{{}}}}))
    print(json.dumps({{'id':request['id'], 'result':results[request['id']]}}), flush=True)
""")
            exe.chmod(0o700)
            self.binary.return_value = str(exe)
            public, target = codex_resets.preview()
            self.assertEqual(public, dict(outcome="ready", windows=[dict(minutes=10080, remaining=34)],
                                          expires_at=self.deadline, available_count=3))
            self.assertNotIn("private", repr(target))
            self.assertEqual(codex_resets.consume(target, self.attempt), ("reset", restored))
            requests = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([r["method"] for r in requests], ["initialize", "initialized",
                             "account/rateLimits/read"] * 2 + ["account/rateLimitResetCredit/consume",
                                                              "account/rateLimits/read"])
            self.assertEqual(requests[-2]["params"], {"creditId": "private-card", "idempotencyKey": self.attempt})

    def test_manual_threshold_applies_to_either_codex_window_only(self):
        short = dict(windowDurationMins=300, usedPercent=0)
        self.account["rateLimitsByLimitId"] = {"codex": dict(self.limits, primary=short, secondary=self.week)}
        self.account["rateLimits"] = dict(limitId="other", primary=dict(short, usedPercent=95))
        connection = self.session(self.account)
        self.week["usedPercent"] = 21
        public, target = codex_resets.preview()
        self.assertEqual(public["outcome"], "ready")
        self.assertEqual(public["windows"], [dict(minutes=300, remaining=100), dict(minutes=10080, remaining=79)])
        self.week["usedPercent"] = 20
        self.assertEqual(codex_resets.preview()[0]["outcome"], "nothingToReset")
        self.assertEqual(codex_resets.consume(target, self.attempt), ("nothingToReset", None))
        connection.request.assert_not_called()

    def test_missing_or_malformed_details_never_offer_redemption(self):
        for change in (dict(accountId=""), dict(rateLimits=None), dict(rateLimits=dict(limitId="other")),
                       dict(rateLimits=dict(primary=dict(self.week, usedPercent=True))),
                       dict(rateLimits=dict(primary=dict(self.week, resetsAt=1))),
                       dict(rateLimitResetCredits=dict(availableCount=2, credits=[self.card])),
                       dict(rateLimitResetCredits=dict(availableCount=1, credits=None)),
                       *(dict(rateLimitResetCredits=dict(availableCount=1, credits=[dict(self.card, **fields)]))
                         for fields in (dict(expiresAt=1), dict(status="redeemed"), dict(resetType="unknown"),
                                        dict(id=None)))):
            with self.subTest(change=change):
                self.session(dict(self.account, **change))
                public, target = codex_resets.preview()
                self.assertEqual(public["outcome"], "unavailable")
                self.assertIsNone(target)
        self.session(dict(self.account, rateLimitResetCredits=dict(availableCount=0)))
        self.assertEqual(codex_resets.preview()[0]["outcome"], "noCredit")

    def test_target_changes_cannot_spend_another_credit(self):
        connection = self.session(self.account)
        _, target = codex_resets.preview()
        self.assertEqual(codex_resets.consume(target, ""), ("unavailable", None))
        self.account["accountId"] = "other"
        self.assertEqual(codex_resets.consume(target, self.attempt), ("changed", None))
        self.account["accountId"] = "private-account"
        self.card["id"] = "other"
        self.assertEqual(codex_resets.consume(target, self.attempt), ("changed", None))
        connection.request.assert_not_called()

    def test_lost_reply_never_retries_or_leaks_failures(self):
        connection = self.session(self.account)
        _, target = codex_resets.preview()
        for response, expected in ((TimeoutError("private"), "unknown"), ({"outcome": "invalid"}, "unknown"),
                                   *[({"outcome": key}, key) for key in ("reset", "nothingToReset", "noCredit",
                                                                         "alreadyRedeemed")]):
            with self.subTest(expected=expected):
                connection.reset_mock()
                connection.request.side_effect = [response, ValueError("private")]
                self.assertEqual(codex_resets.consume(target, self.attempt), (expected, None))
                methods = [call.args[0] for call in connection.request.call_args_list]
                self.assertEqual(methods.count("account/rateLimitResetCredit/consume"), 1)
        connection.request.side_effect = [{"outcome": "reset"}, dict(self.account, accountId="other")]
        self.assertEqual(codex_resets.consume(target, self.attempt), ("reset", None))


class ResetCreditTest(unittest.TestCase):
    def test_read_only_handshake_and_minimal_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / "codex"
            exe.write_text("""#!/usr/bin/env python3
import json
import sys
def request():
    return json.loads(sys.stdin.readline())
assert sys.argv[1:] == ['app-server', '--listen', 'stdio://']
init = request()
assert init['method'] == 'initialize'
print(json.dumps({'id':init['id'], 'result':{}}), flush=True)
assert request()['method'] == 'initialized'
read = request()
assert read['method'] == 'account/rateLimits/read' and read['params'] == {}
print(json.dumps({'method':'unrelated', 'params':{}}), flush=True)
def card(status, expiry):
    return dict(id='private', resetType='codexRateLimits', status=status, expiresAt=expiry)
credits = [card('available',None), card('redeemed',300), card('available',500),
           card('redeeming',250), card('available',400), card('available',10)]
result = dict(accountId='private', rateLimits={'credits':{'balance':'25'}},
              rateLimitResetCredits=dict(availableCount=4, credits=credits))
print(json.dumps(dict(id=read['id'], result=result)), flush=True)
""")
            exe.chmod(0o700)
            with patch.object(codex_resets, "_binary", return_value=str(exe)), \
                    patch.object(time, "time", return_value=200):
                result, windows = codex_resets.fetch()
            self.assertEqual(result, {"available_count": 4, "expires_at": [400, 500, None]})
            self.assertFalse(windows)

    def test_unknown_zero_and_partial_details_are_distinct(self):
        for payload in (None, {}, {"rateLimits": {"credits": {"balance": "3"}}},
                        {"rateLimitResetCredits": None}, {"rateLimitResetCredits": {"availableCount": True}},
                        {"rateLimitResetCredits": {"availableCount": -1}}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                codex_resets._summary(payload, 100)
        for count in (0, 3):
            payload = {"rateLimitResetCredits": {"availableCount": count, "credits": None}}
            self.assertEqual(codex_resets._summary(payload, 100), {"available_count": count, "expires_at": []})
        details = [{"status": "available", "resetType": "codexRateLimits", "expiresAt": expiry}
                   for expiry in (600, 400, True, "bad", 100)]
        payload = {"rateLimitResetCredits": {"availableCount": 1, "credits": details}}
        self.assertEqual(codex_resets._summary(payload, 100), {"available_count": 1, "expires_at": [400]})

    def test_panel_never_queries_and_manual_sync_only_updates_cards(self):
        reader = codex_resets.Reader()
        release = threading.Event()
        self.addCleanup(release.set)

        def lookup():
            release.wait(2)
            return {"available_count": 1, "expires_at": [150]}, ({"id": "codex/primary"},)

        with patch.object(codex_resets, "fetch", side_effect=lookup) as fetch, \
                patch.object(time, "time", return_value=100) as clock:
            self.assertEqual(reader.read(), {"state": "idle"})
            fetch.assert_not_called()
            self.assertEqual(reader.read(force=True)["state"], "pending")
            self.assertEqual(reader.read(force=True)["state"], "pending")
            release.set()
            self.assertEqual(self.result(reader), dict(state="ok", available_count=1, expires_at=[150], checked_at=100))
            self.assertEqual(fetch.call_count, 1)
            self.assertFalse(reader.take_windows(changed=False))
            clock.return_value = 150
            fetch.side_effect = None
            fetch.return_value = (dict(available_count=0, expires_at=[]), ())
            self.assertEqual(reader.read(), {"state": "idle"})
            self.assertEqual(fetch.call_count, 1)
            reader.read(force=True)
            self.assertEqual(self.result(reader)["available_count"], 0)
            self.assertEqual(fetch.call_count, 2)
            fetch.side_effect = OSError("private")
            reader.read(force=True)
            self.assertEqual(self.result(reader), {"state": "error", "checked_at": 150})
            self.assertEqual(fetch.call_count, 3)
            clock.return_value += 301
            self.result(reader)
            self.assertEqual(fetch.call_count, 3)

    def test_idle_read_joins_sync_and_log_activity_discards_old_results(self):
        summary = dict(available_count=0, expires_at=[])
        windows = ({"id": "codex/primary"},)
        for change in ("inflight", "queued", "none"):
            with self.subTest(change=change):
                reader = codex_resets.Reader()
                release, wake = threading.Event(), threading.Event()

                def delayed():
                    release.wait(2)
                    return summary, windows

                with patch.object(codex_resets, "fetch", side_effect=delayed) as fetch:
                    reader.read(force=True)
                    reader.read(idle_wake=wake)
                    if change == "inflight":
                        self.assertFalse(reader.take_windows(changed=True))
                    release.set()
                    self.assertEqual(self.result(reader)["available_count"], 0)
                    fetch.assert_called_once()
                    self.assertEqual(wake.is_set(), change != "inflight")
                    self.assertEqual(reader.take_windows(changed=change == "queued"),
                                     windows if change == "none" else ())
                    self.assertFalse(reader.take_windows(changed=False))

    def test_pause_discards_response_from_previous_account(self):
        reader = codex_resets.Reader()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed():
            release.wait(2)
            return {"available_count": 1, "expires_at": []}, ({"id": "codex/primary"},)

        with patch.object(codex_resets, "fetch", side_effect=delayed):
            wake = threading.Event()
            reader.read(idle_wake=wake)
            previous = reader.worker
            reader.pause()
            release.set()
            previous.join(2)
        self.assertFalse(wake.is_set())
        self.assertFalse(reader.take_windows(changed=False))
        with patch.object(codex_resets, "fetch", return_value=({"available_count": 0, "expires_at": []}, ())):
            reader.read(force=True)
            self.assertEqual(self.result(reader)["available_count"], 0)

    def result(self, reader):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = reader.read()
            if result["state"] != "pending":
                return result
            time.sleep(.01)
        self.fail("reset card lookup did not finish")
