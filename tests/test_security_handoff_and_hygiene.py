"""Automated verification of standalone script isolation, repo hygiene, Linux test parity, and handoff docs."""
import ast
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

import platforms  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
ROUTER = REPO / "router"
TESTS = REPO / "tests"
DOCS = REPO / "docs"
SCRIPTS = REPO / "scripts"
HANDOFF = DOCS / "security-remediation-handoff.md"
SECRETSCAN = SCRIPTS / "secretscan.py"  # kept by the public repository only, not by the source folder
STANDALONE_SCRIPTS = ("remote_agent.py", "server_frontdesk_exec.py", "server_install.py")


def _load_secretscan():
    spec = importlib.util.spec_from_file_location("secretscan_mod", str(SECRETSCAN))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_SECRETSCAN = _load_secretscan() if SECRETSCAN.is_file() else None

# Patterns that must NEVER appear in docs/security-remediation-handoff.md.
_PRIVATE_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)"
)
_INTERNAL_HOST_RE = re.compile(
    r"(?i)\b(?:"
    r"(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3})"
    r"|(?:192\.168\.\d{1,3}\.\d{1,3})"
    r"|(?:172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})"
    r"|(?:[a-z0-9-]+\.(?:internal|corp|lan|intranet|bytedance\.net|byted\.org))"
    r")\b"
)


def scan_handoff_text(text: str) -> list:
    """Return list of (line_no, kind) violations if text contains secrets, private user paths, or internal hosts."""
    hits = []
    for n, line in enumerate((text or "").splitlines(), 1):
        for name, rx in _SECRETSCAN.RULES:
            m = rx.search(line)
            if not m:
                continue
            if name == "assigned-secret" and _SECRETSCAN.PLACEHOLDER.match(m.group(2)):
                continue
            hits.append((n, f"secret:{name}"))
        if _PRIVATE_PATH_RE.search(line):
            hits.append((n, "private_user_path"))
        if _INTERNAL_HOST_RE.search(line):
            hits.append((n, "internal_host_or_ip"))
    return hits


class StandaloneScriptIsolationTests(unittest.TestCase):
    def _run_isolated(self, script_path: Path) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / script_path.name
            shutil.copy2(script_path, dst)
            code = (
                "import importlib.util\n"
                f"spec = importlib.util.spec_from_file_location('isolated_mod', {str(dst)!r})\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n"
            )
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", code],
                cwd=td,
                capture_output=True,
                text=True,
                timeout=20,
            )

    def test_three_standalone_scripts_load_with_zero_local_imports_under_python_I_B(self):
        local_modules = {p.stem for p in ROUTER.glob("*.py")}
        for name in STANDALONE_SCRIPTS:
            src = ROUTER / name
            self.assertTrue(src.is_file(), f"missing standalone script {src}")

            # 1. Runtime isolated execution check under python3 -I -B in an empty temp dir.
            res = self._run_isolated(src)
            self.assertEqual(res.returncode, 0, f"{name} failed isolated load: {res.stderr}")

            # 2. Static AST check: zero top-level local imports for all 3 standalone scripts, and zero
            # deferred local imports anywhere (except server_install.py importing deployed server_keepalive).
            tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
            top_imports = set()
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top_imports.add(alias.name.split(".", 1)[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top_imports.add(node.module.split(".", 1)[0])
            bad_top = sorted((top_imports & local_modules) - {src.stem})
            self.assertEqual(bad_top, [], f"{name} has top-level local import(s): {bad_top}")

            all_imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        all_imports.add(alias.name.split(".", 1)[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    all_imports.add(node.module.split(".", 1)[0])
            allowed_deferred = {"server_keepalive"} if name == "server_install.py" else set()
            bad_local = sorted((all_imports & local_modules) - {src.stem} - allowed_deferred)
            self.assertEqual(bad_local, [], f"{name} imports local router module(s): {bad_local}")

    def test_negative_isolated_harness_rejects_local_repo_import(self):
        with tempfile.TemporaryDirectory() as td:
            bad_script = Path(td) / "bad_standalone.py"
            bad_script.write_text("import common\n", encoding="utf-8")
            res = self._run_isolated(bad_script)
            self.assertNotEqual(res.returncode, 0, "isolated harness must fail when importing local repo module")
            self.assertIn("ModuleNotFoundError", res.stderr)


class RepositoryHygieneAndPlatformTests(unittest.TestCase):
    def test_no_hardcoded_private_paths_or_stale_readonly_headers_or_leaky_fixtures(self):
        # 1. router/groups.py must not contain hardcoded user home paths.
        groups_src = (ROUTER / "groups.py").read_text(encoding="utf-8")
        self.assertIsNone(_PRIVATE_PATH_RE.search(groups_src), "router/groups.py contains hardcoded private path")

        # 2. router/remote_agent.py and router/remote_backend.py headers must not claim read-only.
        for name in ("remote_agent.py", "remote_backend.py"):
            head = "\n".join((ROUTER / name).read_text(encoding="utf-8").splitlines()[:25]).lower()
            self.assertNotIn("read-only", head, f"router/{name} still carries stale read-only docstring")

        # 3. tests/test_menus.py must use neutral fixture paths (no user home path or internal host).
        menus_src = (TESTS / "test_menus.py").read_text(encoding="utf-8")
        self.assertIsNone(_PRIVATE_PATH_RE.search(menus_src))
        self.assertIsNone(_INTERNAL_HOST_RE.search(menus_src))

    @unittest.skipUnless(SECRETSCAN.is_file(), "scripts/ 只在公开仓库里有，源码目录不带")
    def test_secretscan_zero_hits_across_tracked_repo_directories(self):
        for folder in (ROUTER, TESTS, DOCS, SCRIPTS):
            res = subprocess.run(
                [sys.executable, str(SCRIPTS / "secretscan.py"), str(folder)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, f"secretscan hit in {folder.name}:\n{res.stdout}\n{res.stderr}")

    def test_reboot_suite_passes_under_simulated_linux_platform(self):
        import test_reboot
        with patch.object(platforms, "current", return_value="linux"):
            suite = unittest.defaultTestLoader.loadTestsFromModule(test_reboot)
            res = unittest.TestResult()
            suite.run(res)
        self.assertEqual(res.errors, [], f"errors on simulated Linux: {res.errors}")
        self.assertEqual(res.failures, [], f"failures on simulated Linux: {res.failures}")
        self.assertGreater(res.testsRun, 10)

    def test_all_router_modules_import_cleanly_on_available_supported_pythons(self):
        candidates = []
        seen_real = set()
        for exe in (sys.executable, "/usr/bin/python3", shutil.which("python3.12"), shutil.which("python3.11"),
                    shutil.which("python3.10"), shutil.which("python3.9")):
            if not exe or not Path(exe).is_file():
                continue
            rp = str(Path(exe).resolve())
            if rp in seen_real:
                continue
            seen_real.add(rp)
            candidates.append(exe)
        self.assertTrue(candidates)
        code = (
            "import importlib, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(TESTS)!r})\n"
            "import _bootstrap\n"
            f"mods = sorted(p.stem for p in Path({str(ROUTER)!r}).glob('*.py') if p.stem != 'config' and '.' not in p.stem)\n"
            "for m in mods:\n"
            "    importlib.import_module(m)\n"
        )
        for exe in candidates:
            res = subprocess.run([exe, "-B", "-c", code], capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, f"{exe} failed importing router modules:\n{res.stderr}")


@unittest.skipUnless(HANDOFF.is_file() and SECRETSCAN.is_file(),
                     "交接文档是内部文档，公开仓库不带；scripts/ 只在公开仓库里有，源码目录不带")
class HandoffDocumentValidationTests(unittest.TestCase):
    def test_handoff_exists_has_all_four_chapters_and_matches_real_code_references(self):
        self.assertTrue(HANDOFF.is_file(), f"missing handoff doc: {HANDOFF}")
        text = HANDOFF.read_text(encoding="utf-8")

        # 1. Verify all 4 top-level chapters and their core topics exist.
        headings = [ln.strip() for ln in text.splitlines() if ln.startswith("## ")]
        self.assertEqual(len(headings), 4, f"expected exactly 4 chapters, got: {headings}")
        self.assertTrue(headings[0].startswith("## 1.") and "larkherd" in headings[0])
        self.assertTrue(headings[1].startswith("## 2.") and "Mac" in headings[1] and "Linux" in headings[1])
        self.assertTrue(headings[2].startswith("## 3.") and "人工核查" in headings[2])
        self.assertTrue(headings[3].startswith("## 4.") and "Batch 1" in headings[3] and "2C" in headings[3])

        for required_topic in (
            "docs/security.md",
            "scripts/sync-export.sh",
            "scripts/export-exclude.txt",
            "FUT-1",
            "frontdesk-exec.json",
            "procStart",
            "flock",
            "groups.json",
            "FUT-4",
            "claude.ai",
            "访客徽章",
            "delivery_unknown",
            "test_security_concurrency_outbox.py",
            "test_security_reliability_catchup.py",
            "test_security_handoff_and_hygiene.py",
        ):
            self.assertIn(required_topic, text, f"missing required topic {required_topic!r} in handoff doc")

        # 2. Every backticked repo source/test/script/doc file path must genuinely exist on disk.
        # (Exclude runtime-generated artifacts and wildcard patterns.)
        runtime_or_pattern = {
            "router/config.py",
            "router/clusters.json",
            "router/frontdesk-exec.json",
            "router/frontdesk-exec.lock",
            "router/frontdesk.process.json",
            "router/groups.json",
            "router/groups.resets.json",
            "router/state.json",
            "router/server_state.json",
            "router/remote_state.json",
            "router/group_style.json",
            "router/outbox.json",
            "router/outbox-rejected.json",
            "router/outbox.json.drain.lock",
            "router/sessions_registry.txt",
            "router/install.lock",
            "router/bridge.out",
            "router/consumer_stderr.log",
        }
        ref_rx = re.compile(r"`((?:router|tests|scripts|docs)/[A-Za-z0-9_.-]+\.(?:py|sh|md|txt|json))`")
        refs = sorted(set(ref_rx.findall(text)))
        self.assertGreaterEqual(len(refs), 25)
        for rel in refs:
            if rel in runtime_or_pattern or "*" in rel:
                continue
            self.assertTrue((REPO / rel).is_file(), f"handoff references non-existent file: {rel}")

        # 3. Verify referenced config keys, manifest constants, and CLI flags exist in implementation.
        expected_symbols = [
            (ROUTER / "bridge.py", "ENABLE_TEST_INJECTION"),
            (ROUTER / "groups.py", "REMOTE_INPUT_DEFAULT"),
            (ROUTER / "common.py", "REDACT_FILES"),
            (ROUTER / "common.py", "ASR_KEY_FILE"),
            (ROUTER / "server_frontdesk_exec.py", "frontdesk-exec.json"),
            (ROUTER / "server_frontdesk_exec.py", "frontdesk-exec.lock"),
            (ROUTER / "server_frontdesk_exec.py", "frontdesk.process.json"),
            (ROUTER / "server_install.py", "frontdesk-exec.json"),
            (REPO / "install.py", "--platform"),
            (REPO / "install.py", "--check"),
            (REPO / "install.py", "--dry-run"),
            (ROUTER / "server_deploy.py", '"push"'),
            (ROUTER / "server_deploy.py", "--app-id"),
            (ROUTER / "spawn_session.py", "--stdin-json"),
            (ROUTER / "spawn_worker.py", "--task"),
            (ROUTER / "notify.py", "--file"),
            (ROUTER / "ask.py", "--frontdesk"),
            (ROUTER / "service.py", "LC_ALL"),
        ]
        for path, token in expected_symbols:
            src = path.read_text(encoding="utf-8")
            self.assertIn(token, src, f"expected symbol/flag {token!r} missing from {path.relative_to(REPO)}")

    def test_negative_scanner_catches_leaks_and_handoff_has_zero_hits(self):
        # Negative self-check: scanner MUST fail on synthetic secrets, private paths, and internal hosts.
        # Assemble synthetic tokens via concatenation so static secret scanners report 0 hits on this test.
        fake_key = "sk-" + "live" + "0123456789abcdefghijkl"
        fake_path = "/" + "Users/" + "alice/work/repo"
        fake_host = "10." + "24.8.19"
        fake_corp = "build-01." + "internal"
        self.assertTrue(scan_handoff_text(f"token {fake_key}"))
        self.assertTrue(scan_handoff_text(f"path {fake_path}"))
        self.assertTrue(scan_handoff_text(f"host {fake_host}"))
        self.assertTrue(scan_handoff_text(f"host {fake_corp}"))

        # Actual handoff doc MUST have zero violations.
        real_text = HANDOFF.read_text(encoding="utf-8")
        self.assertEqual(scan_handoff_text(real_text), [],
                         f"handoff document failed leak scan: {scan_handoff_text(real_text)}")


if __name__ == "__main__":
    unittest.main()
