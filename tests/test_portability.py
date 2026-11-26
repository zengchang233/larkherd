"""Things a fresh setup trips over: host names (short or fully qualified), the Lark brand's host, optional agent CLIs,
PATH after a reboot, and the generic renewal word."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
import access_gate  # noqa: E402
import clusters  # noqa: E402
import config  # noqa: E402
import netcheck  # noqa: E402
import server_bridge  # noqa: E402
import server_keepalive  # noqa: E402


class HostNames(unittest.TestCase):
    def test_exact_or_short_name_matches_either_way(self):
        self.assertTrue(clusters.host_matches("login-a", "login-a"))
        self.assertTrue(clusters.host_matches("login-a", "login-a.example.internal"))
        self.assertTrue(clusters.host_matches("login-a.example.internal", "login-a"))
        self.assertTrue(clusters.host_matches("Login-A", "login-a"))
        self.assertFalse(clusters.host_matches("login-a", "login-b.example.internal"))
        self.assertFalse(clusters.host_matches("", "login-a"))

    def test_node_for_a_fully_qualified_machine_name(self):
        nodes = {"server-a": "login-a", "server-b": "login-b"}
        self.assertEqual(clusters.node_for_host(nodes, "login-b.example.internal"), "server-b")
        self.assertEqual(clusters.node_for_host(nodes, "other"), "")
        with patch.object(server_bridge.socket, "gethostname", return_value="login-a.example.internal"):
            self.assertEqual(server_bridge.this_node(nodes), "server-a")


class Brand(unittest.TestCase):
    def test_lark_by_default_feishu_when_set(self):
        saved = getattr(config, "LARK_BRAND", None)
        try:
            config.LARK_BRAND = "lark"
            self.assertEqual(netcheck.lark_host(), "https://open.larksuite.com")
            config.LARK_BRAND = "feishu"
            self.assertEqual(netcheck.lark_host(), "https://open.feishu.cn")
            self.assertIn("https://open.feishu.cn/", clusters.check_script())
            config.LARK_BRAND = "something-else"
            self.assertEqual(netcheck.lark_host(), "https://open.larksuite.com")
        finally:
            config.LARK_BRAND = saved

    def test_reachable_probes_the_brand_host(self):
        seen = []
        with patch.object(netcheck, "reachable", side_effect=lambda url: seen.append(url) or True), \
                patch.object(config, "LARK_BRAND", "feishu", create=True):
            self.assertTrue(netcheck.lark_reachable())
        self.assertEqual(seen, ["https://open.feishu.cn/"])


class ClusterCheck(unittest.TestCase):
    def test_codex_agy_and_tmux_are_optional(self):
        name = next(n for n, c in clusters.load().items() if (c.get("reach") or {}).get("mac"))
        hosts = clusters.load()[name]["hosts"]
        by_target = {h["ssh"]: (label, h) for label, h in hosts.items()}

        def answer(label, host):
            return "\n".join([f"hostname={host.get('hostname') or label}.example.internal",
                              "tool:herdr=/x/herdr", "tool:claude=/x/claude", "tool:codex=MISSING", "tool:agy=MISSING",
                              "tool:python3=/usr/bin/python3", "tool:tmux=MISSING", "herdr_version=herdr 0.9.5",
                              f"herdr_session_rc={clusters.herdr_session(label)}", "home_fs=nfs x", "lark=200"]) + "\n"

        def run(cmd, **kw):
            target = cmd[cmd.index("BatchMode=yes") + 1]
            return subprocess.CompletedProcess(cmd, 0, answer(*by_target[target]).encode(), b"")
        with patch("builtins.print") as pr:
            rc = clusters.check(name, run=run)
        printed = "\n".join(str(c.args[0]) for c in pr.call_args_list if c.args)
        self.assertNotIn("缺 codex", printed)
        self.assertIn("没装 codex、agy、tmux", printed)
        self.assertNotIn("缺 tmux", printed)
        self.assertNotIn("主机名是", printed)  # a fully qualified answer matches the short configured name
        if not (clusters.load()[name].get("reach") or {}).get("server", "").startswith("ssh@"):
            self.assertEqual(rc, 0)


class BootPath(unittest.TestCase):
    def test_scripts_put_local_bin_first(self):
        for script in (server_keepalive.BOOT_SH, server_keepalive.RUN_NODE_SH):
            lines = script.splitlines()
            self.assertIn(server_keepalive.PATH_LINE, lines)
            self.assertLess(lines.index(server_keepalive.PATH_LINE),
                            next(i for i, ln in enumerate(lines) if "python3" in ln))

    def test_cron_like_environment_finds_tools_in_local_bin(self):
        with tempfile.TemporaryDirectory() as home:
            tool = Path(home) / ".local" / "bin" / "toolprobe"
            tool.parent.mkdir(parents=True)
            tool.write_text("#!/bin/sh\necho found\n")
            tool.chmod(0o755)
            res = subprocess.run(["/bin/bash", "-c", server_keepalive.PATH_LINE + "\ntoolprobe"],
                                 env={"HOME": home, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        self.assertEqual(res.stdout.strip(), "found")

    def test_env_for_herdr_starts_with_local_bin_and_configured_tool_folders(self):
        with patch.object(config, "LARK_CLI", "/opt/tools/bin/lark-cli", create=True), \
                patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            env = server_keepalive._env("server-a")
        parts = env["PATH"].split(os.pathsep)
        self.assertEqual(parts[0], str(Path.home() / ".local" / "bin"))
        self.assertIn("/opt/tools/bin", parts)
        self.assertEqual(parts[-2:], ["/usr/bin", "/bin"])
        self.assertEqual(env["HERDR_SESSION"], "server-a")


class RenewWords(unittest.TestCase):
    def test_generic_word_and_local_aliases(self):
        self.assertIn("/renew", access_gate.renew_words())
        with patch.object(config, "ACCESS_GATE", dict(config.ACCESS_GATE, renew_words=["/Again"])):
            self.assertEqual(access_gate.renew_words(), ("/renew", "/again"))


if __name__ == "__main__":
    unittest.main()
