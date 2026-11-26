import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from check_bot import CheckError, add_version_events, summarize


class BotCheckTests(unittest.TestCase):
    def setUp(self):
        self.payload = {"ok": True, "identity": "bot", "data": {"app": {
            "app_id": "cli_test", "app_name": "test", "online_version_id": "v1",
            "scopes": [{"scope": "im:chat.members:read", "token_types": ["user"]},
                       {"scope": "im:message:send_as_bot", "token_types": ["tenant"]}],
            "callback_info": {"callback_type": "websocket", "subscribed_callbacks": ["card.action.trigger"]},
            "app_secret": "must-not-be-retained", "redirect_urls": ["sensitive-url"],
        }}}

    def test_user_scope_is_not_treated_as_bot_permission(self):
        report = summarize(self.payload, "cli_test", ["im:chat.members:read"], ["im:message:send_as_bot"])
        self.assertEqual(report["required_direct_match_count"], 0)
        self.assertEqual(report["required_scopes_only_enabled_for_user"], ["im:chat.members:read"])
        self.assertTrue(report["dm_required_scopes_present"])

    def test_callback_list_cannot_determine_event_subscription(self):
        report = summarize(self.payload, "cli_test", [], [])
        self.assertEqual(report["callback_type"], "websocket")
        self.assertIsNone(report["message_receive_event_subscribed"])
        self.payload["data"]["app"]["callback_info"]["subscribed_callbacks"].append("im.message.receive_v1")
        self.assertIsNone(summarize(self.payload, "cli_test", [], [])["message_receive_event_subscribed"])

    def version(self, infos):
        return {"ok": True, "identity": "bot", "data": {"app_version": {
            "app_id": "cli_test", "version_id": "v1", "version": "1.0.0",
            "event_infos": infos, "events": ["接收消息"],
        }}}

    def test_online_event_present_even_when_callback_list_has_only_card(self):
        report = add_version_events(summarize(self.payload, "cli_test", [], []),
                                    self.version([{"event_type": "im.message.receive_v1"}]),
                                    "cli_test", "v1")
        self.assertTrue(report["message_receive_event_subscribed"])
        self.assertEqual(report["event_subscription_verification"], "verified_current_online_version")

    def test_confirmed_version_event_list_can_establish_absence(self):
        report = add_version_events(summarize(self.payload, "cli_test", [], []),
                                    self.version([{"event_type": "im.chat.member.bot.added_v1"}]),
                                    "cli_test", "v1")
        self.assertFalse(report["message_receive_event_subscribed"])

    def test_wrong_version_or_failed_request_is_unknown_not_missing(self):
        initial = summarize(self.payload, "cli_test", [], [])
        report = add_version_events(initial, self.version([]), "cli_test", "new_online_version")
        self.assertIsNone(report["message_receive_event_subscribed"])
        report = add_version_events(initial, {"ok": False}, "cli_test", "v1")
        self.assertIsNone(report["message_receive_event_subscribed"])

    def test_localized_event_names_alone_are_not_treated_as_missing(self):
        version = self.version([])
        del version["data"]["app_version"]["event_infos"]
        report = add_version_events(summarize(self.payload, "cli_test", [], []), version, "cli_test", "v1")
        self.assertIsNone(report["message_receive_event_subscribed"])

    def test_secret_fields_are_not_copied_into_report(self):
        report = summarize(self.payload, "cli_test", [], [])
        self.assertNotIn("must-not-be-retained", str(report))
        self.assertNotIn("sensitive-url", str(report))

    def test_different_app_or_identity_fails_closed(self):
        with self.assertRaises(CheckError):
            summarize(self.payload, "cli_other", [], [])
        self.payload["identity"] = "user"
        with self.assertRaises(CheckError):
            summarize(self.payload, "cli_test", [], [])

    def test_missing_subscription_metadata_is_unknown(self):
        payload = copy.deepcopy(self.payload)
        del payload["data"]["app"]["callback_info"]["subscribed_callbacks"]
        self.assertIsNone(summarize(payload, "cli_test", [], [])["message_receive_event_subscribed"])


if __name__ == "__main__":
    unittest.main()
