import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401
import common  # noqa: E402

E429 = "api internal SDK returned an invalid JSON response: failed to parse TAT response (HTTP 429): invalid character"
E502 = "api internal SDK returned an invalid JSON response: failed to parse TAT response (HTTP 502): bad gateway"
E400 = "api internal SDK returned an invalid JSON response: failed to parse TAT response (HTTP 400): bad request"


class TatRetry(unittest.TestCase):
    def test_which_token_errors_are_waited_out(self):
        self.assertTrue(common.tat_transient(E429))
        self.assertTrue(common.tat_transient(E502))
        self.assertFalse(common.tat_transient(E400))
        self.assertFalse(common.tat_transient("api 230099 bad card"))
        self.assertFalse(common.tat_transient(None))

    def test_card_retries_a_token_5xx_with_the_same_key(self):
        sent, sleeps = [], []

        def sender(item):
            sent.append(item["key"])
            return (False, None, E502) if len(sent) < 3 else (True, "om_1", "")
        mid, err = common.send_card({"elements": []}, chat_id="oc_x", sender=sender, sleep=sleeps.append)
        self.assertEqual(mid, "om_1")
        self.assertEqual(len(set(sent)), 1)  # one idempotency key: a repeat can never post twice
        self.assertEqual(sleeps, [5, 10])

    def test_a_bad_card_is_not_retried(self):
        sent = []
        mid, err = common.send_card({"elements": []}, chat_id="oc_x",
                                    sender=lambda item: sent.append(1) or (False, None, "api 230099 bad card"),
                                    sleep=lambda s: None)
        self.assertIsNone(mid)
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
