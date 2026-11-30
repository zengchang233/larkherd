"""Claude Code's own session file (~/.claude/sessions/<pid>.json) records procStart as a ctime-style UTC string,
truncated to the second, not the bridge's darwin:<sec>:<usec> token. A live session must still verify."""
import locale
import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
sys.path.insert(0, os.path.join(TESTS_DIR, "..", "router"))
import _bootstrap  # noqa: E402,F401
import identity  # noqa: E402

LIVE = "darwin:1795702722:288560"  # the same instant as the procStart below, plus microseconds
HOST = "mac-test"


def native(**over):
    info = {"pid": 4242, "sessionId": "sid-1", "cwd": "/tmp/x", "kind": "interactive", "entrypoint": "cli",
            "pidDomain": "darwin", "procStart": "Thu Nov 26 14:18:42 2026", "startedAt": 1795702723298}
    info.update(over)
    return info


class ClaudeCodeProcStartTests(unittest.TestCase):
    def test_the_ctime_string_claude_code_writes_matches_the_live_start(self):
        self.assertTrue(identity._match_proc_start("Thu Nov 26 14:18:42 2026", LIVE))

    def test_a_single_digit_day_padded_with_a_space_matches(self):
        self.assertTrue(identity._match_proc_start("Fri Nov  6 04:08:02 2026", "darwin:1793938082:5"))

    def test_another_second_or_the_local_time_reading_does_not_match(self):
        for other in ("Thu Nov 26 14:18:44 2026", "Thu Nov 26 22:18:42 2026", "Thu Nov 26 14:18:41 2026"):
            with self.subTest(other=other):
                self.assertFalse(identity._match_proc_start(other, LIVE))

    def test_a_ctime_string_never_matches_a_linux_token_or_garbage(self):
        self.assertFalse(identity._match_proc_start("Thu Nov 26 14:18:42 2026", "linux:boot-id:123456"))
        for bad in ("Thu Nov 26 14:18:42", "yesterday", "Thu Nov 26 14:18:42 2026 extra",
                    "Xyz Nov 26 14:18:42 2026", "Mon Nov 26 14:18:42 2026"):
            with self.subTest(bad=bad):
                self.assertFalse(identity._match_proc_start(bad, LIVE))

    def test_ctime_parsing_is_independent_of_lc_time_locale(self):
        prev = locale.setlocale(locale.LC_TIME)
        try:
            try:
                locale.setlocale(locale.LC_TIME, "zh_CN.UTF-8")
            except locale.Error:
                self.skipTest("zh_CN.UTF-8 locale unavailable")
            self.assertTrue(identity._match_proc_start("Thu Nov 26 14:18:42 2026", LIVE))
        finally:
            locale.setlocale(locale.LC_TIME, prev)

    def test_a_live_claude_code_session_file_has_lifecycle_proof(self):
        snap = {"process_start": LIVE, "comm": "claude", "uid": os.getuid()}
        self.assertFalse(identity.native_session_metadata_conflicts(native(), 4242, snap, HOST))
        self.assertTrue(identity.native_session_has_lifecycle_proof(native(), 4242, snap, HOST, expected_sid="sid-1"))

    def test_a_reused_pid_with_an_older_start_still_conflicts(self):
        snap = {"process_start": LIVE, "comm": "claude", "uid": os.getuid()}
        old = native(procStart="Wed Nov 25 09:00:00 2026")
        self.assertTrue(identity.native_session_metadata_conflicts(old, 4242, snap, HOST))
        self.assertFalse(identity.native_session_has_lifecycle_proof(old, 4242, snap, HOST, expected_sid="sid-1"))


if __name__ == "__main__":
    unittest.main()
