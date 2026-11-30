"""Security hardening tests for server frontdesk execution, relay authorization,
leadership fencing/quiescence, liveness/reaping, and pairing state protection.
"""
import ast
import errno
import hashlib
import io
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ROUTER = REPO / "router"
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: F401,E402

import access_gate  # noqa: E402
import attachments  # noqa: E402
import bridge  # noqa: E402
import common  # noqa: E402
import config  # noqa: E402
import envpolicy  # noqa: E402
import filepush  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import group_style  # noqa: E402
import groups  # noqa: E402
import install_linux  # noqa: E402
import install_mac  # noqa: E402
import quoted  # noqa: E402
import remote  # noqa: E402
import remote_agent as ra  # noqa: E402
import remote_backend as rb  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_deploy as sd  # noqa: E402
import server_frontdesk as sfd  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402
import server_install as si  # noqa: E402
import server_macdesk  # noqa: E402
import server_pairing as sp  # noqa: E402
import server_relay as sr  # noqa: E402
import spawn_session  # noqa: E402
import testdirs  # noqa: E402


# ------------------------------------------------------------------ shared helpers

def _write_private(path: Path, data: bytes, mode: int = 0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)


def _write_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _make_fake_engine_script(path: Path, kind: str, record_path: Path, *,
                             extra_env_probe: str = "SECRET_SHOULD_NOT_PASS",
                             sleep_s: float = 0.0) -> Path:
    """Create a standalone fake claude/agy executable using python3."""
    code = f"""#!{sys.executable}
import json, os, sys, time
rec = {str(record_path)!r}
kind = {kind!r}
sleep_s = {float(sleep_s)!r}
if sleep_s > 0:
    time.sleep(sleep_s)
payload = {{
    "kind": kind,
    "pid": os.getpid(),
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "secret_present": {extra_env_probe!r} in os.environ,
    "home": os.environ.get("HOME", ""),
    "gemini_md_exists": os.path.exists(os.path.join(os.getcwd(), "GEMINI.md")),
    "gemini_md_mode": (os.stat(os.path.join(os.getcwd(), "GEMINI.md")).st_mode & 0o777)
        if os.path.exists(os.path.join(os.getcwd(), "GEMINI.md")) else None,
}}
with open(rec, "w", encoding="utf-8") as f:
    json.dump(payload, f)
if kind == "claude":
    print(json.dumps({{"type": "result", "subtype": "success", "session_id": "11111111-1111-1111-1111-111111111111", "result": "claude ok"}}), flush=True)
else:
    print(json.dumps({{
        "event": "step_update",
        "conversation_id": "22222222-2222-2222-2222-222222222222",
        "step_update": {{"step_type": "agent_response", "text_delta": "agy ok", "state": "DONE"}},
    }}), flush=True)
    print(json.dumps({{
        "event": "result",
        "conversation_id": "22222222-2222-2222-2222-222222222222",
        "result": {{"status": "SUCCESS", "response": "agy ok"}},
    }}), flush=True)
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _make_active_leader(root: Path, node: str = "n1", epoch: str = "ep-test-1",
                        pid: int = None, now: float = None):
    now = time.time() if now is None else now
    pid = os.getpid() if pid is None else pid
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    sfx.secure_write_atomic(
        root / "leader.json",
        json.dumps({
            "version": 1, "node": node, "pid": pid,
            "epoch": epoch, "since": now, "active": True,
        }).encode("utf-8"),
        mode=0o600,
    )
    nd = sr.private_dir(sr.private_dir(root / "nodes") / node)
    sfx.secure_write_atomic(
        nd / "heartbeat.json",
        json.dumps({"node": node, "pid": pid, "at": now}).encode("utf-8"),
        mode=0o600,
    )
    return {"node": node, "pid": pid, "epoch": epoch}


def _make_owner_file(home: Path, open_id: str = "ou_owner1", chat_id: str = "oc_chat1"):
    cfg = home / ".config" / "lark-bridge"
    cfg.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg, 0o700)
    sfx.secure_write_atomic(
        cfg / "server-owner.json",
        json.dumps({
            "version": 1, "open_id": open_id, "chat_id": chat_id, "paired_at": 1700000000,
        }).encode("utf-8"),
        mode=0o600,
    )


def _make_tar_from_entries(entries: list[tuple[str, bytes, int]]) -> bytes:
    """Build tar from (name, content_bytes, mode) tuples."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, data, mode in entries:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _make_install_hello(names: list[str], cfg_text: str, blob: bytes, *, keepalive: bool = False) -> dict:
    return {
        "files": list(names),
        "config": cfg_text,
        "tar_len": len(blob),
        "tar_sha256": hashlib.sha256(blob).hexdigest(),
        "keepalive": keepalive,
    }


def _proc_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _local_imports_in_file(path: Path) -> set[str]:
    router_mods = {p.stem for p in ROUTER.glob("*.py")}
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in router_mods:
                    found.add(top)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                found.add(node.module or "<relative>")
            elif node.module:
                top = node.module.split(".")[0]
                if top in router_mods:
                    found.add(top)
    return found


# ------------------------------------------------------------------ 1. Manifest, install, rollback & standalone parity

class ManifestInstallAndStandaloneParityTests(unittest.TestCase):

    def test_render_bundle_install_and_isolated_standalone_executor_both_engines(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            deployer_home = tmp_p / "deployer_home"
            target_home = tmp_p / "target_home"
            opt_bin = tmp_p / "opt_tools"
            deployer_home.mkdir()
            target_home.mkdir()
            opt_bin.mkdir()

            # Case A: default ~/.local/bin paths on target_home
            # Case B: explicit /opt-style Linux paths
            cases = [
                ("default_home_paths", None,
                 target_home / ".local" / "bin" / "claude",
                 target_home / ".local" / "bin" / "agy"),
                ("explicit_linux_paths",
                 {"CLAUDE": str(opt_bin / "claude"), "AGY": str(opt_bin / "agy")},
                 opt_bin / "claude",
                 opt_bin / "agy"),
            ]
            for label, tools_arg, claude_bin, agy_bin in cases:
                with self.subTest(case=label):
                    rec_c = tmp_p / f"rec_c_{label}.json"
                    rec_a = tmp_p / f"rec_a_{label}.json"
                    _make_fake_engine_script(claude_bin, "claude", rec_c)
                    _make_fake_engine_script(agy_bin, "agy", rec_a)

                    with patch.dict(os.environ, {"HOME": str(deployer_home)}):
                        cfg_text, manifest = sb.render_config(
                            "cli_a1b2c3d4e5f6", {"n1": "n1"}, bot_name="bot",
                            frontdesk_node="n1", tools=tools_arg, with_manifest=True,
                        )
                        names, blob = sd.bundle(ROUTER, frontdesk_manifest=manifest)

                    install_base = tmp_p / f"install_{label}"
                    res = si.install(
                        _make_install_hello(names, cfg_text, blob),
                        blob, base=install_base, stamp="20261129-100000",
                    )
                    self.assertTrue(res["ok"], res)
                    code_dir = install_base / "router"
                    self.assertEqual(os.stat(code_dir / "frontdesk-exec.json").st_mode & 0o777, 0o600)

                    # Copy installed executor + manifest completely outside repo and execute with python3 -I
                    iso_dir = tmp_p / f"isolated_{label}"
                    iso_dir.mkdir(mode=0o700)
                    shutil.copy2(code_dir / "server_frontdesk_exec.py", iso_dir / "server_frontdesk_exec.py")
                    shutil.copy2(code_dir / "frontdesk-exec.json", iso_dir / "frontdesk-exec.json")
                    os.chmod(iso_dir / "frontdesk-exec.json", 0o600)

                    env_clean = {
                        "HOME": str(target_home),
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "PYTHONPATH": "",
                        "SECRET_SHOULD_NOT_PASS": "top-secret-leak",
                    }
                    # Run claude request (v1 envelope)
                    req_c = {
                        "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                        "prompt": "hello claude",
                        "options": {
                            "model": "sonnet", "effort": "medium",
                            "resume": None, "parent_session": None, "fresh_next": True,
                            "system": "be concise", "permission_mode": "bypass",
                            "timeout_s": 0,
                        },
                    }
                    p_c = subprocess.run(
                        [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                        input=(json.dumps(req_c) + "\n").encode("utf-8"),
                        cwd=str(iso_dir), env=env_clean, capture_output=True, timeout=20,
                    )
                    self.assertEqual(p_c.returncode, 0, f"stdout={p_c.stdout!r} stderr={p_c.stderr!r}")
                    c_data = json.loads(rec_c.read_text(encoding="utf-8"))
                    self.assertFalse(c_data["secret_present"])
                    self.assertEqual(os.path.realpath(c_data["cwd"]), os.path.realpath(target_home / "lark-bridge-frontdesk"))
                    self.assertIn("claude ok", p_c.stdout.decode("utf-8"))

                    # Run agy request with rules_text -> executor writes atomic 0600 GEMINI.md
                    req_a = {
                        "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "agy",
                        "prompt": "hello agy",
                        "options": {
                            "model": "gemini-3-flash", "effort": "",
                            "resume": None, "fresh_next": True,
                            "rules_text": "# isolated test rules\n",
                            "permission_mode": "bypass",
                            "timeout_s": 30,
                        },
                    }
                    p_a = subprocess.run(
                        [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                        input=(json.dumps(req_a) + "\n").encode("utf-8"),
                        cwd=str(iso_dir), env=env_clean, capture_output=True, timeout=20,
                    )
                    self.assertEqual(p_a.returncode, 0, f"stdout={p_a.stdout!r} stderr={p_a.stderr!r}")
                    a_data = json.loads(rec_a.read_text(encoding="utf-8"))
                    self.assertFalse(a_data["secret_present"])
                    self.assertTrue(a_data["gemini_md_exists"])
                    self.assertEqual(a_data["gemini_md_mode"], 0o600)
                    self.assertIn("agy ok", p_a.stdout.decode("utf-8"))

    def test_manifest_only_change_identical_reinstall_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "code"
            cfg1, man1 = sb.render_config(
                "cli_a1b2c3d4e5f6", {"n1": "n1"}, tools={"CLAUDE": "/opt/v1/claude", "AGY": "/opt/v1/agy"},
                with_manifest=True,
            )
            names1, blob1 = sd.bundle(ROUTER, frontdesk_manifest=man1)
            r1 = si.install(_make_install_hello(names1, cfg1, blob1),
                            blob1, base=base, stamp="20261129-100001")
            self.assertTrue(r1["ok"], r1)
            man_path = base / "router" / "frontdesk-exec.json"
            first_manifest_bytes = man_path.read_bytes()

            # Identical reinstall succeeds cleanly
            r_same = si.install(_make_install_hello(names1, cfg1, blob1),
                                blob1, base=base, stamp="20261129-100002")
            self.assertTrue(r_same["ok"], r_same)

            # Manifest-only change (narrow allowed_env_keys while keeping tool paths and config identical)
            man2 = json.loads(json.dumps(man1))
            man2["allowed_env_keys"] = [k for k in man2["allowed_env_keys"] if k != "TERM"]
            names2, blob2 = sd.bundle(ROUTER, frontdesk_manifest=man2)
            r2 = si.install(_make_install_hello(names2, cfg1, blob2),
                            blob2, base=base, stamp="20261129-100003")
            self.assertTrue(r2["ok"], r2)
            self.assertTrue(r2["backup"])
            self.assertNotEqual(man_path.read_bytes(), first_manifest_bytes)
            self.assertNotIn("TERM", json.loads(man_path.read_text())["allowed_env_keys"])

            # Rollback restores complete artifact set including previous manifest
            rb_res = si.rollback(base, r2["backup"])
            self.assertTrue(rb_res["ok"], rb_res)
            self.assertEqual(man_path.read_bytes(), first_manifest_bytes)

    def test_install_rejects_missing_duplicate_nonregular_and_mismatched_manifest(self):
        cfg_text, manifest = sb.render_config(
            "cli_a1b2c3d4e5f6", {"n1": "n1"}, tools={"CLAUDE": "/opt/bin/claude", "AGY": "/opt/bin/agy"},
            with_manifest=True,
        )
        valid_manifest_bytes = sfx.canonical_manifest_bytes(manifest)
        exec_bytes = (ROUTER / "server_frontdesk_exec.py").read_bytes()

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Missing manifest
            blob_no_man = _make_tar_from_entries([
                ("server_frontdesk_exec.py", exec_bytes, 0o600),
            ])
            r = si.install(_make_install_hello(["server_frontdesk_exec.py"], cfg_text, blob_no_man),
                           blob_no_man, base=Path(tmp) / "b1")
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], "missing_required_artifact")

            # 2. Missing executor
            blob_no_exec = _make_tar_from_entries([
                ("frontdesk-exec.json", valid_manifest_bytes, 0o600),
            ])
            r = si.install(_make_install_hello(["frontdesk-exec.json"], cfg_text, blob_no_exec),
                           blob_no_exec, base=Path(tmp) / "b2")
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], "missing_required_artifact")

            # 3. Duplicate tar member
            blob_dup = _make_tar_from_entries([
                ("server_frontdesk_exec.py", exec_bytes, 0o600),
                ("frontdesk-exec.json", valid_manifest_bytes, 0o600),
                ("frontdesk-exec.json", valid_manifest_bytes, 0o600),
            ])
            r = si.install(_make_install_hello(["server_frontdesk_exec.py", "frontdesk-exec.json"], cfg_text, blob_dup),
                           blob_dup, base=Path(tmp) / "b3")
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], "bad_bundle")

            # 4. Symlink member in tar
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for n, d in [("server_frontdesk_exec.py", exec_bytes),
                             ("frontdesk-exec.json", valid_manifest_bytes)]:
                    ti = tarfile.TarInfo(n)
                    ti.size = len(d)
                    ti.mode = 0o600
                    tf.addfile(ti, io.BytesIO(d))
                sym = tarfile.TarInfo("evil.py")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "/etc/passwd"
                tf.addfile(sym)
            blob_sym = buf.getvalue()
            r = si.install(_make_install_hello(["server_frontdesk_exec.py", "frontdesk-exec.json", "evil.py"], cfg_text, blob_sym),
                           blob_sym, base=Path(tmp) / "b4")
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], "bad_bundle")

            # 5. Config / manifest mismatch
            bad_man = json.loads(json.dumps(manifest))
            bad_man["claude_bin"] = "/opt/other/claude"
            blob_mis = _make_tar_from_entries([
                ("server_frontdesk_exec.py", exec_bytes, 0o600),
                ("frontdesk-exec.json", sfx.canonical_manifest_bytes(bad_man), 0o600),
            ])
            r = si.install(_make_install_hello(["server_frontdesk_exec.py", "frontdesk-exec.json"], cfg_text, blob_mis),
                           blob_mis, base=Path(tmp) / "b5")
            self.assertFalse(r["ok"])
            self.assertIn("manifest", r["reason"])

            # 6. Unauthorized env key & extra manifest field
            bad_env = json.loads(json.dumps(manifest))
            bad_env["allowed_env_keys"].append("LD_PRELOAD")
            ok_e, _, _ = si.validate_manifest_bytes(json.dumps(bad_env).encode())
            self.assertFalse(ok_e)
            bad_extra = json.loads(json.dumps(manifest))
            bad_extra["extra"] = 1
            ok_x, _, _ = si.validate_manifest_bytes(json.dumps(bad_extra).encode())
            self.assertFalse(ok_x)

            # 7. Unsafe 0644 existing manifest on disk rejected
            b6 = Path(tmp) / "b6"
            b6.mkdir(mode=0o700)
            (b6 / "router").mkdir(mode=0o700)
            _write_private(b6 / "router" / "frontdesk-exec.json", valid_manifest_bytes, mode=0o644)
            names_ok, blob_ok = sd.bundle(ROUTER, frontdesk_manifest=manifest)
            r = si.install(_make_install_hello(names_ok, cfg_text, blob_ok), blob_ok, base=b6)
            self.assertFalse(r["ok"])
            self.assertIn("unsafe", r["reason"])

    def test_mac_install_build_and_provision_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            rdir = root / "router"
            rdir.mkdir(parents=True)
            os.chmod(rdir, 0o700)
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            fake_claude = fake_home / "bin" / "claude"
            _write_exe(fake_claude, "exit 0\n")
            cfg = rdir / "config.py"
            cfg.write_text(
                'CLAUDE = "claude"\nAGY = ""\nWORKDIR = "~/desk"\nFRONTDESK_PERMISSION = "bypassPermissions"\n',
                encoding="utf-8",
            )
            os.chmod(cfg, 0o600)
            prov = install_mac.provision_manifest(
                root, home=fake_home,
                which=lambda cmd: str(fake_claude) if cmd == "claude" else None,
            )
            self.assertTrue(prov["ok"], prov)
            manifest = prov["manifest"]
            self.assertEqual(os.path.realpath(manifest["claude_bin"]), os.path.realpath(fake_claude))
            self.assertEqual(os.path.realpath(manifest["agy_bin"]), os.path.realpath(fake_home / ".local" / "bin" / "agy"))
            self.assertEqual(manifest["workdir"], "~/desk")
            man_path = rdir / "frontdesk-exec.json"
            self.assertEqual(os.stat(man_path).st_mode & 0o777, 0o600)
            ok, _, why = sfx.validate_manifest(json.loads(man_path.read_text(encoding="utf-8")))
            self.assertTrue(ok, why)

    def test_mac_manifest_restricted_ast_paths_target_home_empty_agy_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "repo"
            rdir = root / "router"
            rdir.mkdir(parents=True)
            os.chmod(rdir, 0o700)
            target_home = tmp_p / "target_home"
            target_home.mkdir()
            discovered_claude = tmp_p / "discovered" / "claude"
            _write_exe(discovered_claude, "exit 0\n")
            sentinel = tmp_p / "must_not_execute"

            # 1. Explicit Path(...), str(Path(...)), and `/` joins preserved verbatim (never replaced by discovered CLI)
            cfg = rdir / "config.py"
            cfg.write_text(
                "from pathlib import Path\n"
                f"Path({str(sentinel)!r}).touch()\n"
                "CLAUDE = Path('/custom/bin/claude')\n"
                "AGY = Path('/custom') / 'bin' / 'agy'\n"
                "WORKDIR = str(Path('/custom/workspace'))\n",
                encoding="utf-8",
            )
            os.chmod(cfg, 0o600)
            prov1 = install_mac.provision_manifest(
                root, home=target_home,
                which=lambda cmd: str(discovered_claude) if cmd == "claude" else None,
            )
            self.assertTrue(prov1["ok"], prov1)
            self.assertFalse(sentinel.exists(), "manifest builder must never execute config.py")
            m1 = prov1["manifest"]
            self.assertEqual(m1["claude_bin"], "/custom/bin/claude")
            self.assertEqual(m1["agy_bin"], "/custom/bin/agy")
            self.assertEqual(m1["workdir"], "/custom/workspace")

            # 2. Path.home() / ... expands against the supplied target_home (NOT host Path.home()) + empty AGY allowed
            cfg.write_text(
                "from pathlib import Path\n"
                "CLAUDE = Path.home() / 'tools' / 'claude'\n"
                "AGY = ''\n"
                "WORKDIR = str(Path.home() / 'custom-desk')\n",
                encoding="utf-8",
            )
            prov2 = install_mac.provision_manifest(
                root, home=target_home,
                which=lambda cmd: str(discovered_claude) if cmd == "claude" else None,
            )
            self.assertTrue(prov2["ok"], prov2)
            m2 = prov2["manifest"]
            self.assertEqual(m2["claude_bin"], str((target_home / "tools" / "claude").absolute()))
            self.assertEqual(m2["agy_bin"], str((target_home / ".local" / "bin" / "agy").absolute()))
            self.assertEqual(m2["workdir"], str((target_home / "custom-desk").absolute()))
            self.assertNotEqual(m2["workdir"], str((Path.home() / "custom-desk").absolute()))

            # 3. Bare command resolved once and frozen as absolute path
            cfg.write_text('CLAUDE = "claude"\nAGY = ""\nWORKDIR = "~/desk"\n', encoding="utf-8")
            prov3 = install_mac.provision_manifest(
                root, home=target_home,
                which=lambda cmd: str(discovered_claude) if cmd == "claude" else None,
            )
            self.assertTrue(prov3["ok"], prov3)
            self.assertEqual(prov3["manifest"]["claude_bin"], os.path.normpath(os.path.abspath(str(discovered_claude))))
            man_path = rdir / "frontdesk-exec.json"
            existing_bytes = man_path.read_bytes()

            # 4. Unverifiable or invalid explicit expressions MUST fail closed AND leave existing manifest unchanged
            bad_configs = [
                'import os\nCLAUDE = os.environ["CLAUDE"]\nWORKDIR = "/custom/workspace"\n',
                'CLAUDE = "/custom/bin/claude"\nWORKDIR = get_workdir()\n',
                'from pathlib import Path\nCLAUDE = Path("claude")\nWORKDIR = "/custom/workspace"\n',
                'from pathlib import Path\nCLAUDE = "/custom/bin/claude"\nWORKDIR = Path.cwd() / "desk"\n',
                'CLAUDE = "/custom/bin/claude"\nif True:\n    WORKDIR = "/custom/workspace"\n',
                'CLAUDE = ""\nWORKDIR = "/custom/workspace"\n',
                'CLAUDE = "/custom/bin/claude"\nWORKDIR = ""\n',
            ]
            for idx, bad_src in enumerate(bad_configs):
                with self.subTest(bad_config=idx):
                    cfg.write_text(bad_src, encoding="utf-8")
                    res = install_mac.provision_manifest(
                        root, home=target_home,
                        which=lambda cmd: str(discovered_claude) if cmd == "claude" else None,
                    )
                    self.assertFalse(res["ok"], f"case {idx} must be rejected: {res}")
                    self.assertEqual(man_path.read_bytes(), existing_bytes, "rejected install must not modify existing manifest")

    def test_standalone_modules_have_zero_local_imports_and_constant_parity(self):
        self.assertEqual(_local_imports_in_file(ROUTER / "server_frontdesk_exec.py"), set())
        self.assertEqual(_local_imports_in_file(ROUTER / "remote_agent.py"), set())
        # server_install.py may import server_keepalive only inside write_scripts/keepalive
        install_tree = ast.parse((ROUTER / "server_install.py").read_text(encoding="utf-8"))
        router_mods = {p.stem for p in ROUTER.glob("*.py")}
        for node in ast.walk(install_tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else [
                    (node.module or "").split(".")[0]
                ]
                for n in names:
                    if n in router_mods:
                        self.assertEqual(n, "server_keepalive")
        # Env allowlist parity across all three definitions
        self.assertEqual(sfx.ALLOWED_ENV_CEILING, envpolicy.MANIFEST_ENV_CEILING)
        self.assertEqual(sfx.ALLOWED_ENV_CEILING, si._ALLOWED_ENV_CEILING)
        # Pairing lock / file name parity
        self.assertEqual(str(sp.PAIRING_LOCK), str(ra.PAIRING_LOCK))
        # Spawn arg validation parity between server_relay and remote_agent
        samples = [
            ("claude", "s1", ["-n", "s1", "--dangerously-skip-permissions", "--model", "sonnet", "--effort", "high"], True),
            ("claude", "s1", ["-n", "wrong", "--model", "sonnet"], False),
            ("claude", "s1", ["-n", "s1", "--settings", "/tmp/evil.json"], False),
            ("codex", "s2", ["--dangerously-bypass-approvals-and-sandbox", "-m", "gpt-5.4",
                             "-c", 'model_reasoning_effort="xhigh"', "-c", "check_for_update_on_startup=false"], True),
            ("codex", "s2", ["-c", "shell_cmd=id"], False),
            ("agy", "s3", ["--dangerously-skip-permissions", "--model", "gemini-3-flash", "--effort", "low"], True),
            ("agy", "s3", ["--model", "gemini-3-flash", "positional"], False),
        ]
        for kind, name, args, expect_ok in samples:
            ok_r, norm_r, _ = sr.validate_and_rebuild_spawn_args(kind, name, args)
            ok_a, norm_a, _ = ra.validate_spawn_args(kind, name, args)
            self.assertEqual(ok_r, expect_ok, (kind, args))
            self.assertEqual(ok_a, expect_ok, (kind, args))
            if expect_ok:
                self.assertEqual(norm_r, norm_a)


# ------------------------------------------------------------------ 2. Unsafe-file & strict JSON matrix

class UnsafeFileAndStrictJsonMatrixTests(unittest.TestCase):

    def test_secure_read_json_rejects_all_unsafe_file_and_json_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            os.chmod(d, 0o700)

            # Missing
            st, _, _ = sfx.secure_read_json(d / "missing.json")
            self.assertEqual(st, "missing")

            # Corrupt JSON
            p = d / "corrupt.json"
            _write_private(p, b"{not json")
            self.assertEqual(sfx.secure_read_json(p)[0], "invalid")

            # Symlink
            target = d / "target.json"
            _write_private(target, b'{"a":1}')
            sym = d / "sym.json"
            os.symlink(target, sym)
            self.assertEqual(sfx.secure_read_json(sym)[0], "unsafe")

            # FIFO
            fifo = d / "pipe.json"
            os.mkfifo(fifo, 0o600)
            self.assertEqual(sfx.secure_read_json(fifo)[0], "unsafe")

            # Directory
            sub = d / "subdir"
            sub.mkdir(mode=0o700)
            self.assertEqual(sfx.secure_read_json(sub)[0], "unsafe")

            # Bad modes: 0644, 0660, 0400
            for bad_mode in (0o644, 0o660, 0o400):
                bm = d / f"mode_{oct(bad_mode)}.json"
                _write_private(bm, b'{"a":1}', mode=bad_mode)
                self.assertEqual(sfx.secure_read_json(bm)[0], "unsafe", oct(bad_mode))

            # Oversized (> 16 KiB)
            big = d / "big.json"
            _write_private(big, b'{"x":"' + b"a" * 17000 + b'"}')
            self.assertEqual(sfx.secure_read_json(big)[0], "unsafe")

            # Wrong UID (simulated via lstat/fstat wrapper)
            good = d / "good.json"
            _write_private(good, b'{"a":1}')
            real_lstat = os.lstat

            class FakeStat:
                def __init__(self, st_obj):
                    self._st = st_obj
                    self.st_uid = os.getuid() + 1

                def __getattr__(self, item):
                    return getattr(self._st, item)

            with patch.object(sfx.os, "lstat", side_effect=lambda *a, **kw: FakeStat(real_lstat(*a, **kw))):
                self.assertEqual(sfx.secure_read_json(good)[0], "unsafe")

            # Raced replacement between lstat and fstat (ino mismatch)
            real_fstat = os.fstat

            class FakeInoStat:
                def __init__(self, st_obj):
                    self._st = st_obj
                    self.st_ino = st_obj.st_ino + 99999

                def __getattr__(self, item):
                    return getattr(self._st, item)

            with patch.object(sfx.os, "fstat", side_effect=lambda fd: FakeInoStat(real_fstat(fd))):
                self.assertEqual(sfx.secure_read_json(good)[0], "unsafe")

            # Duplicate JSON keys
            dup = d / "dup.json"
            _write_private(dup, b'{"k":1,"k":2}')
            self.assertEqual(sfx.secure_read_json(dup)[0], "invalid")

            # NaN / Infinity
            for raw in (b'{"v": NaN}', b'{"v": Infinity}', b'{"v": -Infinity}'):
                p_inf = d / "inf.json"
                _write_private(p_inf, raw)
                self.assertEqual(sfx.secure_read_json(p_inf)[0], "invalid")

            # Nesting depth > 8
            deep = d / "deep.json"
            _write_private(deep, (b'{"a":' * 10) + b"1" + (b"}" * 10))
            self.assertEqual(sfx.secure_read_json(deep)[0], "invalid")

            # Booleans rejected as strict int
            self.assertFalse(sfx.is_strict_int(True))
            self.assertFalse(sfx.is_strict_int(False))
            self.assertTrue(sfx.is_strict_int(0))

    def test_relay_and_manifest_reject_unsafe_inputs_with_zero_children_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared"
            _make_active_leader(root, node="n1", epoch="ep1")
            launched = []

            def fail_popen(*a, **kw):
                launched.append((a, kw))
                raise AssertionError("child should never be launched for refused request")

            relay = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"},
                frontdesk_node="n1", popen=fail_popen, poll_every=0.01,
            )
            conns = relay.conns()

            # Subcases: unsafe spec (0644, symlink, FIFO, bad version, extra field, legacy argv/cwd)
            # and unsafe markers (non-empty in.eof, 0644 in, 0644 kill)
            bad_specs = [
                ("bad_mode_spec", b'{"version":1,"kind":"agent","owner":{"node":"n1","pid":1,"epoch":null}}', 0o644),
                ("bad_version", b'{"version":2,"kind":"agent","owner":{"node":"n1","pid":1,"epoch":null}}', 0o600),
                ("bool_version", b'{"version":true,"kind":"agent","owner":{"node":"n1","pid":1,"epoch":null}}', 0o600),
                ("extra_field", b'{"version":1,"kind":"agent","owner":{"node":"n1","pid":1,"epoch":null},"argv":["/bin/sh"]}', 0o600),
                ("legacy_frontdesk_argv", b'{"version":1,"kind":"frontdesk","argv":["/bin/sh","-c","id"],"cwd":"/tmp"}', 0o600),
            ]
            for idx, (name, body, mode) in enumerate(bad_specs):
                c = conns / f"conn_{idx}_{name}"
                c.mkdir(mode=0o700)
                _write_private(c / "spec.json", body, mode=mode)
                _write_private(c / "in", b'{"op":"hello","mode":"probe"}\n')
                _write_private(c / "in.eof", b"")
                relay._serve(c.name)
                ex = json.loads((c / "exit").read_text())
                self.assertEqual(ex["rc"], 125, name)

            # Symlink spec
            c_sym = conns / "conn_sym"
            c_sym.mkdir(mode=0o700)
            target = Path(tmp) / "real_spec.json"
            _write_private(target, b'{"version":1,"kind":"agent","owner":{"node":"n1","pid":1,"epoch":null}}')
            os.symlink(target, c_sym / "spec.json")
            relay._serve(c_sym.name)
            self.assertEqual(json.loads((c_sym / "exit").read_text())["rc"], 125)

            # Unsafe 0644 `in` file & non-empty `in.eof`
            for tag, setup_fn in [
                ("unsafe_in", lambda d: (_write_private(d / "in", b'{"op":"hello","mode":"probe"}\n', 0o644),
                                         _write_private(d / "in.eof", b""))),
                ("nonempty_eof", lambda d: (_write_private(d / "in", b'{"op":"hello","mode":"probe"}\n', 0o600),
                                            _write_private(d / "in.eof", b"junk", 0o600))),
                ("unsafe_kill", lambda d: (_write_private(d / "in", b'{"op":"hello","mode":"probe"}\n', 0o600),
                                           _write_private(d / "kill", b"nonempty", 0o600))),
            ]:
                c = conns / f"conn_{tag}"
                c.mkdir(mode=0o700)
                _write_private(c / "spec.json", json.dumps({
                    "version": 1, "kind": "agent", "owner": {"node": "n1", "pid": os.getpid(), "epoch": None},
                }).encode())
                setup_fn(c)
                relay._serve(c.name)
                self.assertEqual(json.loads((c / "exit").read_text())["rc"], 125, tag)

            self.assertEqual(launched, [])

            # Legacy argv/cwd frontdesk request to standalone executor also rejected with zero execution
            fake_evil = Path(tmp) / "evil.sh"
            marker = Path(tmp) / "evil_ran"
            _write_exe(fake_evil, f"touch {str(marker)!r}\n")
            man_dir = Path(tmp) / "man"
            man_dir.mkdir(mode=0o700)
            _, manifest = sb.render_config("cli_a1b2c3d4e5f6", {"n1": "n1"}, tools={"claude": "/opt/c", "agy": "/opt/a"},
                                           with_manifest=True)
            _write_private(man_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest))
            shutil.copy2(ROUTER / "server_frontdesk_exec.py", man_dir / "server_frontdesk_exec.py")
            p = subprocess.run(
                [sys.executable, "-I", str(man_dir / "server_frontdesk_exec.py")],
                input=json.dumps({"argv": [str(fake_evil)], "cwd": str(tmp)}).encode() + b"\n",
                cwd=str(man_dir), capture_output=True, timeout=10,
            )
            self.assertNotEqual(p.returncode, 0)
            self.assertFalse(marker.exists())


# ------------------------------------------------------------------ 3. Unified authorization matrix

class UnifiedAuthorizationMatrixTests(unittest.TestCase):

    def _run_matrix_check(self, root: Path, *, kind: str, target: str, payload: bytes,
                          epoch, expect_allow: bool, nodes=("n1", "n2"),
                          gateways=None, owned_hosts=None, frontdesk_node="n1",
                          op=None):
        gateways = gateways or {"ext1": "n2"}
        owned_hosts = owned_hosts or {"n1": "n1", "n2": "n2", "ext1": "ext1"}
        launched = []

        class OkProc:
            pid = 43210

            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'{"ok":true}\n')
                self.stderr = io.BytesIO(b"")
                self._rc = 0

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                return self._rc

            def terminate(self):
                self._rc = -15

            def kill(self):
                self._rc = -9

        def fake_popen(argv, **kw):
            launched.append(("popen", argv))
            return OkProc()

        def fake_run(argv, **kw):
            launched.append(("run", argv, kw.get("input")))
            return subprocess.CompletedProcess(argv, 0, b'{"ok":true}\n', b"")

        # 1. Local Transport.run (only for local agent/ssh/gate)
        if kind in ("agent", "ssh"):
            me = "n1" if target == "n1" else "n2"
            tr = sr.Transport(
                root, me, list(nodes), gateways=gateways, owned_hosts=owned_hosts,
                frontdesk_node=frontdesk_node, epoch=epoch,
                local_run=fake_run, local_popen=fake_popen,
            )
            launched.clear()
            cmd = remote.command(target)
            if not expect_allow and target not in nodes and target not in gateways:
                with self.assertRaises(ValueError):
                    tr.run(cmd, input=payload, timeout=5)
                with self.assertRaises(ValueError):
                    tr.popen(cmd)
                self.assertEqual(launched, [])
            else:
                r = tr.run(cmd, input=payload, timeout=5)
                if expect_allow:
                    self.assertEqual(r.returncode, 0, f"local run expected allow: {r.stderr}")
                    self.assertEqual(len(launched), 1)
                else:
                    self.assertEqual(r.returncode, 125, f"local run expected refuse: {r}")
                    self.assertEqual(launched, [])

                # 2. Local deferred Transport.popen (chunked feeding to test incremental framing)
                launched.clear()
                proc = tr.popen(cmd)
                try:
                    for i in range(0, len(payload), 17):
                        try:
                            proc.stdin.write(payload[i:i + 17])
                        except BrokenPipeError:
                            break
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    rc = proc.wait(timeout=5)
                    if expect_allow:
                        self.assertEqual(rc, 0, f"local popen expected allow: {proc.stderr.read()}")
                        self.assertEqual(len(launched), 1)
                    else:
                        self.assertEqual(rc, 125, f"local popen expected refuse: {rc}")
                        self.assertEqual(launched, [])
                finally:
                    for s in (proc.stdout, proc.stderr):
                        try:
                            s.close()
                        except Exception:
                            pass

        # 3. Shared Relay
        relay_node = "n1" if (kind == "agent" and target == "n1") or kind == "frontdesk" else "n2"
        relay = sr.Relay(
            root, relay_node, nodes=list(nodes), gateways=gateways, owned_hosts=owned_hosts,
            frontdesk_node=frontdesk_node, popen=fake_popen, poll_every=0.01,
        )
        launched.clear()
        c = relay.conns() / f"c_{time.time_ns()}"
        c.mkdir(mode=0o700)
        spec = {
            "version": 1, "kind": kind,
            "owner": {"node": "n1", "pid": os.getpid(), "epoch": epoch},
        }
        if kind == "ssh":
            spec["target"] = target
        elif kind == "gate":
            spec["op"] = op or "status"
        _write_private(c / "spec.json", json.dumps(spec).encode())
        _write_private(c / "in", payload)
        _write_private(c / "in.eof", b"")
        relay._serve(c.name)
        ex = json.loads((c / "exit").read_text())
        err_txt = (c / "err").read_text() if (c / "err").exists() else ""
        if expect_allow:
            self.assertEqual(ex["rc"], 0, f"relay expected allow: {err_txt}")
            self.assertEqual(len(launched), 1)
        else:
            self.assertEqual(ex["rc"], 125, f"relay expected refuse: {ex} {err_txt}")
            self.assertEqual(launched, [])

    def test_authorization_matrix_shared_across_relay_local_run_and_deferred_popen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared"
            _make_active_leader(root, node="n1", epoch="ep-live")

            probe_line = json.dumps({"op": "hello", "mode": "probe", "label": "n1"}).encode() + b"\n"
            probe_ext = json.dumps({"op": "hello", "mode": "probe", "label": "ext1"}).encode() + b"\n"
            watch_line = json.dumps({"op": "hello", "mode": "watch", "label": "n1"}).encode() + b"\n"
            relaunch_line = json.dumps({
                "op": "hello", "mode": "send", "action": "relaunch",
                "sid": "s1", "pid": 1234, "pane": "%1", "req": "r1",
                "model": "sonnet", "effort": "high",
            }).encode() + b"\n"
            bad_relaunch = json.dumps({
                "op": "hello", "mode": "send", "action": "relaunch",
                "sid": "s1", "pid": 1234, "pane": "%1", "req": "r1",
                "model": "evil;rm -rf /",
            }).encode() + b"\n"
            direct_relaunch = json.dumps({"op": "hello", "mode": "relaunch"}).encode() + b"\n"
            make_test_line = json.dumps({"op": "hello", "mode": "make_test", "name": "t1"}).encode() + b"\n"
            forget_line = json.dumps({
                "op": "hello", "mode": "forget_projects",
                "paths": [f"/tmp/lark-bridge-tests-{os.getuid()}/t1"],
            }).encode() + b"\n"
            cleanup_line = json.dumps({
                "op": "hello", "mode": "cleanup_test",
                "path": f"/tmp/lark-bridge-tests-{os.getuid()}/t1",
            }).encode() + b"\n"

            # Direct agent & gateway ssh: probe allowed with null or current epoch, refused with stale epoch
            self._run_matrix_check(root, kind="agent", target="n1", payload=probe_line, epoch=None, expect_allow=True)
            self._run_matrix_check(root, kind="agent", target="n1", payload=probe_line, epoch="ep-live", expect_allow=True)
            self._run_matrix_check(root, kind="agent", target="n1", payload=probe_line, epoch="ep-stale", expect_allow=False)
            self._run_matrix_check(root, kind="ssh", target="ext1", payload=probe_ext, epoch=None, expect_allow=True)
            self._run_matrix_check(root, kind="ssh", target="ext1", payload=probe_ext, epoch="ep-stale", expect_allow=False)

            # Cleanup allowed with null and current epoch, refused with stale epoch
            self._run_matrix_check(root, kind="agent", target="n1", payload=cleanup_line, epoch=None, expect_allow=True)
            self._run_matrix_check(root, kind="agent", target="n1", payload=cleanup_line, epoch="ep-live", expect_allow=True)
            self._run_matrix_check(root, kind="agent", target="n1", payload=cleanup_line, epoch="ep-stale", expect_allow=False)

            # Watch, send/relaunch, make_test, forget_projects: refused without epoch, allowed with current epoch
            for p_bytes in (watch_line, relaunch_line, make_test_line, forget_line):
                self._run_matrix_check(root, kind="agent", target="n1", payload=p_bytes, epoch=None, expect_allow=False)
                self._run_matrix_check(root, kind="agent", target="n1", payload=p_bytes, epoch="ep-live", expect_allow=True)

            # Invalid relaunch model and nonexistent direct mode="relaunch" refused even with current epoch
            self._run_matrix_check(root, kind="agent", target="n1", payload=bad_relaunch, epoch="ep-live", expect_allow=False)
            self._run_matrix_check(root, kind="agent", target="n1", payload=direct_relaunch, epoch="ep-live", expect_allow=False)

            # Always-refused modes even with current epoch
            for banned in ("lark_setup", "server_pairing", "server_request", "install", "keepalive", "unknown_x"):
                b_line = json.dumps({"op": "hello", "mode": banned}).encode() + b"\n"
                self._run_matrix_check(root, kind="agent", target="n1", payload=b_line, epoch="ep-live", expect_allow=False)
                self._run_matrix_check(root, kind="agent", target="n1", payload=b_line, epoch=None, expect_allow=False)

            # Missing mode & extra trailing bytes on probe
            self._run_matrix_check(root, kind="agent", target="n1", payload=b'{"op":"hello"}\n', epoch="ep-live", expect_allow=False)
            self._run_matrix_check(root, kind="agent", target="n1", payload=probe_line + b"extra", epoch=None, expect_allow=False)

            # Wrong target / unowned host rejected
            self._run_matrix_check(root, kind="ssh", target="unowned", payload=probe_ext, epoch="ep-live", expect_allow=False)

            # Gate: requires current epoch, empty input, allowed op
            with patch.object(access_gate, "command", side_effect=lambda op: ["/bin/true", op] if op in ("status", "renew") else None):
                self._run_matrix_check(root, kind="gate", target="n2", payload=b"", epoch=None, expect_allow=False, op="status")
                self._run_matrix_check(root, kind="gate", target="n2", payload=b"nonempty", epoch="ep-live", expect_allow=False, op="status")
                self._run_matrix_check(root, kind="gate", target="n2", payload=b"", epoch="ep-live", expect_allow=True, op="renew")

    def test_real_producer_bytes_filepush_spawn_cleanup_and_hostlink_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared"
            _make_active_leader(root, node="n1", epoch="ep-live")
            captured = []

            def fake_run(argv, **kw):
                captured.append(kw.get("input"))
                return subprocess.CompletedProcess(
                    argv, 0,
                    b'{"ev":"result","ok":true,"entries":[],"created":true,"pid":999,"session":"s1"}\n',
                    b"",
                )

            tr_no_epoch = sr.Transport(
                root, "n1", ["n1", "n2"], gateways={"ext1": "n1"},
                owned_hosts={"n1": "n1", "n2": "n2", "ext1": "ext1"},
                frontdesk_node="n1", epoch=None, local_run=fake_run,
            )

            # 1. Real filepush.push bytes (store_files) including declared vs actual body mismatch
            src_file = Path(tmp) / "doc.txt"
            src_file.write_bytes(b"hello filepush bytes")
            items = [{
                "path": str(src_file), "name": "doc.txt", "kind": "file",
            }]
            stored, err = filepush.push(tr_no_epoch.run, "ext1", items, day="20261129")
            self.assertIsNone(err, (stored, err))
            self.assertEqual(len(captured), 1)

            # Declared vs actual body mismatch fails admission
            hdr, tail = captured[0].split(b"\n", 1)
            bad_mismatch = hdr + b"\n" + tail + b"EXTRA"
            r_bad = tr_no_epoch.run(remote.command("ext1"), input=bad_mismatch, timeout=5)
            self.assertEqual(r_bad.returncode, 125)

            # 2. Real spawn_session.agent_args + testdirs.one_shot for all 3 engines, preserving tab label vs host_label
            with patch.object(remote, "hosts", return_value={"ext1": "ext1"}):
                for kind, extra_kw in [
                    ("claude", {"model": "sonnet", "effort": "high"}),
                    ("codex", {"model": "gpt-5.4", "effort": "xhigh"}),
                    ("agy", {"model": "gemini-3-flash", "effort": "medium"}),
                ]:
                    args = spawn_session.agent_args(kind, f"sess_{kind}", **extra_kw)
                    captured.clear()
                    res = testdirs.one_shot(
                        "ext1", {
                            "mode": "spawn", "kind": kind, "name": f"sess_{kind}",
                            "label": "My Tab Title", "cwd": "~/proj", "args": args,
                        },
                        run=tr_no_epoch.run,
                    )
                    self.assertTrue(res.get("ok"), (kind, res))
                    fr = sr.InputFramer("agent", sr.known_payloads())
                    fr.feed(captured[0])
                    fr.mark_eof()
                    self.assertIsNone(fr.error)
                    sent_obj = fr.hello_obj
                    self.assertEqual(sent_obj["label"], "My Tab Title")
                    self.assertEqual(sent_obj["host_label"], "ext1")

            # Unsupported site extra args rejected by producer (both claude permission args and codex extra args)
            with patch.object(config, "CLAUDE_PERMISSION_ARGS", ["--settings", "/tmp/x"], create=True):
                with self.assertRaises(ValueError):
                    spawn_session.agent_args("claude", "s1", "sonnet", "medium")
            with patch.object(config, "CODEX_EXTRA_ARGS", ["-c", "shell_cmd=id"], create=True):
                with self.assertRaises(ValueError):
                    spawn_session.agent_args("codex", "s2", "gpt-5.4", "high")

            # 3. HostLink.run_once("probe") closes stdin so deferred local popen starts and completes cleanly
            def fake_probe_popen(argv, **kw):
                class ProbeProc:
                    pid = 55555

                    def __init__(self):
                        self.stdin = io.BytesIO()
                        self.stdout = io.BytesIO(b'{"op":"hello","sessions":[]}\n')
                        self.stderr = io.BytesIO(b"")

                    def poll(self):
                        return 0

                    def wait(self, timeout=None):
                        return 0

                    def terminate(self):
                        pass

                    def kill(self):
                        pass
                return ProbeProc()

            tr_popen = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"},
                frontdesk_node="n1", epoch=None, local_popen=fake_probe_popen,
            )
            seen = []
            link = remote.HostLink("n1", "n1", lambda label, ev: seen.append(ev), lambda msg: None, popen=tr_popen.popen)
            link.run_once(mode="probe")
            self.assertTrue(any(e.get("op") == "hello" for e in seen))

    def test_deferred_popen_and_relay_enforce_bounded_readiness_deadlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared"
            _make_active_leader(root, node="n1", epoch="ep-live")
            now = [100.0]

            def fake_sleep(dt):
                now[0] += max(dt, 1.0)

            # 1. Relay hello_timeout when caller never writes hello
            relay = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"},
                frontdesk_node="n1", poll_every=0.1, sleep=fake_sleep,
                mono_clock=lambda: now[0], hello_deadline_s=5.0, oneshot_deadline_s=8.0,
            )
            c = relay.conns() / "c_timeout"
            c.mkdir(mode=0o700)
            _write_private(c / "spec.json", json.dumps({
                "version": 1, "kind": "agent", "owner": {"node": "n1", "pid": os.getpid(), "epoch": None},
            }).encode())
            relay._serve(c.name)
            self.assertEqual(json.loads((c / "exit").read_text())["rc"], 125)
            self.assertIn("hello_timeout", (c / "err").read_text())

            # 2. Deferred local Transport.popen deadline triggers even if caller only reads stdout without writing
            tr = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch=None, hello_deadline_s=0.05, oneshot_deadline_s=0.1,
            )
            proc = tr.popen(remote.command("n1"))
            try:
                out = proc.stdout.read()
                self.assertEqual(out, b"")
                self.assertEqual(proc.wait(timeout=2.0), 125)
                self.assertIn(b"hello_timeout", proc.stderr.read())
            finally:
                for s in (proc.stdout, proc.stderr):
                    try:
                        s.close()
                    except Exception:
                        pass

            # 3. Incremental bootstrap stripping with chunked remote.payload()
            agent_bytes = (ROUTER / "remote_agent.py").read_bytes()
            framed = remote.payload(agent_bytes) + b'{"op":"hello","mode":"probe"}\n'
            framer = sr.InputFramer("agent", sr.known_payloads())
            for i in range(0, len(framed), 97):
                framer.feed(framed[i:i + 97])
            framer.mark_eof()
            self.assertIsNone(framer.error)
            self.assertEqual(framer.hello_obj, {"op": "hello", "mode": "probe"})

    def test_remote_agent_watch_bounds_remember_batching_and_symlink_cleanup_protection(self):
        # Watch frame validation
        self.assertTrue(ra._validate_watch_frame({"op": "ping"}))
        self.assertTrue(ra._validate_watch_frame({"op": "stop"}))
        self.assertTrue(ra._validate_watch_frame({
            "op": "tail", "sid": "s1", "path": "/tmp/a.jsonl", "kind": "claude",
            "fgen": None, "offset": None, "since": 1700000000.25,
        }))
        self.assertTrue(ra._validate_watch_frame({"op": "screen", "sid": "s1", "req": "r1", "lines": None}))
        self.assertFalse(ra._validate_watch_frame({"op": "hello", "mode": "probe"}))
        self.assertFalse(ra._validate_watch_frame({"op": "send", "action": "prompt"}))
        self.assertFalse(ra._validate_watch_frame({"op": "lark_setup"}))
        self.assertFalse(ra._validate_watch_frame({"op": "screen", "sid": "s1", "req": "r1", "lines": True}))

        # Remember batching respects both <=50 records and <=60000 bytes
        big_recs = [
            {"sid": f"s{i}", "pid": 1000 + i, "procStart": "Mon Nov 29 10:00:00 2026",
             "cwd": "/tmp/" + ("x" * 1800), "seen": 1700000000.0 + i}
            for i in range(65)
        ]
        batches = list(rb.iter_remember_batches(big_recs))
        self.assertGreaterEqual(len(batches), 3)
        total = 0
        for batch in batches:
            self.assertLessEqual(len(batch), 50)
            frame = {"op": "remember", "records": batch}
            encoded = json.dumps(frame, separators=(",", ":")).encode("utf-8")
            self.assertLessEqual(len(encoded), ra.WATCH_FRAME_MAX)
            self.assertTrue(ra._validate_watch_frame(frame))
            total += len(batch)
        self.assertEqual(total, 65)

        # cleanup_test_dir rejects symlink alias pointing outside test_root without calling forget
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "real_work_dir"
            outside.mkdir()
            troot = Path(ra.test_root())
            troot.mkdir(parents=True, exist_ok=True)
            alias = troot / f"sym_alias_{os.getpid()}_{time.time_ns()}"
            try:
                os.symlink(outside, alias)
                forgot = []
                res = ra.cleanup_test_dir(tmp, str(alias), forget=lambda h, p: forgot.append(p))
                self.assertFalse(res["ok"])
                self.assertEqual(forgot, [])
                self.assertTrue(outside.exists())
            finally:
                if alias.is_symlink():
                    alias.unlink()


# ------------------------------------------------------------------ 4. Frontdesk engines end-to-end

class FrontdeskEnginesEndToEndTests(unittest.TestCase):

    def _provision_exec_dir(self, tmp_p: Path, target_home: Path, *, sleep_s: float = 0.0):
        exec_dir = tmp_p / "code"
        exec_dir.mkdir(mode=0o700)
        shutil.copy2(ROUTER / "server_frontdesk_exec.py", exec_dir / "server_frontdesk_exec.py")
        shutil.copy2(ROUTER / "remote_agent.py", exec_dir / "remote_agent.py")
        rec_c = tmp_p / "rec_claude.json"
        rec_a = tmp_p / "rec_agy.json"
        c_bin = _make_fake_engine_script(tmp_p / "tools" / "claude", "claude", rec_c, sleep_s=sleep_s)
        a_bin = _make_fake_engine_script(tmp_p / "tools" / "agy", "agy", rec_a, sleep_s=sleep_s)
        _, manifest = sb.render_config(
            "cli_a1b2c3d4e5f6", {"n1": "n1", "n2": "n2"}, frontdesk_node="n1",
            tools={"CLAUDE": str(c_bin), "AGY": str(a_bin)}, with_manifest=True,
        )
        _write_private(exec_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest))
        return exec_dir, rec_c, rec_a

    def test_local_server_remote_relay_and_mac_runner_both_engines_and_four_tuple_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            home = tmp_p / "home"
            home.mkdir()
            root = tmp_p / "shared"
            exec_dir, rec_c, rec_a = self._provision_exec_dir(tmp_p, home)
            _make_active_leader(root, node="n1", epoch="ep-fd")

            # 1. Local server_frontdesk (claude + switch to agy)
            tr_local = sr.Transport(
                root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                frontdesk_node="n1", epoch="ep-fd",
            )
            with patch.dict(os.environ, {"HOME": str(home)}), \
                 patch.object(sfd, "HERE", exec_dir), \
                 patch.object(sr, "HERE", exec_dir), \
                 patch.object(config, "FRONTDESK_NODE", "n1", create=True), \
                 patch.object(config, "CLAUDE_WORKDIR", "~/lark-bridge-desk", create=True), \
                 patch.object(config, "CLAUDE_MODEL", "sonnet", create=True), \
                 patch.object(config, "AGY_MODEL", "gemini-3-flash", create=True), \
                 patch.object(config, "FRONTDESK_ENGINE", "claude", create=True), \
                 patch.object(config, "FRONTDESK_PERMISSION", "bypassPermissions", create=True):
                fd_state = {}
                desk = sfd.FrontDesk(
                    fd_state, lambda: None,
                    sfd.spawner(tr_local, "n1", root=root, exec_path=exec_dir / "server_frontdesk_exec.py"),
                    node="n1",
                )
                r1 = desk.run("hi claude")
                self.assertEqual(r1, "claude ok")
                self.assertEqual(fd_state["frontdesk"]["session_id"], "11111111-1111-1111-1111-111111111111")
                # Switch engine to agy and run turn
                _, new_kind = desk.switch("agy", busy=False)
                self.assertEqual(new_kind, "agy")
                r2 = desk.run("hi agy")
                self.assertEqual(r2, "agy ok")
                self.assertEqual(fd_state["frontdesk"][fde.STATE_KEY["agy"]], "22222222-2222-2222-2222-222222222222")
                self.assertTrue(json.loads(rec_a.read_text())["gemini_md_exists"])

            # 2. Remote server_frontdesk via Relay (leader on n2, frontdesk on n1)
            _make_active_leader(root, node="n2", epoch="ep-fd-remote")
            sr.write_heartbeat(root, "n1")
            relay_stop = threading.Event()
            with patch.dict(os.environ, {"HOME": str(home)}), \
                 patch.object(sr, "HERE", exec_dir), \
                 patch.object(sfd, "HERE", exec_dir), \
                 patch.object(config, "FRONTDESK_NODE", "n1", create=True), \
                 patch.object(config, "CLAUDE_WORKDIR", "~/lark-bridge-desk", create=True), \
                 patch.object(config, "CLAUDE_MODEL", "sonnet", create=True), \
                 patch.object(config, "AGY_MODEL", "gemini-3-flash", create=True), \
                 patch.object(config, "FRONTDESK_ENGINE", "claude", create=True), \
                 patch.object(config, "FRONTDESK_PERMISSION", "bypassPermissions", create=True):
                relay = sr.Relay(
                    root, "n1", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                    frontdesk_node="n1", poll_every=0.01, kill_grace_s=0.1,
                )
                rth = threading.Thread(target=relay.serve, args=(relay_stop,), daemon=True)
                rth.start()
                try:
                    tr_rem = sr.Transport(
                        root, "n2", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                        frontdesk_node="n1", epoch="ep-fd-remote", poll_every=0.01,
                    )
                    rem_state = {}
                    desk_rem = sfd.FrontDesk(
                        rem_state, lambda: None,
                        sfd.spawner(tr_rem, "n1", root=root),
                        node="n1",
                    )
                    rr = desk_rem.run("remote turn")
                    self.assertEqual(rr, "claude ok")
                finally:
                    relay_stop.set()
                    rth.join(timeout=5.0)
                    self.assertFalse(rth.is_alive())

            # 3. Mac bridge.Runner with 4-tuple engine-child PID verification & conditional cleanup
            observed_records = []
            real_popen = subprocess.Popen

            def spy_record_wait(proc_self, *a, **kw):
                return real_popen.wait(proc_self, *a, **kw)

            # Create a slow fake claude so we can inspect frontdesk.process.json while running
            slow_rec = tmp_p / "slow_rec.json"
            slow_c = _make_fake_engine_script(tmp_p / "tools" / "claude", "claude", slow_rec, sleep_s=0.3)
            _ = slow_c
            rec_file = exec_dir / "frontdesk.process.json"
            with patch.dict(os.environ, {"HOME": str(home)}), \
                 patch.object(bridge, "HERE", exec_dir), \
                 patch.object(bridge.config, "CLAUDE_WORKDIR", str(home / "lark-bridge-desk"), create=True), \
                 patch.object(bridge.config, "CLAUDE_MODEL", "sonnet", create=True), \
                 patch.object(bridge.config, "AGY_MODEL", "gemini-3-flash", create=True), \
                 patch.object(bridge.config, "FRONTDESK_ENGINE", "claude", create=True), \
                 patch.object(bridge.config, "FRONTDESK_PERMISSION", "bypassPermissions", create=True):
                runner = bridge.Runner({"session_id": None, "fresh_next": True})
                done = threading.Event()
                res_box = []

                def _go():
                    try:
                        res_box.append(runner.run("mac turn"))
                    finally:
                        done.set()

                th = threading.Thread(target=_go)
                th.start()
                # Poll briefly for live 4-tuple record while child sleeps
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not done.is_set():
                    if rec_file.exists():
                        try:
                            observed_records.append(json.loads(rec_file.read_text()))
                            break
                        except Exception:
                            pass
                    time.sleep(0.02)
                th.join(timeout=10.0)
                self.assertEqual(len(res_box), 1)
                self.assertEqual(res_box[0], "claude ok")
                self.assertTrue(observed_records, "expected live 4-tuple frontdesk record during turn")
                child_pid = json.loads(slow_rec.read_text())["pid"]
                # Record MUST capture 4-tuple of the engine child PID, NOT executor wrapper PID
                self.assertEqual(observed_records[0]["version"], 1)
                self.assertEqual(observed_records[0]["pid"], child_pid)
                self.assertTrue(observed_records[0].get("host"))
                self.assertTrue(observed_records[0].get("process_start"))
                self.assertTrue(observed_records[0].get("comm"))
                self.assertEqual(observed_records[0]["kind"], "claude")
                # Record cleaned up after turn completion
                self.assertFalse(rec_file.exists())

    def test_pre_launch_rejection_preserves_fresh_next_event_cap_and_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            home = tmp_p / "home"
            home.mkdir()
            root = tmp_p / "shared"
            exec_dir, _, _ = self._provision_exec_dir(tmp_p, home)
            _make_active_leader(root, node="n1", epoch="ep-fd")

            # 1. Corrupt manifest -> pre-launch rejection preserves fresh_next=True
            _write_private(exec_dir / "frontdesk-exec.json", b"{corrupt")
            tr = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"},
                frontdesk_node="n1", epoch="ep-fd",
            )
            with patch.dict(os.environ, {"HOME": str(home)}), \
                 patch.object(sfd, "HERE", exec_dir), \
                 patch.object(config, "FRONTDESK_NODE", "n1", create=True), \
                 patch.object(config, "CLAUDE_WORKDIR", "~/lark-bridge-desk", create=True), \
                 patch.object(config, "FRONTDESK_ENGINE", "claude", create=True):
                st_pre = {"frontdesk": {"fresh_next": True}}
                desk = sfd.FrontDesk(
                    st_pre, lambda: None,
                    sfd.spawner(tr, "n1", root=root, exec_path=exec_dir / "server_frontdesk_exec.py"),
                    node="n1",
                )
                res = desk.run("hello")
                self.assertTrue(isinstance(res, str) and res)
                self.assertTrue(st_pre["frontdesk"].get("fresh_next"), "fresh_next must be preserved on pre-launch rejection")

            # 2. >1 MiB single event line triggers event_too_large refusal
            huge_bin = tmp_p / "tools" / "claude_huge"
            huge_bin.write_text(
                f"#!{sys.executable}\nimport sys\nsys.stdout.write('x' * (1024 * 1024 + 64) + '\\n')\nsys.stdout.flush()\n",
                encoding="utf-8",
            )
            os.chmod(huge_bin, 0o755)
            _, man_huge = sb.render_config(
                "cli_a1b2c3d4e5f6", {"n1": "n1"}, frontdesk_node="n1",
                tools={"CLAUDE": str(huge_bin), "AGY": str(huge_bin)}, with_manifest=True,
            )
            _write_private(exec_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(man_huge))
            p = subprocess.run(
                [sys.executable, "-I", str(exec_dir / "server_frontdesk_exec.py")],
                input=json.dumps({
                    "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                    "prompt": "hi",
                    "options": {"model": "sonnet", "resume": None, "parent_session": None, "fresh_next": True},
                }).encode() + b"\n",
                cwd=str(exec_dir), env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                capture_output=True, timeout=15,
            )
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(b"event_too_large", p.stdout + p.stderr)

            # 3. Pre-cancelled and mid-write cancellation during stdin write (blocked pipe) never hang
            r_fd, w_fd = os.pipe()
            try:
                class DummyProc:
                    def __init__(self, wf):
                        self.stdin = os.fdopen(wf, "wb", buffering=0)

                dp = DummyProc(w_fd)
                cancelled = threading.Event()
                cancelled.set()
                wth, _ = fde.start_stdin_writer(
                    dp, b"a" * (512 * 1024),
                    cancelled_fn=cancelled.is_set, timeout_s=1.0,
                )
                self.assertIsNone(wth)
                self.assertTrue(dp.stdin.closed)
                self.assertEqual(os.read(r_fd, 64), b"")
            finally:
                try:
                    os.close(r_fd)
                except OSError:
                    pass

            r_fd2, w_fd2 = os.pipe()
            try:
                dp2 = DummyProc(w_fd2)
                cancelled2 = threading.Event()
                wth2, _ = fde.start_stdin_writer(
                    dp2, b"b" * (512 * 1024),
                    cancelled_fn=cancelled2.is_set, timeout_s=5.0,
                )
                self.assertIsNotNone(wth2)
                time.sleep(0.05)
                cancelled2.set()
                wth2.join(timeout=3.0)
                self.assertFalse(wth2.is_alive())
            finally:
                try:
                    os.close(r_fd2)
                except OSError:
                    pass

    def test_frontdesk_and_runner_launch_publication_cancel_barriers_both_engines_and_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            home = tmp_p / "home"
            home.mkdir(mode=0o700)
            wd = home / "desk"
            wd.mkdir(mode=0o700)
            exec_dir = tmp_p / "exec"
            exec_dir.mkdir(mode=0o700)
            shutil.copy2(ROUTER / "server_frontdesk_exec.py", exec_dir / "server_frontdesk_exec.py")

            biz_log = tmp_p / "biz_delivered.log"
            fake_claude = _make_fake_engine_script(tmp_p / "bin" / "claude", "claude", biz_log, sleep_s=0.02)
            fake_agy = _make_fake_engine_script(tmp_p / "bin" / "agy", "agy", biz_log, sleep_s=0.02)
            manifest = {
                "version": 1,
                "claude_bin": str(fake_claude),
                "agy_bin": str(fake_agy),
                "workdir": str(wd),
                "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
            }
            sfx.secure_write_atomic(exec_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest),
                                    mode=0o600, check_parent_private=False)

            real_popen = subprocess.Popen
            real_start_writer = fde.start_stdin_writer

            # 1. Server FrontDesk (local executor): all 4 launch/publication/write barriers + both engines
            for engine_kind in ("claude", "agy"):
                for barrier_point in ("pre_spawn", "post_popen_pre_publish", "pre_stdin_write", "mid_stdin_write"):
                    with self.subTest(server_desk=(engine_kind, barrier_point)):
                        biz_log.unlink(missing_ok=True)
                        rec_path = tmp_p / f"fd_{engine_kind}_{barrier_point}.record.json"
                        state = {"frontdesk": {"session_id": None, "agy_conversation_id": None,
                                               "frontdesk_kind": engine_kind, "fresh_next": True}}
                        entered = threading.Event()
                        release = threading.Event()
                        spawned_procs = []

                        def make_spawn(req):
                            if barrier_point == "pre_spawn":
                                # Should never reach spawn when cancelled at pre_spawn
                                spawned_procs.append("unexpected")
                                raise AssertionError("spawn must not be called after pre_spawn cancel")
                            if barrier_point == "mid_stdin_write":
                                p = real_popen(
                                    [sys.executable, "-c", "import time; time.sleep(60)"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True,
                                )
                            else:
                                p = fde.spawn_local_executor(exec_dir / "server_frontdesk_exec.py", tmp_p / "fd_err.log")
                            spawned_procs.append(p)
                            if barrier_point == "post_popen_pre_publish":
                                entered.set()
                                release.wait(5.0)
                            return p

                        desk = sfd.FrontDesk(state, lambda: None, make_spawn, node="n1", log=lambda m: None)
                        eng_cls = fde.ClaudeEngine if engine_kind == "claude" else fde.AgyEngine
                        real_build_req = eng_cls.build_request

                        def gated_build_req(eng_self, *a, **kw):
                            res = real_build_req(eng_self, *a, **kw)
                            if barrier_point == "pre_spawn":
                                entered.set()
                                release.wait(5.0)
                            return res

                        def gated_writer(proc, payload, **kw):
                            if barrier_point == "pre_stdin_write":
                                entered.set()
                                release.wait(5.0)
                            elif barrier_point == "mid_stdin_write":
                                # Pad payload to exceed OS pipe buffer so writer blocks mid-write until cancelled
                                payload = payload + (b" " * (512 * 1024))
                                th, eb = real_start_writer(proc, payload, **kw)
                                entered.set()
                                return th, eb
                            return real_start_writer(proc, payload, **kw)

                        out = []
                        try:
                            with patch.object(sfd, "RECORD", rec_path), \
                                 patch.object(eng_cls, "build_request", autospec=True, side_effect=gated_build_req), \
                                 patch.object(fde, "start_stdin_writer", side_effect=gated_writer), \
                                 patch.dict(os.environ, {"HOME": str(home)}):
                                wth = threading.Thread(target=lambda: out.append(desk.run("secret turn")), daemon=True)
                                wth.start()
                                self.assertTrue(entered.wait(5.0), f"barrier {barrier_point} not hit")
                                if barrier_point == "mid_stdin_write":
                                    time.sleep(0.05)
                                self.assertTrue(desk.cancel(), f"cancel() must return True at {barrier_point}")
                                release.set()
                                wth.join(timeout=5.0)
                                self.assertFalse(wth.is_alive())
                            self.assertEqual(out, ["已取消当前任务。"])
                            self.assertTrue(desk.cancelled)
                            self.assertTrue(state["frontdesk"]["fresh_next"], "cancelled before launch must preserve fresh_next")
                            self.assertFalse(biz_log.exists(), f"business must not execute at {barrier_point}")
                            for p in spawned_procs:
                                if isinstance(p, subprocess.Popen):
                                    self.assertIsNotNone(p.poll())
                                    self.assertFalse(_proc_alive(p.pid))
                            self.assertIsNone(desk.proc)
                            self.assertTrue(desk.stop_and_join(timeout=3.0))
                        finally:
                            release.set()
                            for p in spawned_procs:
                                if isinstance(p, subprocess.Popen) and _proc_alive(p.pid):
                                    try:
                                        os.killpg(p.pid, signal.SIGKILL)
                                    except OSError:
                                        pass

            # 2. FrontDesk over Relay FsProcess: cancel during post-spawn pre-publish delivers zero business input
            root = tmp_p / "shared_fd"
            _make_active_leader(root, node="n1", epoch="ep-fd-b3")
            _make_active_leader(root, node="n2", epoch="ep-fd-b3")
            sr.write_heartbeat(root, "n2", leader=False, bus="stopped")
            biz_log.unlink(missing_ok=True)
            entered_rel = threading.Event()
            release_rel = threading.Event()
            relay_fd = sr.Relay(
                root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, frontdesk_node="n2",
                poll_every=0.01, kill_grace_s=0.15,
            )
            r_stop = threading.Event()
            r_th = threading.Thread(target=relay_fd.serve, args=(r_stop,), daemon=True)
            r_th.start()
            try:
                def gated_relay_spawn(req):
                    fp = sr.FsProcess(
                        root, "n2", poll_every=0.01,
                        spec={"version": 1, "kind": "frontdesk"},
                        epoch="ep-fd-b3", owner_node="n1",
                    )
                    entered_rel.set()
                    release_rel.wait(5.0)
                    return fp

                desk_rel = sfd.FrontDesk(
                    {"frontdesk": {"session_id": None, "fresh_next": True}},
                    lambda: None, gated_relay_spawn, node="n2", log=lambda m: None,
                )
                out_rel = []
                w_rel = threading.Thread(target=lambda: out_rel.append(desk_rel.run("relay turn")), daemon=True)
                w_rel.start()
                self.assertTrue(entered_rel.wait(5.0))
                self.assertTrue(desk_rel.cancel())
                release_rel.set()
                w_rel.join(timeout=5.0)
                self.assertFalse(w_rel.is_alive())
                self.assertEqual(out_rel, ["已取消当前任务。"])
                self.assertFalse(biz_log.exists())
                self.assertTrue(desk_rel.stop_and_join(timeout=3.0))
            finally:
                release_rel.set()
                r_stop.set()
                r_th.join(timeout=5.0)

            # 3. Already-registered worker entering FrontDesk.run() AFTER FrontDesk.close() is rejected
            #    AND agy retry cannot bypass cancellation on the same generation token
            closed_spawned = []
            desk_cl = sfd.FrontDesk(
                {"frontdesk": {"session_id": None, "fresh_next": False}},
                lambda: None, lambda req: closed_spawned.append(req), node="n1", log=lambda m: None,
            )
            desk_cl.close()
            self.assertEqual(desk_cl.run("late worker turn"), "已取消当前任务。")
            self.assertTrue(desk_cl.cancelled)
            self.assertEqual(closed_spawned, [])

            # Agy retry cancellation: cancel during retry_once check prevents attempt 1 from launching
            agy_spawns = [0]

            class RetryableProc:
                def __init__(self):
                    self.stdin = io.BytesIO()
                    self.stdout = io.BytesIO(b'{"type":"result","is_error":true,"error":"no conversation"}\n')
                    self.returncode = 1

                def wait(self):
                    return 1

                def poll(self):
                    return 1

                def kill(self):
                    return None

            desk_agy = sfd.FrontDesk(
                {"frontdesk": {"agy_conversation_id": "conv1", "frontdesk_kind": "agy", "fresh_next": False}},
                lambda: None, lambda req: (agy_spawns.__setitem__(0, agy_spawns[0] + 1) or RetryableProc()),
                node="n1", log=lambda m: None,
            )
            orig_retry = fde.AgyEngine.retry_once

            def cancel_before_retry(eng_self, turn):
                desk_agy.cancel()
                return True

            with patch.object(fde.AgyEngine, "retry_once", autospec=True, side_effect=cancel_before_retry):
                res_agy = desk_agy.run("agy retry turn")
            self.assertEqual(res_agy, "已取消当前任务。")
            self.assertEqual(agy_spawns[0], 1, "cancelled turn must not start retry attempt 1")

            # Subsequent normal turn after non-closed cancel gets a new generation and succeeds!
            normal_res = desk_agy.run("normal follow-up")
            self.assertNotEqual(normal_res, "已取消当前任务。")
            self.assertEqual(agy_spawns[0], 2)

            # 4. Mac bridge.Runner: post-Popen pre-publish cancel barrier for both engines
            for engine_kind in ("claude", "agy"):
                with self.subTest(mac_runner_barrier=engine_kind):
                    biz_log.unlink(missing_ok=True)
                    mac_rec = tmp_p / f"mac_{engine_kind}.record.json"
                    entered_m = threading.Event()
                    release_m = threading.Event()
                    spawned_m = []

                    class GatedPopen(real_popen):
                        def __init__(self_p, argv, **kw):
                            super().__init__(argv, **kw)
                            spawned_m.append(self_p)
                            entered_m.set()
                            release_m.wait(5.0)

                    runner = bridge.Runner({
                        "session_id": None, "agy_conversation_id": None,
                        "frontdesk_kind": engine_kind, "fresh_next": True,
                    })
                    out_m = []
                    try:
                        with patch.object(bridge, "FRONTDESK_RECORD", mac_rec), \
                             patch.object(bridge, "WORKDIR", wd), \
                             patch.object(bridge, "CLAUDE", str(fake_claude)), \
                             patch.object(bridge, "AGY", str(fake_agy)), \
                             patch.object(bridge.Runner, "_exec_script", return_value=exec_dir / "server_frontdesk_exec.py"), \
                             patch.object(bridge.subprocess, "Popen", GatedPopen), \
                             patch.dict(os.environ, {"HOME": str(home)}):
                            mth = threading.Thread(target=lambda: out_m.append(runner.run("mac turn")), daemon=True)
                            mth.start()
                            self.assertTrue(entered_m.wait(5.0))
                            self.assertTrue(runner.cancel(), "Runner.cancel() must return True before proc publication")
                            release_m.set()
                            mth.join(timeout=5.0)
                            self.assertFalse(mth.is_alive())
                        self.assertEqual(out_m, ["已取消当前任务。"])
                        self.assertTrue(runner.cancelled)
                        self.assertFalse(biz_log.exists(), "Mac Runner must not deliver business input after cancel")
                        self.assertEqual(len(spawned_m), 1)
                        self.assertIsNotNone(spawned_m[0].poll())
                        self.assertFalse(_proc_alive(spawned_m[0].pid))
                        self.assertIsNone(runner.proc)
                    finally:
                        release_m.set()
                        for p in spawned_m:
                            if _proc_alive(p.pid):
                                try:
                                    os.killpg(p.pid, signal.SIGKILL)
                                except OSError:
                                    pass

    def test_agy_retry_freezes_turn_snapshot_against_midturn_switch_local_relay_and_mac_runner(self):
        """Mid-turn /frontdesk claude before agy's retryable error must not switch the retry attempt to Claude:
        current turn executes ['agy', 'agy'] with identical frozen snapshot, next turn uses 'claude', and
        cancelling before retry still prevents attempt 1 across server local, server relay, and Mac Runner."""
        real_popen = subprocess.Popen
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            home = tmp_p / "home"
            exec_dir = tmp_p / "deploy"
            wd = tmp_p / "wd"
            for d in (root, home, exec_dir, wd):
                d.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(ROUTER / "server_frontdesk_exec.py", exec_dir / "server_frontdesk_exec.py")
            shutil.copy2(ROUTER / "remote_agent.py", exec_dir / "remote_agent.py")

            call_log = tmp_p / "engine_calls.jsonl"
            gate_file = tmp_p / "attempt0_release.flag"
            entered_file = tmp_p / "attempt0_entered.flag"

            fake_agy = tmp_p / "fake_agy"
            fake_agy.write_text(
                f"""#!{sys.executable}
import json, os, sys, time
log_path = {str(call_log)!r}
entered = {str(entered_file)!r}
gate = {str(gate_file)!r}
args = sys.argv[1:]
count = 0
if os.path.exists(log_path):
    with open(log_path, "r", encoding="utf-8") as rf:
        count = sum(1 for ln in rf if ln.strip())
with open(log_path, "a", encoding="utf-8") as wf:
    wf.write(json.dumps({{"kind": "agy", "args": args}}) + "\\n")
if count == 0:
    open(entered, "w").write("1")
    deadline = time.monotonic() + 5.0
    while not os.path.exists(gate) and time.monotonic() < deadline:
        time.sleep(0.01)
    print(json.dumps({{
        "event": "result",
        "result": {{"status": "ERROR", "error": "failed to start conversation: empty conversation id"}}
    }}), flush=True)
    sys.exit(0)
print(json.dumps({{
    "event": "result",
    "conversation_id": "agy-conv-retry-ok",
    "result": {{"status": "SUCCESS", "response": "agy retry succeeded"}}
}}), flush=True)
""",
                encoding="utf-8",
            )
            os.chmod(fake_agy, 0o755)
            fake_claude = tmp_p / "fake_claude"
            fake_claude.write_text(
                f"""#!{sys.executable}
import json, sys
with open({str(call_log)!r}, "a", encoding="utf-8") as wf:
    wf.write(json.dumps({{"kind": "claude", "args": sys.argv[1:]}}) + "\\n")
print(json.dumps({{
    "type": "result", "session_id": "claude-existing-1",
    "result": "claude next turn reply", "is_error": False
}}), flush=True)
""",
                encoding="utf-8",
            )
            os.chmod(fake_claude, 0o755)
            manifest = {
                "version": 1,
                "claude_bin": str(fake_claude),
                "agy_bin": str(fake_agy),
                "workdir": str(wd),
                "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
            }
            sfx.secure_write_atomic(exec_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)

            def read_calls():
                if not call_log.exists():
                    return []
                return [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]

            def reset_markers():
                for p in (call_log, gate_file, entered_file):
                    p.unlink(missing_ok=True)

            # 1. Server FrontDesk local path
            with self.subTest("server_frontdesk_local"):
                reset_markers()
                _make_active_leader(root, node="n1", epoch="ep-m5-loc")
                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                tr_loc = sr.Transport(
                    root, "n1", ["n1"], owned_hosts={"n1": "n1"},
                    frontdesk_node="n1", epoch="ep-m5-loc",
                )
                state_loc = {
                    "frontdesk": {
                        "session_id": "claude-existing-1",
                        "agy_conversation_id": None,
                        "frontdesk_kind": "agy",
                        "fresh_next": True,
                    }
                }
                seen_reqs = []
                base_spawn = sfd.spawner(
                    tr_loc, "n1", root=root,
                    log_path=tmp_p / "loc_fd.err.log",
                    exec_path=exec_dir / "server_frontdesk_exec.py",
                )

                def capture_spawn(req):
                    seen_reqs.append(json.loads(json.dumps(req)))
                    return base_spawn(req)

                desk = sfd.FrontDesk(state_loc, lambda: None, capture_spawn, node="n1", log=lambda m: None)
                out1 = []
                with patch.object(sfd, "RECORD", tmp_p / "m5_loc.rec.json"), \
                     patch.object(sfd, "workdir", return_value=wd), \
                     patch.object(config, "FRONTDESK_NODE", "n1", create=True), \
                     patch.object(config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                     patch.object(config, "FRONTDESK_AGY_MODEL", "gemini-4-neon", create=True), \
                     patch.object(config, "CLAUDE", str(fake_claude), create=True), \
                     patch.object(config, "AGY", str(fake_agy), create=True):
                    th = threading.Thread(target=lambda: out1.append(desk.run("turn one")), daemon=True)
                    th.start()
                    deadline = time.monotonic() + 5.0
                    while not entered_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(entered_file.exists(), "attempt 0 must enter fake_agy")
                    _, switched = desk.switch("claude", busy=True)
                    self.assertEqual(switched, "claude")
                    # Even changing model setting mid-turn must not alter the retry snapshot
                    with patch.object(config, "FRONTDESK_AGY_MODEL", "gemini-other-model", create=True):
                        gate_file.write_text("go")
                        th.join(timeout=8.0)
                    self.assertFalse(th.is_alive())
                    self.assertEqual(out1, ["agy retry succeeded"])
                    self.assertEqual([r["kind"] for r in seen_reqs], ["agy", "agy"])
                    self.assertEqual(seen_reqs[0], seen_reqs[1], "retry must reuse frozen turn request snapshot")
                    self.assertEqual([c["kind"] for c in read_calls()], ["agy", "agy"])
                    self.assertEqual(state_loc["frontdesk"]["session_id"], "claude-existing-1")
                    self.assertEqual(state_loc["frontdesk"]["agy_conversation_id"], "agy-conv-retry-ok")

                    # Next independent turn picks up the Claude switch and resumes claude-existing-1
                    out2 = desk.run("turn two")
                    self.assertEqual(out2, "claude next turn reply")
                    self.assertEqual([r["kind"] for r in seen_reqs], ["agy", "agy", "claude"])
                    self.assertEqual(seen_reqs[2]["options"]["resume"], "claude-existing-1")
                    self.assertEqual([c["kind"] for c in read_calls()], ["agy", "agy", "claude"])

            # 2. Server FrontDesk over real shared Relay (FsProcess) + cancel prevents retry
            with self.subTest("server_frontdesk_relay"):
                reset_markers()
                root_r = tmp_p / "shared_rel"
                root_r.mkdir(mode=0o700)
                _make_active_leader(root_r, node="n1", epoch="ep-m5-rel")
                sr.write_heartbeat(root_r, "n1", leader=True, bus="running")
                sr.write_heartbeat(root_r, "n2", leader=False, bus="down")
                rel = sr.Relay(
                    root_r, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                    frontdesk_node="n2", poll_every=0.01, kill_grace_s=0.15,
                )
                stop_rel = threading.Event()
                with patch.object(sr, "HERE", exec_dir):
                    rth = threading.Thread(target=rel.serve, args=(stop_rel,), daemon=True)
                    rth.start()
                    try:
                        tr_rel = sr.Transport(
                            root_r, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                            frontdesk_node="n2", epoch="ep-m5-rel", poll_every=0.01,
                        )
                        state_rel = {
                            "frontdesk": {
                                "session_id": "claude-existing-1",
                                "agy_conversation_id": None,
                                "frontdesk_kind": "agy",
                                "fresh_next": True,
                            }
                        }
                        rel_reqs = []
                        base_rel_spawn = sfd.spawner(tr_rel, "n2", root=root_r)

                        def cap_rel_spawn(req):
                            rel_reqs.append(json.loads(json.dumps(req)))
                            return base_rel_spawn(req)

                        desk_rel = sfd.FrontDesk(state_rel, lambda: None, cap_rel_spawn, node="n2", log=lambda m: None)
                        out_r1 = []
                        with patch.object(sfd, "RECORD", tmp_p / "m5_rel.rec.json"), \
                             patch.object(sfd, "workdir", return_value=wd), \
                             patch.object(config, "FRONTDESK_NODE", "n2", create=True), \
                             patch.object(config, "SERVER_NODES", {"n1": "h1", "n2": "h2"}, create=True), \
                             patch.object(config, "CLAUDE", str(fake_claude), create=True), \
                             patch.object(config, "AGY", str(fake_agy), create=True):
                            th = threading.Thread(target=lambda: out_r1.append(desk_rel.run("relay turn one")), daemon=True)
                            th.start()
                            deadline = time.monotonic() + 5.0
                            while not entered_file.exists() and time.monotonic() < deadline:
                                time.sleep(0.01)
                            self.assertTrue(entered_file.exists())
                            desk_rel.switch("claude", busy=True)
                            gate_file.write_text("go")
                            th.join(timeout=8.0)
                            self.assertFalse(th.is_alive())
                            self.assertEqual(out_r1, ["agy retry succeeded"])
                            self.assertEqual([r["kind"] for r in rel_reqs], ["agy", "agy"])
                            self.assertEqual(rel_reqs[0], rel_reqs[1])
                            self.assertEqual([c["kind"] for c in read_calls()], ["agy", "agy"])
                            out_r2 = desk_rel.run("relay turn two")
                            self.assertEqual(out_r2, "claude next turn reply")
                            self.assertEqual([r["kind"] for r in rel_reqs], ["agy", "agy", "claude"])

                            # Cancel before retryable error finishes -> zero retry
                            reset_markers()
                            state_rel["frontdesk"]["frontdesk_kind"] = "agy"
                            out_rc = []
                            th_c = threading.Thread(target=lambda: out_rc.append(desk_rel.run("relay cancel")), daemon=True)
                            th_c.start()
                            deadline = time.monotonic() + 5.0
                            while not entered_file.exists() and time.monotonic() < deadline:
                                time.sleep(0.01)
                            self.assertTrue(entered_file.exists())
                            self.assertTrue(desk_rel.cancel())
                            gate_file.write_text("go")
                            th_c.join(timeout=8.0)
                            self.assertFalse(th_c.is_alive())
                            self.assertEqual(out_rc, ["已取消当前任务。"])
                            self.assertEqual([c["kind"] for c in read_calls()], ["agy"])
                    finally:
                        stop_rel.set()
                        rth.join(timeout=5.0)

            # 3. Mac bridge.Runner with real sibling executor & real stdin capture + cancel no-retry
            with self.subTest("mac_runner"):
                reset_markers()
                mac_rec = tmp_p / "m5_mac.rec.json"
                runner = bridge.Runner({
                    "session_id": "claude-existing-1",
                    "agy_conversation_id": None,
                    "frontdesk_kind": "agy",
                    "fresh_next": True,
                })
                out_m1 = []
                with patch.object(bridge, "FRONTDESK_RECORD", mac_rec), \
                     patch.object(bridge, "WORKDIR", wd), \
                     patch.object(bridge, "CLAUDE", str(fake_claude)), \
                     patch.object(bridge, "AGY", str(fake_agy)), \
                     patch.object(bridge, "save_state", lambda st: None), \
                     patch.object(bridge.Runner, "_exec_script", return_value=exec_dir / "server_frontdesk_exec.py"), \
                     patch.dict(os.environ, {"HOME": str(home)}):
                    th = threading.Thread(target=lambda: out_m1.append(runner.run("mac turn one")), daemon=True)
                    th.start()
                    deadline = time.monotonic() + 5.0
                    while not entered_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(entered_file.exists())
                    _, sw = fde.switch_text(runner.state, "claude", busy=bool(runner.proc))
                    self.assertEqual(sw, "claude")
                    runner.state["frontdesk_kind"] = sw
                    gate_file.write_text("go")
                    th.join(timeout=8.0)
                    self.assertFalse(th.is_alive())
                    self.assertEqual(out_m1, ["agy retry succeeded"])
                    self.assertEqual([c["kind"] for c in read_calls()], ["agy", "agy"])
                    self.assertEqual(runner.state["session_id"], "claude-existing-1")
                    self.assertEqual(runner.state["agy_conversation_id"], "agy-conv-retry-ok")

                    out_m2 = runner.run("mac turn two")
                    self.assertEqual(out_m2, "claude next turn reply")
                    self.assertEqual([c["kind"] for c in read_calls()], ["agy", "agy", "claude"])

                    # Cancelled Mac Runner turn must not retry
                    reset_markers()
                    runner.state["frontdesk_kind"] = "agy"
                    out_mc = []
                    th_c = threading.Thread(target=lambda: out_mc.append(runner.run("mac cancel")), daemon=True)
                    th_c.start()
                    deadline = time.monotonic() + 5.0
                    while not entered_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(entered_file.exists())
                    self.assertTrue(runner.cancel())
                    gate_file.write_text("go")
                    th_c.join(timeout=8.0)
                    self.assertFalse(th_c.is_alive())
                    self.assertEqual(out_mc, ["已取消当前任务。"])
                    self.assertEqual([c["kind"] for c in read_calls()], ["agy"])


# ------------------------------------------------------------------ 5. Leadership fencing & quiescence races

class LeadershipFenceAndQuiescenceRaceTests(unittest.TestCase):

    def test_multiprocess_flock_fence_blocks_successor_claim_until_writer_replaces_and_preserves_all_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            home = tmp_p / "home"
            root.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            _make_owner_file(home)
            _make_active_leader(root, node="n1", epoch="ep-old")

            state_path = root / "server_state.json"
            groups_path = root / "groups.json"
            # Seed initial state with input_enabled=True and empty groups
            sfx.secure_write_atomic(state_path, json.dumps({
                "input_enabled": True, "seen": [], "queued": [],
            }).encode())
            sfx.secure_write_atomic(groups_path, json.dumps({"groups": {}}).encode())

            entered = tmp_p / "entered_fence"
            release = tmp_p / "release_fence"

            # Spawn a REAL independent Python subprocess that holds LEADERSHIP_FENCE_LOCK,
            # verifies ep-old, signals `entered`, waits for `release`, then replaces state & groups!
            child_script = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {str(HERE)!r})
import _bootstrap
import server_bridge as sb
import server_frontdesk_exec as sfx

root = Path({str(root)!r})
state_path = Path({str(state_path)!r})
groups_path = Path({str(groups_path)!r})
entered = Path({str(entered)!r})
release = Path({str(release)!r})

with sb.fence_lock(root):
    st, rec, _ = sfx.secure_read_json(root / "leader.json")
    assert st == "ok" and rec["epoch"] == "ep-old", (st, rec)
    entered.write_text("ready")
    deadline = time.monotonic() + 10.0
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert release.exists(), "release signal never arrived"
    sfx.secure_write_atomic(state_path, json.dumps({{
        "seen": ["om_just_committed"],
        "queued": [{{"mid": "om_q1", "text": "queued"}}],
    }}).encode())
    sfx.secure_write_atomic(groups_path, json.dumps({{
        "bot_open_id": "ou_bot99",
        "limiter": {{"bucket": 3}},
        "resumed_boot": ["s_boot"],
        "resumed_herdr": ["s_herdr"],
        "resume_history": [{{"chat_id": "oc_g1", "sid": "s_prev"}}],
        "groups": {{"oc_g1": {{"chat_id": "oc_g1", "session_id": "s_live", "remote": True, "remote_input": False}}}},
    }}).encode())
"""
            child = subprocess.Popen(
                [sys.executable, "-c", child_script],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                # Wait until independent child holds LEADERSHIP_FENCE_LOCK
                deadline = time.monotonic() + 5.0
                while not entered.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(entered.exists(), f"child failed early: {child.stderr.read() if child.poll() is not None else ''}")

                # Start successor claim() in a thread -> MUST block on cross-process flock
                stop = threading.Event()
                tr = sr.Transport(root, "n2", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, frontdesk_node="n1")
                succ = sb.Leader(
                    "n2", ["n1", "n2"], root=root, stop=stop, transport=tr,
                    home=home, state_path=state_path, groups_store=groups_path,
                    remote_state_path=root / "remote_state.json",
                    style_state_path=root / "group_style.json",
                )
                claimed_ev = threading.Event()
                claim_err = []

                def _do_claim():
                    try:
                        succ.claim()
                    except BaseException as exc:
                        claim_err.append(exc)
                    finally:
                        claimed_ev.set()

                cth = threading.Thread(target=_do_claim)
                cth.start()
                # Confirm successor cannot acquire fence while child still holds it
                self.assertFalse(claimed_ev.wait(0.25), "successor must wait on cross-process fence flock")

                # Release child -> child finishes os.replace + unlocks -> successor claims & reads fresh snapshot
                release.write_text("go")
                out_c, err_c = child.communicate(timeout=5.0)
                self.assertEqual(child.returncode, 0, err_c)
                cth.join(timeout=5.0)
                self.assertEqual(claim_err, [])
                self.assertTrue(claimed_ev.is_set())

                # Verify successor observed `/input off`, seen/queued, AND full groups snapshot fields
                self.assertIn("om_just_committed", succ.seen)
                self.assertEqual(len(succ.state.get("queued", [])), 1)
                self.assertIsNotNone(succ._groups_snapshot)
                self.assertEqual(succ._groups_snapshot["bot_open_id"], "ou_bot99")
                self.assertEqual(succ._groups_snapshot["limiter"], {"bucket": 3})
                self.assertEqual(succ._groups_snapshot["resumed_boot"], ["s_boot"])
                self.assertEqual(succ._groups_snapshot["resumed_herdr"], ["s_herdr"])
                self.assertEqual(succ._groups_snapshot["resume_history"], [{"chat_id": "oc_g1", "sid": "s_prev"}])
                self.assertIn("oc_g1", succ._groups_snapshot["groups"])
                self.assertFalse(groups.input_open(succ._groups_snapshot["groups"]["oc_g1"]))
                succ.quiesce()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    def test_successor_claim_rejects_old_leader_regular_finalizer_and_exception_saves(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            home = tmp_p / "home"
            root.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            _make_owner_file(home)

            state_path = root / "server_state.json"
            groups_path = root / "groups.json"
            sessions_path = root / "server_sessions.json"
            remote_path = root / "remote_state.json"

            tr1 = sr.Transport(root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, frontdesk_node="n1")
            tr2 = sr.Transport(root, "n2", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, frontdesk_node="n1")
            l1 = sb.Leader(
                "n1", ["n1", "n2"], root=root, stop=threading.Event(), transport=tr1,
                home=home, state_path=state_path, sessions_path=sessions_path,
                groups_store=groups_path, remote_state_path=remote_path,
                style_state_path=root / "group_style.json",
            )
            l1.claim()
            l1.input_enabled = True
            l1.save()

            # Successor claims and writes its own authoritative state
            l2 = sb.Leader(
                "n2", ["n1", "n2"], root=root, stop=threading.Event(), transport=tr2,
                home=home, state_path=state_path, sessions_path=sessions_path,
                groups_store=groups_path, remote_state_path=remote_path,
                style_state_path=root / "group_style.json",
            )
            l2.claim()
            l2.input_enabled = False
            l2.save()
            l2._commit_fenced(groups_path, json.dumps({"groups": {"oc_s2": {"owner": "n2"}}}).encode())
            l2._commit_fenced(sessions_path, json.dumps({"sessions": ["s2"]}).encode())
            l2._commit_fenced(remote_path, json.dumps({"records": {"s2": {}}}).encode())

            snap_state = state_path.read_bytes()
            snap_groups = groups_path.read_bytes()
            snap_sessions = sessions_path.read_bytes()
            snap_remote = remote_path.read_bytes()

            # Old leader's regular save, groups commit, sessions commit, remote commit, and quiesce finalizer ALL refuse
            l1.input_enabled = True
            with self.assertRaises(sb.LeadershipLost):
                l1.save()
            with self.assertRaises(sb.LeadershipLost):
                l1._commit_fenced(groups_path, b'{"groups":{"evil":1}}')
            with self.assertRaises(sb.LeadershipLost):
                l1._commit_fenced(sessions_path, b'{"sessions":["evil"]}')
            with self.assertRaises(sb.LeadershipLost):
                l1._commit_fenced(remote_path, b'{"records":{"evil":{}}}')
            # Finalizer / quiesce on old leader MUST NOT overwrite successor's state or retire successor's leader.json
            self.assertTrue(l1.quiesce())
            self.assertEqual(state_path.read_bytes(), snap_state)
            self.assertEqual(groups_path.read_bytes(), snap_groups)
            self.assertEqual(sessions_path.read_bytes(), snap_sessions)
            self.assertEqual(remote_path.read_bytes(), snap_remote)
            lst, lrec, _ = sr.read_leader_status(root)
            self.assertEqual(lst, "active")
            self.assertEqual(lrec["epoch"], l2.epoch)
            l2.quiesce()

    def test_blocked_worker_and_timers_finish_during_normal_and_exceptional_quiesce_before_lock_release(self):
        for mode in ("normal", "exception", "noncooperative"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    worker_started = threading.Event()
                    worker_release = threading.Event()
                    worker_finished = threading.Event()
                    lock_checked_while_blocked = []

                    timers_box = []
                    leader_box = []

                    class TestLeader(sb.Leader):
                        def run(self):
                            leader_box.append(self)
                            self.claim()
                            # Attach live DmImages/DmQuotes timers on actual production attributes
                            self.dm_files = attachments.DmImages(
                                lambda *a: None, lambda *a: None, lambda *a: None, wait=60.0,
                            )
                            self.dm_quotes = quoted.DmQuotes(lambda *a: None, hold=60.0, ack_after=60.0)
                            t_img = threading.Timer(60.0, lambda: None)
                            t_img.start()
                            self.dm_files._timers.append(t_img)
                            t_q = threading.Timer(60.0, lambda: None)
                            t_q.start()
                            self.dm_quotes._timers.append(t_q)
                            timers_box.extend([t_img, t_q])

                            def _worker():
                                worker_started.set()
                                if mode == "noncooperative":
                                    worker_release.wait(5.0)
                                    return
                                # Wait for shutdown to begin, then acquire Leader.lock (proving quiesce does NOT hold it)
                                worker_release.wait(5.0)
                                with self.lock:
                                    worker_finished.set()

                            self._workers.spawn(_worker, name="blocked-worker")
                            worker_started.wait(3.0)
                            if mode == "exception":
                                raise RuntimeError("boom during run")
                            return "stopped"

                    stop = threading.Event()
                    res_box = []
                    node_th = threading.Thread(
                        target=lambda: res_box.append(sb.run_node(
                            "n1", root=root, stop=stop,
                            leader_factory=lambda me, nodes, root, stop, transport, log: TestLeader(
                                me, nodes, root=root, stop=stop, transport=transport, log=log,
                                home=home, state_path=root / "server_state.json",
                                groups_store=root / "groups.json",
                                remote_state_path=root / "remote_state.json",
                                style_state_path=root / "group_style.json",
                                quiesce_timeout=(0.25 if mode == "noncooperative" else 5.0),
                            ),
                            relay_factory=lambda *a, **kw: type(
                                "FakeRelay", (),
                                {"serve": lambda self, s: s.wait() or True, "cancel_epoch": lambda self, ep: True, "cleanup_ok": True},
                            )(),
                            bus=lambda: ("down", None),
                            stop_own_bus=lambda log=None: True,
                            heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                        )),
                        daemon=True,
                    )
                    with patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                         patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                         patch.object(sb, "config_problem", return_value=""):
                        node_th.start()
                        self.assertTrue(worker_started.wait(5.0))
                        # Give run() a moment to enter quiesce()
                        time.sleep(0.08)
                        # Lifetime election lock MUST still be held while worker has not exited!
                        lk = sb.leader_lock(root)
                        lock_checked_while_blocked.append(lk.try_acquire())
                        if lock_checked_while_blocked[-1]:
                            lk.release()
                        self.assertFalse(lock_checked_while_blocked[-1], "leader.lock must stay held until worker joins")

                        if mode == "noncooperative":
                            node_th.join(timeout=5.0)
                            self.assertFalse(node_th.is_alive())
                            # Noncooperative timeout -> returns 1, does NOT retire leader.json, keeps leader.lock held
                            self.assertEqual(res_box, [1])
                            self.assertEqual(sr.read_leader_status(root)[0], "active")
                            self.assertFalse(leader_box[0].quiesce(), "repeated quiesce must preserve failure")
                            for tm in timers_box:
                                self.assertFalse(tm.is_alive(), "DM timers must still be cancelled and joined")
                            worker_release.set()
                        else:
                            worker_release.set()
                            self.assertTrue(worker_finished.wait(5.0), "worker must acquire Leader.lock and finish during quiesce")
                            stop.set()
                            node_th.join(timeout=5.0)
                            self.assertFalse(node_th.is_alive())
                            for tm in timers_box:
                                self.assertFalse(tm.is_alive(), "DM timers must be cancelled and joined during quiesce")
                            self.assertEqual(sr.read_leader_status(root)[0], "retired")
                            # Now lifetime lock must be cleanly released
                            lk2 = sb.leader_lock(root)
                            self.assertTrue(lk2.try_acquire())
                            lk2.release()

    def test_unified_quiesce_barrier_failures_keep_lock_held_against_independent_process_and_never_retire(self):
        """Inject failures into every component of the single shutdown barrier and verify:
        (1) remaining components are still cleaned up, (2) leader.json is NOT retired,
        (3) repeated quiesce() preserves failure, (4) run_node() returns 1, and
        (5) an independent subprocess CANNOT flock(<root>/leader.lock) while the old process holds it."""
        probe_flock_code = (
            "import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
            "try:\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "    sys.exit(0)\n"
            "except BlockingIOError:\n"
            "    sys.exit(10)\n"
            "finally:\n"
            "    os.close(fd)\n"
        )

        def independent_process_can_lock(lock_path: Path) -> bool:
            r = subprocess.run([sys.executable, "-c", probe_flock_code, str(lock_path)], capture_output=True, timeout=5.0)
            self.assertIn(r.returncode, (0, 10), (r.returncode, r.stdout, r.stderr))
            return r.returncode == 0

        scenarios = (
            "consumer_false",
            "consumer_exc",
            "dm_files_exc",
            "gm_style_exc",
            "backend_link_close_exc",
            "noncooperative_worker",
            "frontdesk_cleanup_false",
            "relay_cancel_false",
            "transport_cleanup_false",
            "bus_stop_false",
            "bus_stop_exc",
        )
        for scenario in scenarios:
            with self.subTest(failure=scenario):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    cleaned = []
                    held_locks = []
                    leader_box = []
                    worker_release = threading.Event()
                    real_leader_lock = sb.leader_lock

                    def tracking_leader_lock(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    class StubDmFiles:
                        def stop_and_join(self):
                            cleaned.append("dm_files")
                            if scenario == "dm_files_exc":
                                raise RuntimeError("dm_files stop boom")
                            return True

                    class StubDmQuotes:
                        def stop_and_join(self):
                            cleaned.append("dm_quotes")
                            return True

                    class StubStyle:
                        def stop_and_join(self):
                            cleaned.append("style")
                            if scenario == "gm_style_exc":
                                raise RuntimeError("style stop boom")
                            return True

                    class StubLink:
                        def __init__(self, name):
                            self.label = name

                        def close(self):
                            cleaned.append(f"link_close:{self.label}")
                            if scenario == "backend_link_close_exc":
                                raise OSError("link close failed")
                            return True

                        def join_pingers(self, timeout=None):
                            cleaned.append(f"pingers:{self.label}")
                            return True

                    class FakeRelay:
                        def __init__(self):
                            self.cleanup_ok = (scenario != "relay_cancel_false")

                        def serve(self, stop_ev):
                            stop_ev.wait()
                            return self.cleanup_ok

                        def cancel_epoch(self, ep):
                            cleaned.append("relay_cancel_epoch")
                            return scenario != "relay_cancel_false"

                    class ScenarioLeader(sb.Leader):
                        def _reap_consumer(self):
                            cleaned.append("consumer")
                            if scenario == "consumer_false":
                                return False
                            if scenario == "consumer_exc":
                                raise OSError("consumer reap boom")
                            return True

                        def run(self):
                            leader_box.append(self)
                            self.claim()
                            self.dm_files = StubDmFiles()
                            self.dm_quotes = StubDmQuotes()
                            # Build a real GroupManager + RemoteBackend so GroupManager/RemoteBackend
                            # internal error-continuation logic is also exercised end-to-end!
                            backend = rb.RemoteBackend(
                                {"h1": "h1"},
                                link_factory=lambda lb, target, on_ev, log: StubLink(lb),
                                state_path=root / "rs.json", log=lambda m: None,
                            )
                            adapter = type("Ad", (), {"remote": type("Rem", (), {"backend": backend})()})()
                            gm = groups.GroupManager(
                                adapter=adapter, store=root / "groups.json", log=lambda m: None, defer_load=True,
                            )
                            gm.style = StubStyle()
                            self.gm = gm
                            if scenario == "frontdesk_cleanup_false":
                                self.desk = type(
                                    "StubDesk", (),
                                    {
                                        "close": lambda self_d: True,
                                        "stop_and_join": lambda self_d, timeout=10.0: (cleaned.append("desk_stop") or False),
                                    },
                                )()
                            if scenario == "transport_cleanup_false":
                                self.transport.retry_unreaped = lambda: (cleaned.append("transport_retry") or False)
                            if scenario == "noncooperative_worker":
                                started = threading.Event()
                                self._workers.spawn(lambda: (started.set(), worker_release.wait(5.0)), name="stuck-w")
                                started.wait(3.0)
                            try:
                                return "stopped"
                            finally:
                                # Mirror real Leader.run(): finally calls the unified barrier BEFORE returning to run_node!
                                self.quiesce(stop_bus_fn=sb.stop_bus)

                    def fake_stop_bus(log=None):
                        cleaned.append("bus_stop")
                        if not leader_box:
                            return True  # initial startup cleanup before leader claims
                        if scenario == "bus_stop_false":
                            return False
                        if scenario == "bus_stop_exc":
                            raise RuntimeError("bus stop boom")
                        return True

                    stop = threading.Event()
                    try:
                        with patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "leader_lock", side_effect=tracking_leader_lock):
                            rc = sb.run_node(
                                "n1", root=root, stop=stop,
                                leader_factory=lambda me, nodes, root, stop, transport, log: ScenarioLeader(
                                    me, nodes, root=root, stop=stop, transport=transport, log=log,
                                    home=home, state_path=root / "server_state.json",
                                    groups_store=root / "groups.json",
                                    remote_state_path=root / "remote_state.json",
                                    style_state_path=root / "group_style.json",
                                    quiesce_timeout=0.15,
                                ),
                                relay_factory=lambda *a, **kw: FakeRelay(),
                                bus=lambda: ("down", None),
                                stop_own_bus=fake_stop_bus,
                                heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                            )
                        self.assertEqual(rc, 1, f"{scenario}: run_node must return 1 on cleanup failure")
                        # All sibling components MUST have been attempted despite any earlier failure
                        for expected_step in ("consumer", "dm_files", "dm_quotes", "style", "link_close:h1",
                                              "pingers:h1", "relay_cancel_epoch", "bus_stop"):
                            self.assertIn(expected_step, cleaned, f"{scenario}: missed {expected_step} in {cleaned}")
                        # leader.json MUST NOT be retired!
                        lst, _, _ = sr.read_leader_status(root)
                        self.assertEqual(lst, "active", f"{scenario}: failed quiesce must not retire leader.json")
                        # Repeated quiesce() MUST preserve failure!
                        self.assertFalse(leader_box[0].quiesce())
                        # Independent OS process MUST NOT be able to flock(<root>/leader.lock) while held!
                        self.assertFalse(
                            independent_process_can_lock(root / "leader.lock"),
                            f"{scenario}: independent successor process acquired leader.lock!",
                        )
                    finally:
                        worker_release.set()
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        # Once the old process releases/exits, an independent successor CAN acquire the lock
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))

    def test_non_reentrant_leader_lock_and_concurrent_launch_racing_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            home = tmp_p / "home"
            root.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            _make_owner_file(home)

            tr = sr.Transport(root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1")
            leader = sb.Leader(
                "n1", ["n1"], root=root, stop=threading.Event(), transport=tr,
                home=home, state_path=root / "server_state.json",
                groups_store=root / "groups.json",
                remote_state_path=root / "remote_state.json",
                style_state_path=root / "group_style.json",
            )
            # Non-reentrant Lock, NOT RLock
            self.assertIs(type(leader.lock), type(threading.Lock()))
            leader.claim()

            # Exercise accept + enqueue under non-reentrant Leader.lock without deadlock
            self.assertTrue(leader.accept("om_1"))
            self.assertFalse(leader.accept("om_1"))
            self.assertTrue(leader.enqueue({"message_id": "om_2", "text": "hi"}, "om_2"))

            # WorkerRegistry rejects launches after close
            leader._workers.close()
            self.assertIsNone(leader._workers.spawn(lambda: None, name="too-late"))
            self.assertTrue(leader.quiesce())

    def test_standby_promotes_after_pairing_and_refuses_unsafe_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            home = tmp_p / "home"
            root.mkdir(mode=0o700)
            home.mkdir(mode=0o700)

            tr1 = sr.Transport(root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, frontdesk_node="n1")
            tr2 = sr.Transport(root, "n2", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, frontdesk_node="n1")

            # Construct standby BEFORE pairing exists
            standby = sb.Leader(
                "n2", ["n1", "n2"], root=root, stop=threading.Event(), transport=tr2,
                home=home, state_path=root / "server_state.json",
                groups_store=root / "groups.json",
                remote_state_path=root / "remote_state.json",
                style_state_path=root / "group_style.json",
            )
            self.assertEqual(standby.owner, "")

            # First leader pairs and persists owner
            code, rec = sp.issue(now=1700000000)
            cfg = home / ".config" / "lark-bridge"
            cfg.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg, 0o700)
            sfx.secure_write_atomic(cfg / "server-pairing.json", json.dumps(rec).encode())
            desk = sp.Desk(home=home, clock=lambda: 1700000010)
            outcome, _, committed = desk.check_with_owner("ou_newowner", "oc_newchat", code)
            self.assertEqual(outcome, "paired")
            self.assertEqual(committed, "ou_newowner")

            # Standby promotes (re-reads owner securely during claim / promotion)
            standby_promoted = sb.Leader(
                "n2", ["n1", "n2"], root=root, stop=threading.Event(), transport=tr2,
                home=home, state_path=root / "server_state.json",
                groups_store=root / "groups.json",
                remote_state_path=root / "remote_state.json",
                style_state_path=root / "group_style.json",
            )
            self.assertEqual(standby_promoted.owner, "ou_newowner")
            self.assertEqual(config.USER_OPEN_ID, "ou_newowner")
            self.assertEqual(common.USER_OPEN_ID, "ou_newowner")
            standby_promoted.claim()
            standby_promoted.quiesce()

            # Unsafe existing owner files raise OwnerStateError and refuse pairing
            owner_file = cfg / "server-owner.json"
            for tag, corrupt_fn in [
                ("corrupt_json", lambda: _write_private(owner_file, b"{bad")),
                ("bad_mode_0644", lambda: _write_private(owner_file, b'{"version":1,"open_id":"ou_1","chat_id":"oc_1","paired_at":1}', 0o644)),
                ("empty_file", lambda: _write_private(owner_file, b"")),
                ("symlink", lambda: (owner_file.unlink(missing_ok=True), os.symlink(tmp_p / "x", owner_file))),
            ]:
                corrupt_fn()
                with self.assertRaises(sb.OwnerStateError, msg=tag):
                    sb.Leader("n2", ["n1", "n2"], root=root, stop=threading.Event(), transport=tr2, home=home)
                out_c, _, _ = desk.check_with_owner("ou_attacker", "oc_att", code)
                self.assertEqual(out_c, "security_error", tag)

    def test_remote_cleanup_confirmation_propagates_across_frontdesk_watch_oneshot_and_quiesce_with_flock(self):
        """Remote reap failure, relay_restarted, and missing-exit heartbeat failure must keep failure sticky
        across FsProcess, FrontDesk, HostLink, Transport, and Leader.quiesce() (refusing retirement and holding
        leader.lock against independent processes while continuing sibling cleanup), whereas normal non-zero
        business exit codes with confirmed cleanup must allow clean quiesce and retirement."""
        real_popen = subprocess.Popen
        real_kill_group = sr._kill_group

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = subprocess.run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        holder_script = (
            "import os, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "mode = sys.argv[2]\n"
            "line = sys.stdin.buffer.readline()\n"
            "if mode == 'frontdesk_normal_exit':\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            "    open(sys.argv[1], 'w').write(str(child.pid))\n"
            "    print('{\"type\":\"result\",\"session_id\":\"s1\",\"result\":\"ok\",\"is_error\":false}', flush=True)\n"
            "    sys.exit(0)\n"
            "elif mode == 'frontdesk':\n"
            "    print('{\"type\":\"result\",\"session_id\":\"s1\",\"result\":\"ok\",\"is_error\":false}', flush=True)\n"
            "elif mode == 'watch':\n"
            "    print('{\"ev\":\"hello\",\"version\":1}', flush=True)\n"
            "else:\n"
            "    print('{\"ev\":\"hello\",\"version\":1}', flush=True)\n"
            "time.sleep(60)\n"
        )

        # Subtests 1-4: genuine remote reap failure leaving live child on n2 (cancelled + normal-exit frontdesk, watch, one-shot)
        for scenario in (
            "remote_frontdesk_reap_failed",
            "remote_frontdesk_normal_exit_reap_failed",
            "remote_watch_reap_failed",
            "remote_oneshot_reap_failed",
        ):
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    wd = tmp_p / "wd"
                    for d in (root, home, wd):
                        d.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _make_owner_file(home)

                    child_pid_file = tmp_p / "remote_child.pid"
                    live_handles = []
                    child_mode = (
                        "frontdesk_normal_exit" if scenario == "remote_frontdesk_normal_exit_reap_failed"
                        else ("frontdesk" if "frontdesk" in scenario
                              else ("watch" if "watch" in scenario else "oneshot"))
                    )

                    def remote_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", holder_script, str(child_pid_file), child_mode], **kw)
                        live_handles.append((p, p.pid))
                        return p

                    def fail_reap_for_remote(proc, *, pgid=None, grace_s=sr.KILL_GRACE_S, log=None):
                        if any(p is proc for p, _ in live_handles):
                            return False  # genuinely do NOT kill the remote child!
                        return real_kill_group(proc, pgid=pgid, grace_s=grace_s, log=log)

                    remote_relay = sr.Relay(
                        root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                        frontdesk_node="n2", popen=remote_popen, poll_every=0.01, kill_grace_s=0.1,
                    )
                    sr.write_heartbeat(root, "n1", leader=True, bus="running")
                    sr.write_heartbeat(root, "n2", leader=False, bus="down")
                    stop_remote = threading.Event()
                    rth = threading.Thread(target=remote_relay.serve, args=(stop_remote,), daemon=True)

                    cleaned = []
                    held_locks = []
                    leader_box = []
                    observed_fp = []
                    orig_leader_lock = sb.leader_lock

                    def tracking_leader_lock(r):
                        lk = orig_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    class StubDmFiles:
                        def stop_and_join(self):
                            cleaned.append("dm_files")
                            return True

                    class StubLocalRelay:
                        def __init__(self):
                            self.cleanup_ok = True

                        def serve(self, s):
                            s.wait()
                            return True

                        def cancel_epoch(self, ep):
                            cleaned.append("local_relay_cancel")
                            return True

                    class ScenarioLeader(sb.Leader):
                        def run(self_l):
                            leader_box.append(self_l)
                            try:
                                self_l.claim()
                                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                                sr.write_heartbeat(root, "n2", leader=False, bus="down")
                                self_l.dm_files = StubDmFiles()
                                if scenario in ("remote_frontdesk_reap_failed", "remote_frontdesk_normal_exit_reap_failed"):
                                    base_sp = sfd.spawner(self_l.transport, "n2", root=root)

                                    def cap_sp(req):
                                        fp = base_sp(req)
                                        observed_fp.append(fp)
                                        return fp

                                    desk_state = {"frontdesk": {"session_id": None, "fresh_next": False}}
                                    self_l.desk = sfd.FrontDesk(desk_state, lambda: None, cap_sp, node="n2", log=lambda m: None)
                                    if scenario == "remote_frontdesk_normal_exit_reap_failed":
                                        # Normal exit (not cancelled): direct child exits 0 while descendant survives reap
                                        self_l.desk.run("remote normal exit task")
                                    else:
                                        t = threading.Thread(target=lambda: self_l.desk.run("remote task"), daemon=True)
                                        t.start()
                                        deadline = time.monotonic() + 5.0
                                        while not child_pid_file.exists() and time.monotonic() < deadline:
                                            time.sleep(0.01)
                                        self_l.desk.cancel()
                                        t.join(timeout=6.0)
                                elif scenario == "remote_watch_reap_failed":
                                    orig_pop = self_l.transport.popen

                                    def cap_pop(*a, **kw):
                                        fp = orig_pop(*a, **kw)
                                        observed_fp.append(fp)
                                        return fp

                                    hello_ev = threading.Event()
                                    link = remote.HostLink(
                                        "n2", "n2",
                                        lambda lb, ev: hello_ev.set() if ev.get("ev") == "hello" else None,
                                        lambda m: None, popen=cap_pop,
                                    )
                                    backend = rb.RemoteBackend(
                                        {"n2": "n2"}, owner="ou_test", send=lambda *a, **k: None,
                                        log=lambda m: None, link_factory=lambda *a, **k: link,
                                        state_path=root / "remote_state.json",
                                    )
                                    backend.start(self_l.stop)
                                    self.assertTrue(hello_ev.wait(5.0), "remote watch must emit hello")
                                    self_l.gm = type(
                                        "StubGM", (),
                                        {
                                            "adapter": type("A", (), {"remote": type("R", (), {"backend": backend})()})(),
                                            "stop_and_join": lambda _s: (cleaned.append("gm_stop"), backend.stop_and_join())[1],
                                            "save": lambda _s: None,
                                        },
                                    )()
                                else:
                                    # remote_oneshot_reap_failed
                                    orig_fs = sr.FsProcess

                                    class CapFs(orig_fs):
                                        def __init__(self_f, *a, **kw):
                                            super().__init__(*a, **kw)
                                            observed_fp.append(self_f)

                                    with patch.object(sr, "FsProcess", CapFs):
                                        try:
                                            self_l.transport.run(
                                                remote.command("n2"),
                                                input=b'{"op":"hello","mode":"probe","label":"n2"}\n',
                                                timeout=0.4,
                                            )
                                        except subprocess.TimeoutExpired:
                                            pass
                                    # Wait for remote relay to observe kill and write reap_failed exit
                                    if observed_fp:
                                        deadline = time.monotonic() + 5.0
                                        while not (observed_fp[0].dir / "exit").exists() and time.monotonic() < deadline:
                                            time.sleep(0.01)
                                return "stopped"
                            finally:
                                self_l.quiesce(stop_bus_fn=lambda log=None: True)

                    def fake_stop_bus(log=None):
                        if leader_box:
                            cleaned.append("bus_stop")
                        return True

                    try:
                        with patch.object(sr, "_kill_group", side_effect=fail_reap_for_remote), \
                             patch.object(sb, "leader_lock", side_effect=tracking_leader_lock), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(sfd, "RECORD", tmp_p / "b11.rec.json"), \
                             patch.object(sfd, "workdir", return_value=wd), \
                             patch.object(config, "FRONTDESK_NODE", "n2", create=True), \
                             patch.object(config, "SERVER_NODES", {"n1": "h1", "n2": "h2"}, create=True):
                            rth.start()
                            node_stop = threading.Event()
                            rc = sb.run_node(
                                "n1", root=root, stop=node_stop, log=lambda m: None,
                                leader_factory=lambda me, nodes, root, stop, transport, log: ScenarioLeader(
                                    me, nodes, root=root, stop=stop, transport=sr.Transport(
                                        root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                                        frontdesk_node="n2", poll_every=0.01,
                                    ), log=log, home=home, state_path=root / "server_state.json",
                                    groups_store=root / "groups.json",
                                    remote_state_path=root / "remote_state.json",
                                    style_state_path=root / "group_style.json",
                                    quiesce_timeout=2.0,
                                ),
                                relay_factory=lambda *a, **kw: StubLocalRelay(),
                                bus=lambda: ("down", None),
                                stop_own_bus=fake_stop_bus,
                                heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                            )
                        self.assertEqual(rc, 1, f"{scenario}: run_node must fail with rc=1 on remote reap_failed")
                        self.assertEqual(len(observed_fp), 1)
                        fp = observed_fp[0]
                        self.assertTrue(fp.dir.exists(), f"{scenario}: unconfirmed conn dir must NOT be deleted")
                        ex = json.loads((fp.dir / "exit").read_text())
                        self.assertEqual(ex["rc"], 255)
                        self.assertEqual(ex["why"], "reap_failed")
                        self.assertIs(ex["cleaned"], False)
                        self.assertFalse(fp.cleanup_confirmed)
                        self.assertFalse(fp.cleanup_ok)
                        self.assertFalse(remote_relay.cleanup_ok)
                        self.assertTrue(child_pid_file.exists())
                        self.assertTrue(_proc_alive(int(child_pid_file.read_text().strip())), "remote child must still be alive")
                        for expected_step in ("dm_files", "local_relay_cancel", "bus_stop"):
                            self.assertIn(expected_step, cleaned, f"{scenario}: sibling cleanup {expected_step} must run")
                        lst, _, _ = sr.read_leader_status(root)
                        self.assertEqual(lst, "active", f"{scenario}: leader.json must remain active")
                        self.assertFalse(leader_box[0].quiesce(), f"{scenario}: repeated quiesce must remain False")
                        self.assertFalse(
                            independent_process_can_lock(root / "leader.lock"),
                            f"{scenario}: independent process must NOT acquire held leader.lock",
                        )
                    finally:
                        stop_remote.set()
                        rth.join(timeout=5.0)
                        for p, g in live_handles:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass

        # Subtest 4: missing-exit remote heartbeat failure AND relay_restarted must stay unconfirmed & fail quiesce
        with self.subTest("remote_heartbeat_failure_and_relay_restarted"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                root = tmp_p / "shared"
                home = tmp_p / "home"
                wd = tmp_p / "wd"
                for d in (root, home, wd):
                    d.mkdir(mode=0o700, parents=True, exist_ok=True)
                _make_owner_file(home)

                now = [2000.0]
                for hb_n, hb_lead, hb_bus in (("n1", True, "running"), ("n2", False, "down")):
                    hb_dir = sr.private_dir(sr.node_dir(root, hb_n))
                    sfx.secure_write_atomic(
                        hb_dir / "heartbeat.json",
                        json.dumps({"node": hb_n, "pid": os.getpid(), "at": now[0], "leader": hb_lead, "bus": hb_bus}).encode(),
                        mode=0o600, check_parent_private=False,
                    )

                held_locks = []
                leader_box = []
                orig_leader_lock = sb.leader_lock

                def track_lock(r):
                    lk = orig_leader_lock(r)
                    held_locks.append(lk)
                    return lk

                fp_box = []

                class HeartbeatFailLeader(sb.Leader):
                    def run(self_l):
                        leader_box.append(self_l)
                        try:
                            self_l.claim()
                            # Create remote frontdesk connection claimed by n2, then n2 stops beating heartbeat with NO exit
                            fp = sr.FsProcess(
                                root, "n2", poll_every=0.01, clock=lambda: now[0], sleep=time.sleep,
                                spec={"version": 1, "kind": "frontdesk"}, epoch=self_l.epoch, owner_node="n1",
                                on_unconfirmed=self_l.transport._record_unconfirmed_remote,
                                on_confirmed=self_l.transport._clear_confirmed_remote,
                            )
                            self_l.transport._track_remote_proc(fp)
                            sr.write_atomic(fp.dir / "claimed", json.dumps({"pid": 999999, "at": now[0]}).encode())
                            fp_box.append(fp)

                            def spawn_hb(req):
                                # Advance clock past STALE while FrontDesk runs so FsProcess._fail() fires locally
                                now[0] += sr.STALE + 10.0
                                return fp

                            desk_state = {"frontdesk": {"session_id": None, "fresh_next": False}}
                            self_l.desk = sfd.FrontDesk(desk_state, lambda: None, spawn_hb, node="n2", log=lambda m: None)
                            self_l.desk.run("hb fail turn")
                            return "stopped"
                        finally:
                            self_l.quiesce(stop_bus_fn=lambda log=None: True)

                class StubLocalRelay2:
                    cleanup_ok = True

                    def serve(self, s):
                        s.wait()
                        return True

                    def cancel_epoch(self, ep):
                        return True

                try:
                    with patch.object(sb, "leader_lock", side_effect=track_lock), \
                         patch.object(sb, "config_problem", return_value=""), \
                         patch.object(sb, "ensure_profile", return_value=""), \
                         patch.object(sfd, "RECORD", tmp_p / "b11_hb.rec.json"), \
                         patch.object(sfd, "workdir", return_value=wd), \
                         patch.object(config, "SERVER_NODES", {"n1": "h1", "n2": "h2"}, create=True):
                        rc = sb.run_node(
                            "n1", root=root, stop=threading.Event(), log=lambda m: None,
                            leader_factory=lambda me, nodes, root, stop, transport, log: HeartbeatFailLeader(
                                me, nodes, root=root, stop=stop, transport=sr.Transport(
                                    root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                                    frontdesk_node="n2", poll_every=0.01, clock=lambda: now[0],
                                ), log=log, home=home, state_path=root / "server_state.json",
                                groups_store=root / "groups.json",
                                remote_state_path=root / "remote_state.json",
                                style_state_path=root / "group_style.json",
                                quiesce_timeout=1.5,
                            ),
                            relay_factory=lambda *a, **kw: StubLocalRelay2(),
                            bus=lambda: ("down", None),
                            stop_own_bus=lambda log=None: True,
                            heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                        )
                    self.assertEqual(rc, 1)
                    fp = fp_box[0]
                    self.assertEqual(fp.returncode, 255)
                    self.assertTrue(fp.local_failed)
                    self.assertFalse(fp.cleanup_confirmed)
                    self.assertTrue(fp.dir.exists(), "heartbeat-failed conn dir must not be deleted")
                    # Even if remote conn dir later becomes missing/unreachable, never infer success
                    shutil.rmtree(fp.dir)
                    self.assertFalse(fp.refresh_cleanup_status())
                    self.assertFalse(leader_box[0].desk.stop_and_join(timeout=1.0))
                    self.assertFalse(leader_box[0].quiesce())
                    lst, _, _ = sr.read_leader_status(root)
                    self.assertEqual(lst, "active")
                    self.assertFalse(independent_process_can_lock(root / "leader.lock"))

                    # Also verify relay_restarted writes cleaned: False and fails cleanup_ok
                    fp_rr = sr.FsProcess(root, "n2", poll_every=0.01, spec={"version": 1, "kind": "agent"}, owner_node="n1")
                    sr.write_atomic(fp_rr.dir / "claimed", json.dumps({"pid": 1, "at": time.time()}).encode())
                    rel_rr = sr.Relay(root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"}, poll_every=0.01)
                    rel_rr.scan()
                    ex_rr = json.loads((fp_rr.dir / "exit").read_text())
                    self.assertEqual(ex_rr["why"], "relay_restarted")
                    self.assertIs(ex_rr["cleaned"], False)
                    self.assertEqual(fp_rr.poll(), 255)
                    self.assertFalse(fp_rr.cleanup_confirmed)
                    self.assertFalse(fp_rr.cleanup_ok)
                    self.assertFalse(fp_rr.cleanup())
                    self.assertTrue(fp_rr.dir.exists())
                finally:
                    for lk in held_locks:
                        try:
                            lk.release()
                        except Exception:
                            pass

        # Subtest 5: normal non-zero business exit (rc=2 and rc=255) WITH confirmed cleanup allows clean retirement
        for biz_rc in (2, 255):
            with self.subTest(normal_nonzero_business_rc=biz_rc):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    wd = tmp_p / "wd"
                    for d in (root, home, wd):
                        d.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _make_owner_file(home)

                    biz_exit_code = f"import sys; sys.stdin.buffer.readline(); print('biz err', file=sys.stderr, flush=True); sys.exit({biz_rc})"
                    remote_relay = sr.Relay(
                        root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                        frontdesk_node="n2",
                        popen=lambda argv, **kw: real_popen([sys.executable, "-c", biz_exit_code], **kw),
                        poll_every=0.01, kill_grace_s=0.1,
                    )
                    sr.write_heartbeat(root, "n1", leader=True, bus="running")
                    sr.write_heartbeat(root, "n2", leader=False, bus="down")
                    stop_remote = threading.Event()
                    rth = threading.Thread(target=remote_relay.serve, args=(stop_remote,), daemon=True)
                    rth.start()
                    leader_box = []
                    node_stop = threading.Event()

                    class CleanNonZeroLeader(sb.Leader):
                        def run(self_l):
                            leader_box.append(self_l)
                            try:
                                self_l.claim()
                                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                                sr.write_heartbeat(root, "n2", leader=False, bus="down")
                                res = self_l.transport.run(
                                    remote.command("n2"),
                                    input=b'{"op":"hello","mode":"probe","label":"n2"}\n',
                                    timeout=5.0,
                                )
                                self.assertEqual(res.returncode, biz_rc)
                                sp_fn = sfd.spawner(self_l.transport, "n2", root=root)
                                desk_state = {"frontdesk": {"session_id": None, "fresh_next": False}}
                                self_l.desk = sfd.FrontDesk(desk_state, lambda: None, sp_fn, node="n2", log=lambda m: None)
                                self_l.desk.run("nonzero business turn")
                                node_stop.set()
                                return "stopped"
                            finally:
                                self_l.quiesce(stop_bus_fn=lambda log=None: True)

                    class StubLocalRelay3:
                        cleanup_ok = True

                        def serve(self, s):
                            s.wait()
                            return True

                        def cancel_epoch(self, ep):
                            return True

                    try:
                        with patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(sfd, "RECORD", tmp_p / "b11_ok.rec.json"), \
                             patch.object(sfd, "workdir", return_value=wd), \
                             patch.object(config, "FRONTDESK_NODE", "n2", create=True), \
                             patch.object(config, "SERVER_NODES", {"n1": "h1", "n2": "h2"}, create=True):
                            rc = sb.run_node(
                                "n1", root=root, stop=node_stop, log=lambda m: None,
                                leader_factory=lambda me, nodes, root, stop, transport, log: CleanNonZeroLeader(
                                    me, nodes, root=root, stop=stop, transport=sr.Transport(
                                        root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                                        frontdesk_node="n2", poll_every=0.01,
                                    ), log=log, home=home, state_path=root / "server_state.json",
                                    groups_store=root / "groups.json",
                                    remote_state_path=root / "remote_state.json",
                                    style_state_path=root / "group_style.json",
                                    quiesce_timeout=3.0,
                                ),
                                relay_factory=lambda *a, **kw: StubLocalRelay3(),
                                bus=lambda: ("down", None),
                                stop_own_bus=lambda log=None: True,
                                heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                            )
                        self.assertEqual(rc, 0, f"business rc={biz_rc} with confirmed cleanup must quiesce cleanly")
                        self.assertTrue(leader_box[0].desk.stop_and_join(timeout=2.0))
                        self.assertTrue(leader_box[0].transport.cleanup_ok)
                        self.assertTrue(leader_box[0].quiesce())
                        lst, _, _ = sr.read_leader_status(root)
                        self.assertEqual(lst, "retired")
                        self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                    finally:
                        stop_remote.set()
                        rth.join(timeout=5.0)

    def test_leader_quiesce_never_blocks_on_stalled_deferred_launch_and_enforces_timeout_with_flock(self):
        """Leader.quiesce() signal phase (link.close) must never block on a stalled deferred local_popen():
        it must immediately revoke the pending launch token, run all sibling cleanup, return False on
        timeout while keeping leader.json active and lifetime leader.lock held against independent processes,
        and prevent any late-returning child from receiving hello; healthy release must retire cleanly."""
        real_popen = subprocess.Popen
        real_kill_group = sr._kill_group

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = subprocess.run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        record_child_script = (
            "import os, sys, time\n"
            "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "data = sys.stdin.buffer.read()\n"
            "if data:\n"
            "    open(sys.argv[2], 'wb').write(data)\n"
            "time.sleep(60)\n"
        )

        for mode in ("stalled_past_timeout", "released_within_timeout"):
            with self.subTest(quiesce_launch_mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    child_pid_file = tmp_p / "child.pid"
                    child_in_file = tmp_p / "child_stdin.bin"
                    in_local_popen = threading.Event()
                    release_local_popen = threading.Event()
                    spawned_procs = []

                    def gated_local_popen(argv, **kw):
                        in_local_popen.set()
                        release_local_popen.wait(10.0)
                        p = real_popen(
                            [sys.executable, "-c", record_child_script, str(child_pid_file), str(child_in_file)],
                            **kw,
                        )
                        spawned_procs.append((p, p.pid))
                        return p

                    cleaned = []
                    held_locks = []
                    leader_box = []
                    orig_leader_lock = sb.leader_lock

                    def track_lk(r):
                        lk = orig_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    class StubDmFiles:
                        def stop_and_join(self):
                            cleaned.append("dm_files")
                            return True

                    class RealObservedRelay(sr.Relay):
                        def cancel_epoch(self, ep, timeout=None):
                            cleaned.append("relay_cancel")
                            return super().cancel_epoch(ep, timeout=timeout)

                    node_stop = threading.Event()

                    class LaunchStallLeader(sb.Leader):
                        def run(self_l):
                            leader_box.append(self_l)
                            try:
                                self_l.claim()
                                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                                self_l.dm_files = StubDmFiles()
                                link = remote.HostLink(
                                    "n1", "n1", lambda lb, ev: None, lambda m: None, popen=self_l.transport.popen,
                                )
                                backend = rb.RemoteBackend(
                                    {"n1": "n1"}, owner="ou_test", send=lambda *a, **k: None,
                                    log=lambda m: None, link_factory=lambda *a, **k: link,
                                    state_path=root / "remote_state.json",
                                )
                                self_l._test_link = link
                                self_l._test_backend = backend
                                self_l.gm = type(
                                    "StubGM", (),
                                    {
                                        "adapter": type(
                                            "A", (),
                                            {
                                                "remote": type("R", (), {"backend": backend})(),
                                                "list_agents": lambda _s: [],
                                            },
                                        )(),
                                        "groups": {},
                                        "stop_and_join": lambda _s, timeout=10.0: (
                                            cleaned.append("gm_stop"),
                                            backend.stop_and_join(timeout=timeout),
                                        )[1],
                                        "save": lambda _s: None,
                                    },
                                )()
                                backend.start(self_l.stop)
                                self.assertTrue(in_local_popen.wait(5.0), "HostLink must reach deferred local_popen")
                                if mode == "released_within_timeout":
                                    # Wait until quiesce() signal phase has closed the link before releasing local_popen
                                    def _release_once_closed():
                                        dl = time.monotonic() + 3.0
                                        while not link._closed and time.monotonic() < dl:
                                            time.sleep(0.005)
                                        release_local_popen.set()
                                    threading.Thread(target=_release_once_closed, daemon=True).start()
                                shutdown_t0[0] = time.monotonic()
                                node_stop.set()
                                return "stopped"
                            finally:
                                self_l.quiesce(stop_bus_fn=lambda log=None: True)

                    def fake_bus_stop(log=None):
                        if leader_box:
                            cleaned.append("bus_stop")
                        return True

                    q_timeout = 0.08 if mode == "stalled_past_timeout" else 3.0
                    shutdown_t0 = [None]
                    try:
                        with patch.object(sb, "leader_lock", side_effect=track_lk), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(config, "SERVER_NODES", {"n1": "h1"}, create=True):
                            t0 = time.monotonic()
                            rc = sb.run_node(
                                "n1", root=root, stop=node_stop, log=lambda m: None,
                                leader_factory=lambda me, nodes, root, stop, transport, log: LaunchStallLeader(
                                    me, nodes, root=root, stop=stop, transport=sr.Transport(
                                        root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                        local_popen=gated_local_popen, poll_every=0.01, kill_grace_s=0.1,
                                    ), log=log, home=home, state_path=root / "server_state.json",
                                    groups_store=root / "groups.json",
                                    remote_state_path=root / "remote_state.json",
                                    style_state_path=root / "group_style.json",
                                    quiesce_timeout=q_timeout,
                                ),
                                relay_factory=lambda r, me, log=None: RealObservedRelay(
                                    r, me, nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                    poll_every=0.01, kill_grace_s=0.1, log=log,
                                ),
                                bus=lambda: ("down", None),
                                stop_own_bus=fake_bus_stop,
                                heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                            )
                            elapsed = time.monotonic() - (shutdown_t0[0] if shutdown_t0[0] is not None else t0)
                        ldr = leader_box[0]
                        self.assertTrue(ldr._test_link._closed)
                        for step in ("dm_files", "gm_stop", "relay_cancel", "bus_stop"):
                            self.assertIn(step, cleaned, f"{mode}: sibling cleanup missed {step}")
                        if mode == "stalled_past_timeout":
                            self.assertLess(elapsed, 1.5, "quiesce must not block indefinitely on stalled local_popen")
                            self.assertEqual(rc, 1)
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "active", "stalled launch timeout must keep leader.json active")
                            self.assertFalse(ldr.quiesce())
                            self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                            # Now let the stalled launcher return: it must NOT deliver hello and MUST reap the child!
                            release_local_popen.set()
                            for t in list(ldr._test_backend._threads):
                                t.join(timeout=5.0)
                                self.assertFalse(t.is_alive())
                            self.assertFalse(child_in_file.exists(), "late-returning cancelled child must receive zero input")
                            if spawned_procs:
                                self.assertFalse(_proc_alive(spawned_procs[0][1]))
                        else:
                            self.assertEqual(rc, 0)
                            self.assertTrue(ldr.quiesce())
                            self.assertTrue(ldr._test_link.cleanup_ok)
                            self.assertTrue(ldr.transport.cleanup_ok)
                            self.assertFalse(child_in_file.exists(), "cancelled child must receive zero hello/input")
                            if spawned_procs:
                                self.assertFalse(_proc_alive(spawned_procs[0][1]))
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "retired")
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                    finally:
                        release_local_popen.set()
                        if leader_box and getattr(leader_box[0], "_test_backend", None) is not None:
                            for t in list(leader_box[0]._test_backend._threads):
                                if t.ident is not None:
                                    t.join(timeout=5.0)
                        for p, g in spawned_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass

    def test_real_relay_quiesce_single_deadline_stalled_popen_cleaning_worker_and_multi_sibling_with_flock(self):
        """Real Relay + real Leader + real run_node() + real child processes:
        - Stalled Relay.popen() (normal stop AND exceptional Leader.run exit): bounded failure, remaining
          sibling & bus cleanup executed, leader.json stays active, live worker/token retained, no cleaned=True
          exit published early, independent process flock blocked, late return delivers 0 bytes & reaps child.
        - Worker actively cleaning a SIGTERM-ignoring child: barrier fails within budget without blocking on
          kill_grace_s while the owning worker continues TERM -> grace -> KILL asynchronously.
        - Multiple stalled siblings share ONE monotonic deadline (~1x budget, not N * budget).
        - Healthy path releasing within budget: 0 bytes to cancelled child, rc=0, retired, independent flock OK."""
        real_popen = subprocess.Popen
        real_kill_group = sr._kill_group
        real_leader_lock = sb.leader_lock

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = subprocess.run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        for scenario in (
            "stalled_popen_normal_stop",
            "stalled_popen_exceptional_exit",
            "worker_actively_cleaning_term_ignoring_child",
            "multi_sibling_single_deadline",
            "healthy_release_within_budget",
        ):
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    child_in_file = tmp_p / "child_stdin.bin"
                    ready_file = tmp_p / "child_ready.txt"
                    popen_entered = threading.Event()
                    popen_release = threading.Event()
                    sibling_release = threading.Event()
                    leader_claimed = threading.Event()
                    crash_trigger = threading.Event()
                    cleaned = []
                    held_locks = []
                    leader_box = []
                    relay_box = []
                    spawned_procs = []

                    if scenario == "worker_actively_cleaning_term_ignoring_child":
                        child_code = (
                            "import os, signal, sys, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(ready_file)!r}, 'w').write(str(os.getpid())); "
                            "time.sleep(60)"
                        )
                    else:
                        child_code = (
                            "import sys, time; "
                            "data = sys.stdin.buffer.read(64); "
                            f"data and open({str(child_in_file)!r}, 'wb').write(data); "
                            "time.sleep(60)"
                        )

                    def tracked_relay_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", child_code], **kw)
                        spawned_procs.append((p, p.pid))
                        if scenario != "worker_actively_cleaning_term_ignoring_child":
                            popen_entered.set()
                            popen_release.wait(10.0)
                        return p

                    def tracking_leader_lock(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    class StubTimerBox:
                        def __init__(self, tag):
                            self.tag = tag

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append(self.tag)
                            return True

                    class StubStyle:
                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("style")
                            return True

                    class BlockingDesk:
                        def __init__(self):
                            self._idle_ev = threading.Event()

                        def close(self):
                            cleaned.append("desk_close")
                            return True

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("desk_stop")
                            return self._idle_ev.wait(timeout=max(0.0, float(timeout)))

                    q_timeout = (
                        3.0 if scenario == "healthy_release_within_budget"
                        else (0.12 if scenario == "multi_sibling_single_deadline" else 0.05)
                    )
                    kill_grace = 0.6 if scenario == "worker_actively_cleaning_term_ignoring_child" else 0.1

                    def make_relay(r, me, log=None):
                        rel = sr.Relay(
                            r, me,
                            nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                            popen=tracked_relay_popen, poll_every=0.01, kill_grace_s=kill_grace,
                            log=log,
                        )
                        relay_box.append(rel)
                        return rel

                    class RealRelayLeader(sb.Leader):
                        def run(self):
                            leader_box.append(self)
                            self.claim()
                            self.dm_files = StubTimerBox("dm_files")
                            self.dm_quotes = StubTimerBox("dm_quotes")
                            if scenario == "multi_sibling_single_deadline":
                                gm = groups.GroupManager(
                                    adapter=type("Ad", (), {"remote": None})(),
                                    store=root / "groups.json", log=lambda m: None, defer_load=True,
                                )
                                gm.style = StubStyle()
                                started_evs = []
                                for idx in range(2):
                                    ev = threading.Event()
                                    started_evs.append(ev)
                                    t = threading.Thread(
                                        target=lambda e=ev: (e.set(), sibling_release.wait(10.0)),
                                        daemon=True, name=f"gm-bg-{idx}",
                                    )
                                    t.start()
                                    gm._bg_threads.append(t)
                                for ev in started_evs:
                                    ev.wait(3.0)
                                self.gm = gm
                                w_ev = threading.Event()
                                self._workers.spawn(
                                    lambda: (w_ev.set(), sibling_release.wait(10.0)),
                                    name="stuck-leader-w",
                                )
                                w_ev.wait(3.0)
                                self.desk = BlockingDesk()
                            leader_claimed.set()
                            try:
                                if scenario == "stalled_popen_exceptional_exit":
                                    crash_trigger.wait(10.0)
                                    raise RuntimeError("injected leader crash")
                                self.stop.wait(10.0)
                                return "stopped"
                            finally:
                                self.quiesce(stop_bus_fn=sb.stop_bus)

                    def fake_stop_bus(log=None):
                        if leader_box:
                            cleaned.append("bus_stop")
                        return True

                    stop = threading.Event()
                    node_rc_box = []
                    node_thread = None
                    fp = None
                    try:
                        with patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "leader_lock", side_effect=tracking_leader_lock):
                            def _run_n():
                                node_rc_box.append(sb.run_node(
                                    "n1", root=root, stop=stop,
                                    leader_factory=lambda me, nodes, r, stop, transport, log: RealRelayLeader(
                                        me, nodes, root=r, stop=stop, transport=transport, log=log,
                                        home=home, state_path=root / "server_state.json",
                                        groups_store=root / "groups.json",
                                        remote_state_path=root / "remote_state.json",
                                        style_state_path=root / "group_style.json",
                                        quiesce_timeout=q_timeout,
                                    ),
                                    relay_factory=make_relay,
                                    bus=lambda: ("down", None),
                                    stop_own_bus=fake_stop_bus,
                                    heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                                ))

                            node_thread = threading.Thread(target=_run_n, daemon=True)
                            node_thread.start()
                            self.assertTrue(leader_claimed.wait(5.0), f"{scenario}: leader must claim")
                            ldr = leader_box[0]
                            rel = relay_box[0]
                            sr.write_heartbeat(root, "n1", leader=True, bus="running")

                            # Submit a real connection targeting n1's real Relay under this leader's epoch
                            fp = sr.FsProcess(
                                root, "n1", poll_every=0.01, claim_wait=2.0,
                                epoch=ldr.epoch, owner_node="n1",
                                spec={"version": sr.SPEC_VERSION, "kind": "agent"},
                            )
                            fp.stdin.write(json.dumps({"op": "hello", "mode": "watch", "label": "n1"}).encode() + b"\n")
                            fp.stdin.flush()
                            conn_entry = fp.dir.name

                            if scenario == "worker_actively_cleaning_term_ignoring_child":
                                deadline_r = time.monotonic() + 5.0
                                while time.monotonic() < deadline_r:
                                    with rel.lock:
                                        published = conn_entry in rel._procs
                                    if ready_file.exists() and published:
                                        break
                                    time.sleep(0.01)
                                self.assertTrue(ready_file.exists(), "SIGTERM-ignoring child must start")
                                with rel.lock:
                                    self.assertIn(conn_entry, rel._procs)
                            else:
                                self.assertTrue(popen_entered.wait(5.0), f"{scenario}: Relay.popen must be reached")

                            with rel.lock:
                                worker_th = rel._workers.get(conn_entry)
                            self.assertIsNotNone(worker_th)
                            self.assertTrue(worker_th.is_alive())

                            if scenario == "healthy_release_within_budget":
                                def _release_after_epoch_close():
                                    t_end = time.monotonic() + 5.0
                                    while time.monotonic() < t_end:
                                        with rel.lock:
                                            closed_ep = ldr.epoch in rel._closed_epochs
                                        if closed_ep:
                                            popen_release.set()
                                            return
                                        time.sleep(0.005)
                                threading.Thread(target=_release_after_epoch_close, daemon=True).start()

                            t0 = time.monotonic()
                            if scenario == "stalled_popen_exceptional_exit":
                                crash_trigger.set()
                            else:
                                stop.set()

                            node_thread.join(timeout=5.0)
                            elapsed = time.monotonic() - t0
                            self.assertFalse(node_thread.is_alive(), f"{scenario}: run_node hung past deadline")
                            self.assertEqual(len(node_rc_box), 1)
                            rc = node_rc_box[0]

                            if scenario == "healthy_release_within_budget":
                                self.assertEqual(rc, 0)
                                self.assertIn("dm_files", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertTrue(ldr.quiesce())
                                self.assertTrue(rel.cleanup_ok)
                                self.assertTrue(ldr.transport.cleanup_ok)
                                worker_th.join(timeout=3.0)
                                self.assertFalse(worker_th.is_alive())
                                self.assertFalse(child_in_file.exists(), "cancelled child must receive 0 bytes")
                                self.assertFalse(_proc_alive(spawned_procs[0][1]))
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "retired")
                                self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                            else:
                                self.assertEqual(rc, 1, f"{scenario}: run_node must return 1 on shutdown timeout")
                                if scenario == "worker_actively_cleaning_term_ignoring_child":
                                    self.assertLess(
                                        elapsed, 0.45,
                                        f"{scenario}: barrier blocked on kill_grace_s={kill_grace} ({elapsed:.3f}s)",
                                    )
                                elif scenario == "multi_sibling_single_deadline":
                                    self.assertLess(
                                        elapsed, 0.48,
                                        f"{scenario}: siblings did not share one 0.12s deadline ({elapsed:.3f}s)",
                                    )
                                    for step_tag in ("dm_files", "dm_quotes", "style", "desk_close", "desk_stop", "bus_stop"):
                                        self.assertIn(step_tag, cleaned, f"missed {step_tag} in {cleaned}")
                                else:
                                    self.assertLess(elapsed, 1.0, f"{scenario}: bounded failure took {elapsed:.3f}s")
                                self.assertIn("dm_files", cleaned)
                                self.assertIn("dm_quotes", cleaned)
                                self.assertIn("bus_stop", cleaned, f"{scenario}: bus_stop must run after Relay timeout")
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "active", f"{scenario}: leader must stay active on timeout")
                                self.assertFalse(ldr.quiesce(), f"{scenario}: repeated quiesce must remain False")
                                self.assertFalse(rel.cleanup_ok, f"{scenario}: relay.cleanup_ok must be False")
                                with rel.lock:
                                    self.assertIn(conn_entry, rel._workers, "live worker must remain registered")
                                    self.assertIn(conn_entry, rel._conn_tokens, "live token must remain registered")
                                if scenario != "worker_actively_cleaning_term_ignoring_child":
                                    self.assertFalse(
                                        (fp.dir / "exit").exists(),
                                        f"{scenario}: must not publish exit/cleaned=True while child is alive",
                                    )
                                self.assertFalse(
                                    independent_process_can_lock(root / "leader.lock"),
                                    f"{scenario}: leader.lock must stay held until process exit",
                                )

                                # Release barriers / let owning worker complete async cleanup and verify 0 bytes + reaping
                                if scenario == "multi_sibling_single_deadline" and ldr.desk is not None:
                                    ldr.desk._idle_ev.set()
                                sibling_release.set()
                                popen_release.set()
                                worker_th.join(timeout=5.0)
                                self.assertFalse(worker_th.is_alive(), f"{scenario}: owning worker must finish cleanup")
                                self.assertFalse(_proc_alive(spawned_procs[0][1]), f"{scenario}: child PGID must be dead")
                                if scenario != "worker_actively_cleaning_term_ignoring_child":
                                    self.assertFalse(
                                        child_in_file.exists(),
                                        f"{scenario}: late-returning Relay child must receive 0 stdin bytes",
                                    )
                                # Sticky failure must remain False even after async worker cleanup finishes
                                self.assertFalse(rel.cleanup_ok)
                                self.assertFalse(ldr.quiesce())
                    finally:
                        crash_trigger.set()
                        stop.set()
                        sibling_release.set()
                        popen_release.set()
                        if leader_box and getattr(leader_box[0], "desk", None) is not None:
                            ev = getattr(leader_box[0].desk, "_idle_ev", None)
                            if ev is not None:
                                ev.set()
                        if node_thread is not None and node_thread.is_alive():
                            node_thread.join(timeout=5.0)
                        for p, g in spawned_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))

    def test_real_leader_run_consumer_cancellable_lifecycle_and_bounded_reap_with_flock(self):
        """Un-overridden Leader.run() + real run_node() + real Relay + real process-group consumer:
        - Normal stop with silent SIGTERM-ignoring consumer holding stdout open enters quiesce within budget.
        - Consumer closing stdout early while staying alive is interruptible during post-EOF wait.
        - Stop during consumer launch/publication keeps quiesce bounded and late consumer never routes events.
        - Exceptional Leader.run() exit with live SIGTERM-ignoring consumer PGID fails bounded & reaps async.
        - Direct Leader.quiesce() on real SIGTERM-ignoring consumer enforces budget while continuing sibling/bus cleanup.
        - Healthy obedient consumer within budget retires leader.json and releases leader.lock."""
        real_popen = subprocess.Popen
        real_kill_group = sr._kill_group
        real_leader_lock = sb.leader_lock

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = subprocess.run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        def wait_dead(pid: int, timeout: float = 4.0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                if not _proc_alive(pid):
                    return True
                time.sleep(0.02)
            return not _proc_alive(pid)

        for scenario in (
            "silent_term_ignoring_consumer_normal_stop",
            "stdout_eof_child_still_alive_normal_stop",
            "stop_during_consumer_launch_publication",
            "stop_during_consumer_launch_released_within_budget",
            "exceptional_exit_with_real_term_ignoring_consumer",
            "direct_leader_quiesce_bounded_real_consumer",
            "healthy_real_leader_run_consumer_within_budget",
        ):
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    child_pid_file = tmp_p / "consumer.pid"
                    eof_done_file = tmp_p / "eof_done.txt"
                    popen_entered = threading.Event()
                    popen_release = threading.Event()
                    first_event_routed = threading.Event()
                    routed_events = []
                    cleaned = []
                    held_locks = []
                    leader_box = []
                    spawned_procs = []

                    def track_lk(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    if scenario == "direct_leader_quiesce_bounded_real_consumer":
                        term_ign_code = (
                            "import os, signal, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "time.sleep(60)"
                        )
                        cproc = real_popen(
                            [sys.executable, "-c", term_ign_code],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True,
                        )
                        spawned_procs.append((cproc, cproc.pid))
                        try:
                            dl = time.monotonic() + 5.0
                            while time.monotonic() < dl and not child_pid_file.exists():
                                time.sleep(0.01)
                            self.assertTrue(child_pid_file.exists())
                            tr = sr.Transport(root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1")
                            ldr = sb.Leader(
                                "n1", ["n1"], root=root, stop=threading.Event(), transport=tr, log=lambda m: None,
                                home=home, state_path=root / "server_state.json",
                                groups_store=root / "groups.json",
                                remote_state_path=root / "remote_state.json",
                                style_state_path=root / "group_style.json",
                                quiesce_timeout=0.05,
                            )
                            ldr._consumer_kill_grace_s = 0.6
                            ldr.claim()
                            ldr.consumer = cproc
                            ldr.dm_files = type("Dm", (), {"stop_and_join": lambda _s, timeout=10.0: (cleaned.append("dm_files") or True)})()
                            t0 = time.monotonic()
                            q_ok = ldr.quiesce(stop_bus_fn=lambda log=None, timeout=None: (cleaned.append("bus_stop") or True))
                            elapsed = time.monotonic() - t0
                            self.assertFalse(q_ok, "direct quiesce must return False on consumer reap timeout")
                            self.assertLess(elapsed, 0.45, f"direct quiesce ignored budget ({elapsed:.3f}s)")
                            self.assertIn("dm_files", cleaned)
                            self.assertIn("bus_stop", cleaned)
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "active")
                            self.assertFalse(ldr.quiesce(), "repeated quiesce must remain False")
                            self.assertTrue(wait_dead(cproc.pid, timeout=3.0), "owning consumer reaper must SIGKILL child")
                            self.assertFalse(ldr.quiesce(), "late consumer completion must not flip quiesce to True")
                            lst2, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst2, "active")
                        finally:
                            for p, g in spawned_procs:
                                real_kill_group(p, pgid=g, grace_s=0.05)
                        continue

                    if scenario == "silent_term_ignoring_consumer_normal_stop":
                        consumer_code = (
                            "import json, os, signal, sys, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_c1', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'hi'}), flush=True); "
                            "time.sleep(60)"
                        )
                    elif scenario == "stdout_eof_child_still_alive_normal_stop":
                        consumer_code = (
                            "import json, os, signal, sys, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_eof1', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'hi'}), flush=True); "
                            "sys.stdout.flush(); os.close(1); "
                            f"open({str(eof_done_file)!r}, 'w').write('eof'); "
                            "time.sleep(60)"
                        )
                    elif scenario == "stop_during_consumer_launch_publication":
                        consumer_code = (
                            "import json, os, signal, sys, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_late', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'late'}), flush=True); "
                            "time.sleep(60)"
                        )
                    elif scenario == "stop_during_consumer_launch_released_within_budget":
                        consumer_code = (
                            "import json, os, sys, time; "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_late_ok', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'late_ok'}), flush=True); "
                            "time.sleep(60)"
                        )
                    elif scenario == "exceptional_exit_with_real_term_ignoring_consumer":
                        # Spawn a SIGTERM-ignoring grandchild in the same PGID, then direct child exits so
                        # un-overridden Leader.run() hits self.wait(backoff) which raises RuntimeError.
                        gc_code = (
                            "import os, signal, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "time.sleep(60)"
                        )
                        consumer_code = (
                            "import json, subprocess, sys, time; "
                            f"subprocess.Popen([sys.executable, '-c', {gc_code!r}], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                            "print(json.dumps({'message_id': 'om_exc1', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'hi'}), flush=True); "
                            "time.sleep(0.05)"
                        )
                    else:  # healthy_real_leader_run_consumer_within_budget
                        consumer_code = (
                            "import json, os, sys, time; "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_ok1', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'hi'}), flush=True); "
                            "time.sleep(60)"
                        )

                    def fake_consumer_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", consumer_code], **kw)
                        spawned_procs.append((p, p.pid))
                        if scenario in (
                            "stop_during_consumer_launch_publication",
                            "stop_during_consumer_launch_released_within_budget",
                        ):
                            popen_entered.set()
                            popen_release.wait(10.0)
                        return p

                    class StubGM:
                        def __init__(self):
                            self.groups = {}
                            self.adapter = type("Ad", (), {"remote": None, "list_agents": lambda _s: []})()

                        def load_snapshot(self, snap):
                            pass

                        def start(self, stop_ev):
                            pass

                        def save(self):
                            pass

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("gm_stop")
                            return True

                    class StubDesk:
                        def close(self):
                            return True

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("desk_stop")
                            return True

                    def fake_stop_bus(log=None, timeout=None):
                        if leader_box:
                            cleaned.append("bus_stop")
                        return True

                    q_timeout = 3.0 if scenario in (
                        "healthy_real_leader_run_consumer_within_budget",
                        "stop_during_consumer_launch_released_within_budget",
                    ) else 0.05
                    crash_once = [False]

                    def make_real_leader(me, nodes, r, stop, transport, log):
                        def custom_sleep(sec):
                            if scenario == "exceptional_exit_with_real_term_ignoring_consumer" and not crash_once[0]:
                                crash_once[0] = True
                                raise RuntimeError("injected leader crash after consumer")
                            return stop.wait(sec)

                        ldr = sb.Leader(
                            me, nodes, root=r, stop=stop, transport=transport, log=log,
                            popen=fake_consumer_popen,
                            build=lambda t, s, l, o=None, **bk: StubGM(),
                            quiet=lambda *a: (True, []),
                            sleep=custom_sleep,
                            frontdesk=lambda: StubDesk(),
                            home=home, state_path=root / "server_state.json",
                            groups_store=root / "groups.json",
                            remote_state_path=root / "remote_state.json",
                            style_state_path=root / "group_style.json",
                            quiesce_timeout=q_timeout,
                        )
                        ldr._consumer_kill_grace_s = 0.6
                        orig_route = ldr.route

                        def observing_route(ev):
                            routed_events.append(ev.get("message_id"))
                            first_event_routed.set()
                            return None

                        ldr.route = observing_route
                        leader_box.append(ldr)
                        return ldr

                    stop = threading.Event()
                    node_rc_box = []
                    node_thread = None
                    try:
                        with patch.object(sb, "HERE", tmp_p), \
                             patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(sb.Leader, "catch_up", lambda _s, since=None: None), \
                             patch.object(sb, "leader_lock", side_effect=track_lk):
                            def _run_node():
                                node_rc_box.append(sb.run_node(
                                    "n1", root=root, stop=stop, log=lambda m: None,
                                    leader_factory=make_real_leader,
                                    relay_factory=lambda r, me, log=None: sr.Relay(
                                        r, me, nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                        poll_every=0.01, kill_grace_s=0.1, log=log,
                                    ),
                                    bus=lambda: ("down", None),
                                    stop_own_bus=fake_stop_bus,
                                    heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                                ))

                            node_thread = threading.Thread(target=_run_node, daemon=True)
                            node_thread.start()

                            if scenario == "stop_during_consumer_launch_publication":
                                self.assertTrue(popen_entered.wait(5.0), "Leader.run must reach consumer popen")
                                dl_pid = time.monotonic() + 5.0
                                while time.monotonic() < dl_pid and not child_pid_file.exists():
                                    time.sleep(0.01)
                                self.assertTrue(child_pid_file.exists(), "real consumer child must have started")
                                child_pid = int(child_pid_file.read_text().strip())
                                self.assertTrue(_proc_alive(child_pid))
                                ldr = leader_box[0]
                                # Production stop entry ONLY: set external stop while popen_release is STILL UNSET
                                # (never call ldr.quiesce() from the test thread).
                                t0 = time.monotonic()
                                stop.set()
                                node_thread.join(timeout=5.0)
                                elapsed = time.monotonic() - t0
                                self.assertFalse(popen_release.is_set(), "barrier must still be held during assertions")
                                self.assertFalse(node_thread.is_alive(), "run_node must exit on external stop even while popen is stalled")
                                self.assertLess(elapsed, 0.45, f"normal stop during stalled popen exceeded budget ({elapsed:.3f}s)")
                                self.assertEqual(node_rc_box, [1])
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("desk_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertTrue(bool(ldr._consumer_launchers), "stalled launcher thread must stay tracked")
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "active")
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                                self.assertFalse(ldr.quiesce(), "repeated quiesce must remain False")
                                # Now release popen barrier: late consumer must NEVER route events and owning reaper kills PGID
                                popen_release.set()
                                dl_l = time.monotonic() + 5.0
                                while time.monotonic() < dl_l and (ldr._consumer_launchers or ldr._consumer_launching):
                                    time.sleep(0.01)
                                self.assertFalse(ldr._consumer_launchers, "launcher must finish cleanup after release")
                                self.assertEqual(routed_events, [], "late-returning consumer must not enter event loop")
                                self.assertTrue(wait_dead(child_pid, timeout=3.0), "owning reaper must SIGKILL late consumer PGID")
                                dl_r = time.monotonic() + 5.0
                                while time.monotonic() < dl_r and (ldr._consumer_handles or ldr._consumer_reapers.has_active()):
                                    time.sleep(0.01)
                                self.assertFalse(ldr._consumer_handles)
                                self.assertFalse(ldr._consumer_reapers.has_active())
                                self.assertFalse(ldr.quiesce(), "late completion must not flip quiesce to True")
                                lst2, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst2, "active")
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                            elif scenario == "stop_during_consumer_launch_released_within_budget":
                                self.assertTrue(popen_entered.wait(5.0), "Leader.run must reach consumer popen")
                                dl_pid = time.monotonic() + 5.0
                                while time.monotonic() < dl_pid and not child_pid_file.exists():
                                    time.sleep(0.01)
                                self.assertTrue(child_pid_file.exists())
                                child_pid = int(child_pid_file.read_text().strip())
                                ldr = leader_box[0]
                                rel_timer = threading.Timer(0.06, popen_release.set)
                                rel_timer.start()
                                try:
                                    stop.set()
                                    node_thread.join(timeout=5.0)
                                finally:
                                    rel_timer.cancel()
                                self.assertFalse(node_thread.is_alive())
                                self.assertEqual(node_rc_box, [0], "within-budget release of obedient launch must succeed")
                                self.assertEqual(routed_events, [], "cancelled launch must never route events")
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("desk_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertTrue(ldr.quiesce())
                                self.assertFalse(_proc_alive(child_pid))
                                self.assertFalse(ldr._consumer_launchers)
                                self.assertFalse(ldr._consumer_handles)
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "retired")
                                self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                            elif scenario == "exceptional_exit_with_real_term_ignoring_consumer":
                                # Wait for the leader crash to finish run_node within bounded time
                                dl = time.monotonic() + 5.0
                                while time.monotonic() < dl and not child_pid_file.exists():
                                    time.sleep(0.01)
                                self.assertTrue(child_pid_file.exists(), "grandchild must start")
                                gc_pid = int(child_pid_file.read_text().strip())
                                node_thread.join(timeout=5.0)
                                self.assertFalse(node_thread.is_alive())
                                self.assertEqual(node_rc_box, [1])
                                ldr = leader_box[0]
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "active")
                                self.assertFalse(ldr.quiesce())
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                                self.assertTrue(wait_dead(gc_pid, timeout=3.0), "owning reaper must SIGKILL consumer PGID")
                                self.assertFalse(ldr.quiesce())
                            else:
                                self.assertTrue(first_event_routed.wait(5.0), f"{scenario}: first event must be routed")
                                if scenario == "stdout_eof_child_still_alive_normal_stop":
                                    dl = time.monotonic() + 5.0
                                    while time.monotonic() < dl and not eof_done_file.exists():
                                        time.sleep(0.01)
                                    self.assertTrue(eof_done_file.exists())
                                    time.sleep(0.05)  # allow Leader.run to enter _wait_consumer_interruptible
                                ldr = leader_box[0]
                                child_pid = int(child_pid_file.read_text().strip())
                                self.assertTrue(_proc_alive(child_pid))

                                t0 = time.monotonic()
                                stop.set()
                                node_thread.join(timeout=5.0)
                                elapsed = time.monotonic() - t0
                                self.assertFalse(node_thread.is_alive(), f"{scenario}: run_node hung on real consumer")
                                self.assertEqual(len(node_rc_box), 1)

                                if scenario == "healthy_real_leader_run_consumer_within_budget":
                                    self.assertEqual(node_rc_box[0], 0)
                                    self.assertIn("gm_stop", cleaned)
                                    self.assertIn("bus_stop", cleaned)
                                    self.assertTrue(ldr.quiesce())
                                    self.assertFalse(_proc_alive(child_pid))
                                    lst, _, _ = sr.read_leader_status(root)
                                    self.assertEqual(lst, "retired")
                                    self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                                else:
                                    self.assertEqual(node_rc_box[0], 1)
                                    self.assertLess(elapsed, 0.45, f"{scenario}: shutdown exceeded budget ({elapsed:.3f}s)")
                                    self.assertIn("gm_stop", cleaned)
                                    self.assertIn("bus_stop", cleaned)
                                    lst, _, _ = sr.read_leader_status(root)
                                    self.assertEqual(lst, "active")
                                    self.assertFalse(ldr.quiesce())
                                    self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                                    self.assertTrue(wait_dead(child_pid, timeout=3.0), "owning reaper must SIGKILL consumer")
                                    self.assertFalse(ldr.quiesce(), "late completion must not turn timeout into True")
                                    lst2, _, _ = sr.read_leader_status(root)
                                    self.assertEqual(lst2, "active")
                    finally:
                        stop.set()
                        popen_release.set()
                        if node_thread is not None and node_thread.is_alive():
                            node_thread.join(timeout=5.0)
                        for p, g in spawned_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))

    def test_bounded_deadline_retained_orphan_pgids_retry_contention_and_real_stop_bus_with_flock(self):
        """Verify deadline enforcement across all synchronous cleanup paths:
        - Transport.drain_connections() & retry_unreaped() with multiple retained SIGTERM-ignoring PGIDs
          and concurrent retry-lock contention (no duplicate kills, bounded False, async reaping completes).
        - Relay.cancel_epoch() & Relay.serve() with retained _unreaped PGIDs and orphan _procs (no live worker).
        - Real sb.stop_bus() with a real slow/fast temporary CLI executable inside Leader.quiesce() & run_node(),
          verifying exact timeout propagation, active leader & independent flock on timeout, and retirement on success."""
        real_popen = subprocess.Popen
        real_run = subprocess.run
        real_kill_group = sr._kill_group
        real_leader_lock = sb.leader_lock

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = real_run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        def spawn_term_ignoring(ready_path: Path):
            code = (
                "import os, signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(ready_path)!r}, 'w').write(str(os.getpid())); "
                "time.sleep(60)"
            )
            p = real_popen(
                [sys.executable, "-c", code],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl and not ready_path.exists():
                time.sleep(0.01)
            self.assertTrue(ready_path.exists())
            return p

        def wait_dead(pid: int, timeout: float = 4.0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                if not _proc_alive(pid):
                    return True
                time.sleep(0.02)
            return not _proc_alive(pid)

        # 1. Transport.drain_connections & retry_unreaped with 2 retained SIGTERM-ignoring PGIDs + concurrent lock contention
        with self.subTest("transport_multi_retained_and_retry_lock_contention"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                root = tmp_p / "shared"
                _make_active_leader(root, node="n1", epoch="ep-tr-ret")
                p1 = spawn_term_ignoring(tmp_p / "p1.pid")
                p2 = spawn_term_ignoring(tmp_p / "p2.pid")
                p3 = spawn_term_ignoring(tmp_p / "p3.pid")
                tr = sr.Transport(root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1", kill_grace_s=0.6)
                kill_counts = []
                try:
                    tr._record_unreaped(p1, p1.pid)
                    tr._record_unreaped(p2, p2.pid)

                    def counting_kill(proc, **kw):
                        kill_counts.append(proc.pid)
                        return real_kill_group(proc, **kw)

                    with patch.object(sr, "_kill_group", side_effect=counting_kill):
                        t0 = time.monotonic()
                        ok1 = tr.drain_connections(timeout=0.05)
                        el1 = time.monotonic() - t0
                        self.assertFalse(ok1, "drain_connections must fail within budget on retained PGIDs")
                        self.assertLess(el1, 0.40, f"drain_connections exceeded budget ({el1:.3f}s)")
                        self.assertFalse(tr.cleanup_ok)
                        self.assertEqual(len(tr._unreaped), 2)

                        # A concurrent retry within budget reuses the existing reaper owners (zero duplicate kills!)
                        t1 = time.monotonic()
                        ok2 = tr.retry_unreaped(timeout=0.05)
                        el2 = time.monotonic() - t1
                        self.assertFalse(ok2)
                        self.assertLess(el2, 0.40)
                        self.assertEqual(kill_counts.count(p1.pid), 1, "must not duplicate-kill p1")
                        self.assertEqual(kill_counts.count(p2.pid), 1, "must not duplicate-kill p2")

                        self.assertTrue(wait_dead(p1.pid, timeout=3.0))
                        self.assertTrue(wait_dead(p2.pid, timeout=3.0))
                        dl = time.monotonic() + 2.0
                        while time.monotonic() < dl and not tr.cleanup_ok:
                            time.sleep(0.02)
                        self.assertTrue(tr.cleanup_ok)

                    # Concurrent retry-lock contention: holder blocked in kill_group, second caller bounded by 0.05s
                    in_kill3 = threading.Event()
                    rel_kill3 = threading.Event()
                    tr._record_unreaped(p3, p3.pid)

                    def gated_kill3(proc, **kw):
                        if proc is p3:
                            in_kill3.set()
                            rel_kill3.wait(5.0)
                        return real_kill_group(proc, **kw)

                    holder_res = []
                    with patch.object(sr, "_kill_group", side_effect=gated_kill3):
                        hth = threading.Thread(target=lambda: holder_res.append(tr.retry_unreaped()), daemon=True)
                        hth.start()
                        self.assertTrue(in_kill3.wait(5.0))
                        tc0 = time.monotonic()
                        contended_ok = tr.drain_connections(timeout=0.05)
                        tc_el = time.monotonic() - tc0
                        self.assertFalse(contended_ok, "contended retry lock must fail closed within budget")
                        self.assertLess(tc_el, 0.35, f"blocked unbounded on _unreaped_retry_lock ({tc_el:.3f}s)")
                        rel_kill3.set()
                        hth.join(timeout=5.0)
                    self.assertEqual(holder_res, [True])
                    self.assertTrue(wait_dead(p3.pid, timeout=3.0))
                    self.assertTrue(tr.cleanup_ok)
                finally:
                    for p in (p1, p2, p3):
                        real_kill_group(p, pgid=p.pid, grace_s=0.05)

        # 2. Relay.cancel_epoch() & Relay.serve() with retained _unreaped AND orphan _procs (no live worker)
        with self.subTest("relay_retained_and_orphan_pgids_bounded"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                root = tmp_p / "shared"
                _make_active_leader(root, node="n1", epoch="ep-rel-b4b")
                p_ret = spawn_term_ignoring(tmp_p / "ret.pid")
                p_orph = spawn_term_ignoring(tmp_p / "orph.pid")
                p_srv = spawn_term_ignoring(tmp_p / "srv.pid")
                try:
                    rel = sr.Relay(
                        root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                        poll_every=0.01, kill_grace_s=0.6,
                    )
                    with rel.lock:
                        rel._unreaped["ret1"] = (p_ret, p_ret.pid)
                        rel._unreaped_epochs["ret1"] = "ep-rel-b4b"
                        rel._procs["orph1"] = (p_orph, p_orph.pid)
                        rel._epochs["orph1"] = "ep-rel-b4b"

                    t0 = time.monotonic()
                    ok_ce = rel.cancel_epoch("ep-rel-b4b", timeout=0.05)
                    el_ce = time.monotonic() - t0
                    self.assertFalse(ok_ce, "cancel_epoch must return False within budget on retained/orphan PGIDs")
                    self.assertLess(el_ce, 0.40, f"cancel_epoch ignored budget ({el_ce:.3f}s)")
                    self.assertFalse(rel.cleanup_ok)
                    with rel.lock:
                        self.assertIn("ret1", rel._unreaped)
                        self.assertIn("orph1", rel._procs)

                    self.assertTrue(wait_dead(p_ret.pid, timeout=3.0))
                    self.assertTrue(wait_dead(p_orph.pid, timeout=3.0))
                    # Sticky cleanup failure remains False on Relay even after owning reapers finish
                    self.assertFalse(rel.cleanup_ok)

                    # Also verify Relay.serve(stop, shutdown_timeout=0.05) with an orphan proc
                    rel2 = sr.Relay(
                        root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                        poll_every=0.01, kill_grace_s=0.6,
                    )
                    with rel2.lock:
                        rel2._procs["srv_orph"] = (p_srv, p_srv.pid)
                    stop_s = threading.Event()
                    stop_s.set()
                    ts0 = time.monotonic()
                    ok_srv = rel2.serve(stop_s, shutdown_timeout=0.05)
                    el_srv = time.monotonic() - ts0
                    self.assertFalse(ok_srv)
                    self.assertLess(el_srv, 0.40, f"Relay.serve ignored shutdown_timeout ({el_srv:.3f}s)")
                    self.assertFalse(rel2.cleanup_ok)
                    self.assertTrue(wait_dead(p_srv.pid, timeout=3.0))
                finally:
                    for p in (p_ret, p_orph, p_srv):
                        real_kill_group(p, pgid=p.pid, grace_s=0.05)

        # 3. Real sb.stop_bus() + real temporary CLI executable (no real credentials) in Leader.quiesce() & run_node()
        for bus_mode in ("slow_cli_exceeds_budget", "exhausted_zero_budget", "fast_cli_within_budget"):
            with self.subTest(real_stop_bus=bus_mode):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    cfg_dir = tmp_p / "lark-cfg"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    cfg_dir.mkdir(mode=0o700)
                    (cfg_dir / "config.json").write_text("{}")
                    _make_owner_file(home)

                    arm_slow = tmp_p / "arm_slow"
                    cli_path = tmp_p / "fake-lark-cli"
                    cli_path.write_text(
                        f"#!{sys.executable}\n"
                        "import os, sys, time\n"
                        f"if os.path.exists({str(arm_slow)!r}):\n"
                        "    time.sleep(0.6)\n"
                        "sys.exit(0)\n"
                    )
                    os.chmod(cli_path, 0o700)

                    observed_timeouts = []
                    held_locks = []
                    leader_box = []

                    def track_lk(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    def observing_run(argv, **kw):
                        observed_timeouts.append(kw.get("timeout"))
                        return real_run(argv, **kw)

                    if bus_mode == "exhausted_zero_budget":
                        with patch.object(sb.common, "CLI", str(cli_path)), \
                             patch.object(sb.common, "PROFILE", "test-prof"), \
                             patch.object(sb.common, "setting", side_effect=lambda k, d=None: (
                                 str(cfg_dir) if k == "LARK_CONFIG_DIR" else ("cli_test12345678" if k == "APP_ID" else d)
                             )), \
                             patch.object(sb.common, "lark_env", return_value=dict(os.environ)):
                            t0 = time.monotonic()
                            ok_z = sb.stop_bus(run=observing_run, log=lambda m: None, timeout=0.0)
                            self.assertFalse(ok_z)
                            self.assertLess(time.monotonic() - t0, 0.1)
                            self.assertEqual(observed_timeouts, [], "0.0 remaining budget must not spawn 30s subprocess")
                        continue

                    q_timeout = 0.05 if bus_mode == "slow_cli_exceeds_budget" else 3.0
                    shutdown_t0 = [None]
                    node_stop = threading.Event()

                    class BusTestLeader(sb.Leader):
                        def run(self_l):
                            leader_box.append(self_l)
                            try:
                                self_l.claim()
                                if bus_mode == "slow_cli_exceeds_budget":
                                    arm_slow.write_text("1")
                                shutdown_t0[0] = time.monotonic()
                                node_stop.set()
                                return "stopped"
                            finally:
                                self_l.quiesce(stop_bus_fn=sb.stop_bus)

                    try:
                        with patch.object(sb, "HERE", tmp_p), \
                             patch.object(sb.common, "CLI", str(cli_path)), \
                             patch.object(sb.common, "PROFILE", "test-prof"), \
                             patch.object(sb.common, "lark_env", return_value=dict(os.environ)), \
                             patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb.config, "LARK_CONFIG_DIR", str(cfg_dir), create=True), \
                             patch.object(sb.config, "APP_ID", "cli_test12345678", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "leader_lock", side_effect=track_lk):
                            def bound_stop_bus(log=sb.common.log, timeout=None):
                                return sb.stop_bus(run=observing_run, log=log, timeout=timeout)

                            rc = sb.run_node(
                                "n1", root=root, stop=node_stop, log=lambda m: None,
                                leader_factory=lambda me, nodes, r, stop, transport, log: BusTestLeader(
                                    me, nodes, root=r, stop=stop, transport=transport, log=log,
                                    home=home, state_path=root / "server_state.json",
                                    groups_store=root / "groups.json",
                                    remote_state_path=root / "remote_state.json",
                                    style_state_path=root / "group_style.json",
                                    quiesce_timeout=q_timeout,
                                ),
                                relay_factory=lambda r, me, log=None: sr.Relay(
                                    r, me, nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                    poll_every=0.01, kill_grace_s=0.1, log=log,
                                ),
                                bus=lambda: ("down", None),
                                stop_own_bus=bound_stop_bus,
                                heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                            )
                            elapsed = time.monotonic() - shutdown_t0[0]

                        ldr = leader_box[0]
                        self.assertGreaterEqual(len(observed_timeouts), 2)
                        quiesce_bus_timeout = observed_timeouts[-1]
                        self.assertIsNotNone(quiesce_bus_timeout)
                        self.assertLessEqual(quiesce_bus_timeout, q_timeout + 0.01, "stop_bus must receive remaining budget, never 30s")
                        if bus_mode == "slow_cli_exceeds_budget":
                            self.assertEqual(rc, 1)
                            self.assertLess(elapsed, 0.45, f"real stop_bus ignored 0.05s budget ({elapsed:.3f}s)")
                            self.assertFalse(ldr.quiesce())
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "active")
                            self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                        else:
                            self.assertEqual(rc, 0)
                            self.assertTrue(ldr.quiesce())
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "retired")
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                    finally:
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))

    def test_consumer_reader_unicode_separators_chunking_and_real_fd_errors_fail_closed(self):
        """Verify _iter_consumer_lines() and real un-overridden Leader.run()/run_node() preserve
        Unicode line separators (U+0085, U+2028, U+2029) across chunked UTF-8/CRLF/multi-event/
        no-trailing-LF real OS pipes, wake on stop_ev, preserve no-FD mock streams, and propagate
        real FD init/read/select errors into automatic Leader.run() quiesce() and node failure
        without any external stop signal."""
        real_popen = subprocess.Popen
        real_run = subprocess.run
        real_kill_group = sr._kill_group
        real_leader_lock = sb.leader_lock
        real_set_blocking = os.set_blocking
        real_os_read = os.read
        real_selector_cls = selectors.DefaultSelector

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = real_run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        def wait_dead(pid: int, timeout: float = 4.0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                if not _proc_alive(pid):
                    return True
                time.sleep(0.02)
            return not _proc_alive(pid)

        # 1. Helper-level real OS pipe framing: U+0085, U+2028, U+2029, split UTF-8, split CRLF,
        #    multi-event chunk, trailing no-LF event, stop_ev wakeup, and no-FD/regular-file mocks.
        with self.subTest(part="pipe_unicode_chunking_and_stop_wakeup"):
            expected_events = [
                {"message_id": "om_nel", "chat_type": "p2p", "sender_id": "ou_someone", "content": "before\u0085after"},
                {"message_id": "om_ls", "chat_type": "p2p", "sender_id": "ou_someone", "content": "before\u2028after"},
                {"message_id": "om_ps", "chat_type": "p2p", "sender_id": "ou_someone", "content": "before\u2029after"},
                {"message_id": "om_all", "chat_type": "p2p", "sender_id": "ou_someone", "content": "a\u0085b\u2028c\u2029d🚀中文"},
                {"message_id": "om_crlf_split", "chat_type": "p2p", "sender_id": "ou_someone", "content": "split_crlf"},
                {"message_id": "om_multi1", "chat_type": "p2p", "sender_id": "ou_someone", "content": "m1\u2028x"},
                {"message_id": "om_multi2", "chat_type": "p2p", "sender_id": "ou_someone", "content": "m2\u2029y"},
                {"message_id": "om_cr_only", "chat_type": "p2p", "sender_id": "ou_someone", "content": "cr_sep"},
                {"message_id": "om_tail_no_lf", "chat_type": "p2p", "sender_id": "ou_someone", "content": "tail\u0085end"},
            ]
            e_bytes = [json.dumps(ev, ensure_ascii=False).encode("utf-8") for ev in expected_events]
            chunks = [
                e_bytes[0] + b"\n",
                e_bytes[1][:e_bytes[1].index("\u2028".encode("utf-8")) + 1],
                e_bytes[1][e_bytes[1].index("\u2028".encode("utf-8")) + 1:] + b"\n",
                e_bytes[2][:e_bytes[2].index("\u2029".encode("utf-8")) + 2],
                e_bytes[2][e_bytes[2].index("\u2029".encode("utf-8")) + 2:] + b"\n",
                e_bytes[3][:e_bytes[3].index("🚀".encode("utf-8")) + 2],
                e_bytes[3][e_bytes[3].index("🚀".encode("utf-8")) + 2:] + b"\n",
                e_bytes[4] + b"\r",
                b"\n" + e_bytes[5] + b"\n" + e_bytes[6] + b"\r\n" + e_bytes[7] + b"\r" + e_bytes[8],
            ]
            r_fd, w_fd = os.pipe()
            r_stream = os.fdopen(r_fd, "r", encoding="utf-8")
            try:
                def _writer():
                    try:
                        for ch in chunks:
                            os.write(w_fd, ch)
                            time.sleep(0.01)
                    finally:
                        os.close(w_fd)

                wt = threading.Thread(target=_writer, daemon=True)
                wt.start()
                lines = list(sb._iter_consumer_lines(r_stream, threading.Event(), poll_s=0.01))
                wt.join(timeout=5.0)
                parsed = [json.loads(line) for line in lines]
                self.assertEqual(parsed, expected_events)
            finally:
                r_stream.close()

            # Stop wakeup while pipe stays open silently
            r_fd2, w_fd2 = os.pipe()
            r_stream2 = os.fdopen(r_fd2, "r", encoding="utf-8")
            try:
                stop_ev = threading.Event()
                got = []
                got_first = threading.Event()

                def _reader2():
                    for ln in sb._iter_consumer_lines(r_stream2, stop_ev, poll_s=0.01):
                        got.append(json.loads(ln))
                        got_first.set()

                rt = threading.Thread(target=_reader2, daemon=True)
                rt.start()
                os.write(w_fd2, (json.dumps({"message_id": "om_w1", "content": "u\u2028v"}, ensure_ascii=False) + "\n").encode("utf-8"))
                self.assertTrue(got_first.wait(3.0))
                t0 = time.monotonic()
                stop_ev.set()
                rt.join(timeout=3.0)
                self.assertFalse(rt.is_alive())
                self.assertLess(time.monotonic() - t0, 0.4)
                self.assertEqual(got, [{"message_id": "om_w1", "content": "u\u2028v"}])
            finally:
                os.close(w_fd2)
                r_stream2.close()

            # Genuine no-FD mock streams & regular files keep working unchanged
            self.assertEqual(list(sb._iter_consumer_lines(io.StringIO("a\nb\n"), threading.Event())), ["a\n", "b\n"])
            self.assertEqual(list(sb._iter_consumer_lines(iter(["x\n", "y\n"]), threading.Event())), ["x\n", "y\n"])
            with tempfile.TemporaryFile("w+", encoding="utf-8") as tf:
                tf.write("r1\nr2\n")
                tf.seek(0)
                self.assertEqual(list(sb._iter_consumer_lines(tf, threading.Event())), ["r1\n", "r2\n"])

        # 2. End-to-end real un-overridden Leader.run() routing with real chunked subprocess consumer
        with self.subTest(part="real_leader_run_routes_unicode_events_once"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                root = tmp_p / "shared"
                home = tmp_p / "home"
                root.mkdir(mode=0o700)
                home.mkdir(mode=0o700)
                _make_owner_file(home)

                expected_routed = [
                    ("om_u85", "nel:\u0085:end"),
                    ("om_u2028", "ls:\u2028:end"),
                    ("om_u2029", "ps:\u2029:end"),
                    ("om_combo", "mix:\u0085|\u2028|\u2029|中文🚀"),
                    ("om_crlf", "crlf_split"),
                    ("om_tail", "no_final_lf:\u2028"),
                ]
                emitter_code = (
                    "import json, os, sys, time\n"
                    f"items = {expected_routed!r}\n"
                    "raws = [json.dumps({'message_id': mid, 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': c}, ensure_ascii=False).encode('utf-8') for mid, c in items]\n"
                    "os.write(1, raws[0] + b'\\n')\n"
                    "time.sleep(0.01)\n"
                    "p1 = raws[1].index('\\u2028'.encode('utf-8')) + 1\n"
                    "os.write(1, raws[1][:p1]); time.sleep(0.01); os.write(1, raws[1][p1:] + b'\\n')\n"
                    "os.write(1, raws[2] + b'\\r'); time.sleep(0.01); os.write(1, b'\\n' + raws[3] + b'\\r\\n' + raws[4] + b'\\r' + raws[5])\n"
                    "os.close(1)\n"
                )
                routed_pairs = []
                stop = threading.Event()
                spawned = []

                def fake_popen(argv, **kw):
                    p = real_popen([sys.executable, "-c", emitter_code], **kw)
                    spawned.append((p, p.pid))
                    return p

                class StubGM:
                    def __init__(self):
                        self.groups = {}
                        self.adapter = type("Ad", (), {"remote": None, "list_agents": lambda _s: []})()

                    def load_snapshot(self, snap):
                        pass

                    def start(self, stop_ev):
                        pass

                    def save(self):
                        pass

                    def stop_and_join(self, timeout=10.0):
                        return True

                try:
                    with patch.object(sb, "HERE", tmp_p), \
                         patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                         patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                         patch.object(sb, "config_problem", return_value=""), \
                         patch.object(sb, "ensure_profile", return_value=""), \
                         patch.object(sb.Leader, "catch_up", lambda _s, since=None: None), \
                         patch.object(sb, "stop_bus", return_value=True):
                        ldr = sb.Leader(
                            "n1", ["n1"], root=root, stop=stop, transport=None, log=lambda m: None,
                            popen=fake_popen,
                            build=lambda t, s, l, o=None, **bk: StubGM(),
                            quiet=lambda *a: (True, []),
                            sleep=lambda _sec: stop.set(),
                            frontdesk=lambda: type("D", (), {"close": lambda _s: True, "stop_and_join": lambda _s, timeout=10.0: True})(),
                            home=home, state_path=root / "server_state.json",
                            groups_store=root / "groups.json",
                            remote_state_path=root / "remote_state.json",
                            style_state_path=root / "group_style.json",
                            quiesce_timeout=3.0,
                        )
                        ldr.route = lambda ev: routed_pairs.append((ev.get("message_id"), ev.get("content")))
                        why = ldr.run()
                        self.assertEqual(why, "stopped")
                        self.assertEqual(routed_pairs, expected_routed)
                finally:
                    for p, g in spawned:
                        real_kill_group(p, pgid=g, grace_s=0.05)

        # 3. Helper-level real FD error propagation (fail-closed, no blocking fallback, selector closed)
        with self.subTest(part="helper_real_fd_errors_raise_when_not_stopping_and_close_selector"):
            r_fd, w_fd = os.pipe()
            r_stream = os.fdopen(r_fd, "r", encoding="utf-8")
            try:
                iter_called = [False]

                class GuardStream:
                    def __init__(self, inner):
                        self._inner = inner

                    def fileno(self):
                        return self._inner.fileno()

                    def __iter__(self):
                        iter_called[0] = True
                        raise AssertionError("must not fall back to blocking stream iteration")

                gs = GuardStream(r_stream)

                class BadFileno:
                    def __init__(self, err):
                        self._err = err

                    def fileno(self):
                        if isinstance(self._err, BaseException):
                            raise self._err
                        return self._err

                    def __iter__(self):
                        iter_called[0] = True
                        return iter([])

                for bad_err in (OSError(errno.EBADF, "bad fd"), ValueError("closed file"), -1):
                    with self.assertRaises((OSError, ValueError)):
                        list(sb._iter_consumer_lines(BadFileno(bad_err), threading.Event()))
                    stopped_ev = threading.Event()
                    stopped_ev.set()
                    self.assertEqual(list(sb._iter_consumer_lines(BadFileno(bad_err), stopped_ev)), [])

                with patch.object(os, "fstat", side_effect=OSError(errno.EBADF, "bad fstat")):
                    with self.assertRaises(OSError):
                        list(sb._iter_consumer_lines(gs, threading.Event()))
                    stopped_ev = threading.Event()
                    stopped_ev.set()
                    self.assertEqual(list(sb._iter_consumer_lines(gs, stopped_ev)), [])

                with patch.object(os, "set_blocking", side_effect=OSError(errno.EIO, "eio")):
                    with self.assertRaises(OSError):
                        list(sb._iter_consumer_lines(gs, threading.Event()))
                    stopped_ev = threading.Event()
                    stopped_ev.set()
                    self.assertEqual(list(sb._iter_consumer_lines(gs, stopped_ev)), [])

                with patch.object(selectors, "DefaultSelector", side_effect=OSError(errno.EMFILE, "emfile")):
                    with self.assertRaises(OSError):
                        list(sb._iter_consumer_lines(gs, threading.Event()))

                closed_flags = []

                class FailRegSel:
                    def register(self, fd, ev):
                        raise OSError(errno.EBADF, "reg ebadf")

                    def close(self):
                        closed_flags.append("reg")

                with patch.object(selectors, "DefaultSelector", return_value=FailRegSel()):
                    with self.assertRaises(OSError):
                        list(sb._iter_consumer_lines(gs, threading.Event()))
                self.assertEqual(closed_flags, ["reg"])

                class FailSelectSel:
                    def register(self, fd, ev):
                        pass

                    def select(self, timeout=None):
                        raise OSError(errno.EIO, "sel eio")

                    def close(self):
                        closed_flags.append("sel")

                with patch.object(selectors, "DefaultSelector", return_value=FailSelectSel()):
                    with self.assertRaises(OSError):
                        list(sb._iter_consumer_lines(gs, threading.Event()))
                self.assertEqual(closed_flags, ["reg", "sel"])

                class TrackCloseSel:
                    def __init__(self):
                        self._real = real_selector_cls()

                    def register(self, fd, ev):
                        return self._real.register(fd, ev)

                    def select(self, timeout=None):
                        return self._real.select(timeout=timeout)

                    def close(self):
                        closed_flags.append("read")
                        return self._real.close()

                with patch.object(selectors, "DefaultSelector", side_effect=TrackCloseSel), \
                     patch.object(os, "read", side_effect=OSError(errno.EIO, "read eio")):
                    with self.assertRaises(OSError):
                        list(sb._iter_consumer_lines(gs, threading.Event()))
                self.assertEqual(closed_flags, ["reg", "sel", "read"])
                self.assertFalse(iter_called[0], "blocking fallback must never be used on real FD errors")
            finally:
                os.close(w_fd)
                r_stream.close()

        # 4. Real un-overridden Leader.run() + real run_node() + real live consumer child:
        #    inject real FD faults WITHOUT calling external stop.set(), verifying automatic
        #    quiesce(), sibling/bus cleanup, selector closure, PGID reaping, and node rc=1.
        for fault in (
            "set_blocking_eio_obedient",
            "set_blocking_eio_term_ignoring",
            "selector_create_emfile",
            "selector_register_ebadf",
            "selector_select_eio",
            "os_read_eio",
        ):
            with self.subTest(real_node_fd_fault=fault):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    child_ready_file = tmp_p / "child_ready.pid"
                    if fault == "set_blocking_eio_term_ignoring":
                        child_code = (
                            "import os, signal, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_ready_file)!r}, 'w').write(str(os.getpid())); "
                            "time.sleep(60)"
                        )
                    else:
                        child_code = (
                            "import os, time; "
                            f"open({str(child_ready_file)!r}, 'w').write(str(os.getpid())); "
                            "time.sleep(60)"
                        )

                    target_fd = [None]
                    target_pipe_id = [None]
                    target_stream = [None]
                    fault_lock = threading.Lock()
                    inject_count = [0]
                    fault_triggered = threading.Event()
                    fault_t0 = [None]
                    selector_closed = []
                    cleaned = []
                    external_stop_before_bus = []
                    state_reads_in_quiesce = []
                    held_locks = []
                    leader_box = []
                    spawned_procs = []
                    node_rc_box = []
                    outer_stop = threading.Event()  # NEVER set by the test!
                    node_thread_box = [None]

                    def track_lk(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    def _matches_live_consumer_pipe(fd) -> bool:
                        if target_fd[0] is None or target_pipe_id[0] is None or fd != target_fd[0]:
                            return False
                        st_obj = target_stream[0]
                        if st_obj is not None and getattr(st_obj, "closed", False):
                            return False
                        try:
                            st = os.fstat(fd)
                        except OSError:
                            return False
                        return stat.S_ISFIFO(st.st_mode) and (st.st_dev, st.st_ino) == target_pipe_id[0]

                    def _claim_single_fault(fd=None) -> bool:
                        if node_thread_box[0] is None or threading.current_thread() is not node_thread_box[0]:
                            return False
                        if fd is not None and not _matches_live_consumer_pipe(fd):
                            return False
                        with fault_lock:
                            if inject_count[0] > 0:
                                return False
                            inject_count[0] = 1
                            fault_t0[0] = time.monotonic()
                            fault_triggered.set()
                            return True

                    def fake_consumer_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", child_code], **kw)
                        spawned_procs.append((p, p.pid))
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl and not child_ready_file.exists():
                            time.sleep(0.01)
                        fd = p.stdout.fileno()
                        st = os.fstat(fd)
                        target_stream[0] = p.stdout
                        target_pipe_id[0] = (st.st_dev, st.st_ino)
                        target_fd[0] = fd
                        return p

                    class StubGM:
                        def __init__(self):
                            self.groups = {}
                            self.adapter = type("Ad", (), {"remote": None, "list_agents": lambda _s: []})()

                        def load_snapshot(self, snap):
                            pass

                        def start(self, stop_ev):
                            pass

                        def save(self):
                            pass

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("gm_stop")
                            return True

                    class StubDesk:
                        def close(self):
                            return True

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("desk_stop")
                            return True

                    def fake_stop_bus(log=None, timeout=None):
                        if leader_box:
                            external_stop_before_bus.append(outer_stop.is_set())
                            # Verify status reads after consumer reap/stdout close remain unpolluted
                            if fault == "os_read_eio":
                                lst_q, _, _ = sr.read_leader_status(root)
                                state_reads_in_quiesce.append(lst_q)
                            cleaned.append("bus_stop")
                        return True

                    def patched_set_blocking(fd, blocking):
                        if (fault in ("set_blocking_eio_obedient", "set_blocking_eio_term_ignoring")
                                and _claim_single_fault(fd)):
                            raise OSError(errno.EIO, "injected consumer set_blocking EIO")
                        return real_set_blocking(fd, blocking)

                    def patched_os_read(fd, n):
                        if fault == "os_read_eio" and _claim_single_fault(fd):
                            raise OSError(errno.EIO, "injected consumer os.read EIO")
                        return real_os_read(fd, n)

                    class FaultSelector:
                        def __init__(self):
                            self._real = real_selector_cls()
                            self._is_target = False

                        def register(self, fileobj, events, data=None):
                            if _matches_live_consumer_pipe(fileobj):
                                self._is_target = True
                                if fault == "selector_register_ebadf" and _claim_single_fault(fileobj):
                                    raise OSError(errno.EBADF, "injected consumer register EBADF")
                            return self._real.register(fileobj, events, data)

                        def select(self, timeout=None):
                            if self._is_target and fault == "selector_select_eio" and _claim_single_fault():
                                raise OSError(errno.EIO, "injected consumer select EIO")
                            return self._real.select(timeout=timeout)

                        def close(self):
                            if self._is_target:
                                selector_closed.append(True)
                            return self._real.close()

                    def patched_selector():
                        if fault == "selector_create_emfile" and target_fd[0] is not None and _claim_single_fault():
                            raise OSError(errno.EMFILE, "injected consumer selector EMFILE")
                        return FaultSelector()

                    q_timeout = 0.05 if fault == "set_blocking_eio_term_ignoring" else 3.0

                    def make_leader(me, nodes, r, stop, transport, log):
                        ldr = sb.Leader(
                            me, nodes, root=r, stop=stop, transport=transport, log=log,
                            popen=fake_consumer_popen,
                            build=lambda t, s, l, o=None, **bk: StubGM(),
                            quiet=lambda *a: (True, []),
                            frontdesk=lambda: StubDesk(),
                            home=home, state_path=root / "server_state.json",
                            groups_store=root / "groups.json",
                            remote_state_path=root / "remote_state.json",
                            style_state_path=root / "group_style.json",
                            quiesce_timeout=q_timeout,
                        )
                        ldr._consumer_kill_grace_s = 0.6
                        leader_box.append(ldr)
                        return ldr

                    try:
                        with patch.object(sb, "HERE", tmp_p), \
                             patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(sb.Leader, "catch_up", lambda _s, since=None: None), \
                             patch.object(sb, "leader_lock", side_effect=track_lk), \
                             patch.object(os, "set_blocking", side_effect=patched_set_blocking), \
                             patch.object(os, "read", side_effect=patched_os_read), \
                             patch.object(selectors, "DefaultSelector", side_effect=patched_selector):
                            def _run_node():
                                node_rc_box.append(sb.run_node(
                                    "n1", root=root, stop=outer_stop, log=lambda m: None,
                                    leader_factory=make_leader,
                                    relay_factory=lambda r, me, log=None: sr.Relay(
                                        r, me, nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                        poll_every=0.01, kill_grace_s=0.1, log=log,
                                    ),
                                    bus=lambda: ("down", None),
                                    stop_own_bus=fake_stop_bus,
                                    heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                                ))

                            nt = threading.Thread(target=_run_node, daemon=True)
                            node_thread_box[0] = nt
                            nt.start()
                            self.assertTrue(fault_triggered.wait(5.0), f"{fault}: fault must trigger")
                            nt.join(timeout=5.0)
                            elapsed = time.monotonic() - fault_t0[0]

                        self.assertFalse(nt.is_alive(), f"{fault}: node hung instead of self-cleaning on FD error")
                        self.assertEqual(inject_count, [1], f"{fault}: fault must fire strictly once")
                        self.assertEqual(node_rc_box, [1], f"{fault}: node must exit rc=1 on consumer FD error")
                        self.assertEqual(external_stop_before_bus, [False], "cleanup must trigger without external stop")
                        if fault == "os_read_eio":
                            self.assertEqual(state_reads_in_quiesce, ["active"], "quiesce state reads must stay unpolluted")
                        self.assertIn("gm_stop", cleaned)
                        self.assertIn("desk_stop", cleaned)
                        self.assertIn("bus_stop", cleaned)
                        if fault in ("selector_register_ebadf", "selector_select_eio", "os_read_eio"):
                            self.assertTrue(selector_closed, f"{fault}: selector must be closed in finally")
                        ldr = leader_box[0]
                        child_pid = spawned_procs[0][0].pid
                        if fault == "set_blocking_eio_term_ignoring":
                            self.assertLess(elapsed, 0.45, f"{fault}: bounded crash cleanup took {elapsed:.3f}s")
                            self.assertFalse(ldr.quiesce())
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "active")
                            self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                            self.assertTrue(wait_dead(child_pid, timeout=3.0), "owning reaper must SIGKILL consumer PGID")
                            self.assertFalse(ldr.quiesce())
                            lst2, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst2, "active")
                        else:
                            self.assertTrue(ldr.quiesce())
                            self.assertTrue(wait_dead(child_pid, timeout=3.0), f"{fault}: consumer child must be reaped")
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "retired")
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                    finally:
                        outer_stop.set()
                        if node_thread_box[0] is not None and node_thread_box[0].is_alive():
                            node_thread_box[0].join(timeout=5.0)
                        for p, g in spawned_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))

        # 5. Deterministic FD-reuse control: after a consumer pipe FD closes, reopening a regular
        #    state file at that exact recycled integer FD must NEVER receive the consumer fault.
        with self.subTest(part="deterministic_fd_reuse_control"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "shared"
                root.mkdir(mode=0o700)
                _make_active_leader(root, node="n1", epoch="n1:1:ep-fd-reuse")
                r_fd, w_fd = os.pipe()
                r_stream = os.fdopen(r_fd, "r", encoding="utf-8")
                orig_fd = r_stream.fileno()
                pipe_st = os.fstat(orig_fd)
                pipe_id = (pipe_st.st_dev, pipe_st.st_ino)
                hits = [0]
                reused_fds = []

                def scoped_read(fd, n):
                    if fd == orig_fd and hits[0] == 0:
                        try:
                            cur_st = os.fstat(fd)
                        except OSError:
                            cur_st = None
                        if cur_st is not None and stat.S_ISFIFO(cur_st.st_mode) and (cur_st.st_dev, cur_st.st_ino) == pipe_id:
                            hits[0] += 1
                            raise OSError(errno.EIO, "injected single-shot consumer pipe EIO")
                    return real_os_read(fd, n)

                try:
                    with patch.object(os, "read", side_effect=scoped_read):
                        with self.assertRaises(OSError):
                            list(sb._iter_consumer_lines(r_stream, threading.Event()))
                        self.assertEqual(hits, [1])
                        # Close consumer pipe FD so POSIX immediately recycles orig_fd for leader.json
                        r_stream.close()
                        raw_fd = os.open(root / "leader.json", os.O_RDONLY)
                        try:
                            reused_fds.append(raw_fd)
                            self.assertEqual(raw_fd, orig_fd, "regular file must deterministically recycle closed pipe FD")
                            data = os.read(raw_fd, 4096)
                            self.assertIn(b"ep-fd-reuse", data)
                        finally:
                            os.close(raw_fd)
                        # Full secure_read_bytes / read_leader_status also reuses orig_fd cleanly
                        st_rec, rec, why = sr.read_leader_status(root)
                        self.assertEqual(st_rec, "active", why)
                        self.assertEqual(rec["epoch"], "n1:1:ep-fd-reuse")
                        self.assertEqual(hits, [1], "recycled state-file FD must never trigger consumer fault")
                finally:
                    try:
                        os.close(w_fd)
                    except OSError:
                        pass
                    if not r_stream.closed:
                        r_stream.close()

    def test_consumer_launch_log_close_error_preserves_ownership_and_reaps_with_flock(self):
        """When consumer log-file context exit raises EIO after self.popen() already created a live
        child process group, Leader must retain ownership of that child/PGID, never enter event
        reading, reap it via the sole owning reaper under the shared quiesce deadline, and hold
        active status + lifetime lock whenever reaping exceeds budget."""
        real_popen = subprocess.Popen
        real_run = subprocess.run
        real_kill_group = sr._kill_group
        real_leader_lock = sb.leader_lock
        real_open = open

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = real_run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        def wait_dead(pid: int, timeout: float = 4.0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                if not _proc_alive(pid):
                    return True
                time.sleep(0.02)
            return not _proc_alive(pid)

        for mode in (
            "obedient_normal_exception",
            "term_ignoring_short_budget",
            "concurrent_stop_stalled_log_close_term_ignoring",
            "concurrent_stop_stalled_log_close_obedient_within_budget",
        ):
            with self.subTest(log_close_mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    child_pid_file = tmp_p / "consumer.pid"
                    if "term_ignoring" in mode:
                        child_code = (
                            "import json, os, signal, sys, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_lc1', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'no_route'}), flush=True); "
                            "time.sleep(60)"
                        )
                    else:
                        child_code = (
                            "import json, os, sys, time; "
                            f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                            "print(json.dumps({'message_id': 'om_lc2', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'no_route'}), flush=True); "
                            "time.sleep(60)"
                        )

                    target_log_path = tmp_p / "consumer-n1.log"
                    close_entered = threading.Event()
                    close_release = threading.Event()
                    routed_events = []
                    cleaned = []
                    held_locks = []
                    leader_box = []
                    spawned_procs = []
                    node_rc_box = []
                    stop = threading.Event()
                    node_thread = None

                    def track_lk(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    class FailingCloseLog:
                        def __init__(self, fobj):
                            self._f = fobj

                        def fileno(self):
                            return self._f.fileno()

                        def __getattr__(self, name):
                            return getattr(self._f, name)

                        def __enter__(self):
                            return self

                        def __exit__(self, exc_type, exc, tb):
                            try:
                                close_entered.set()
                                if mode.startswith("concurrent_stop_"):
                                    close_release.wait(10.0)
                            finally:
                                self._f.close()
                            raise OSError(errno.EIO, "injected consumer log close EIO")

                    real_open_private_append = sb.common.open_private_append

                    def patched_open_private_append(file):
                        fobj = real_open_private_append(file)
                        try:
                            if Path(file) == target_log_path:
                                return FailingCloseLog(fobj)
                        except TypeError:
                            pass
                        return fobj

                    def patched_open(file, *args, **kwargs):
                        fobj = real_open(file, *args, **kwargs)
                        try:
                            if Path(file) == target_log_path:
                                return FailingCloseLog(fobj)
                        except TypeError:
                            pass
                        return fobj

                    def fake_consumer_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", child_code], **kw)
                        spawned_procs.append((p, p.pid))
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl and not child_pid_file.exists():
                            time.sleep(0.01)
                        return p

                    class StubGM:
                        def __init__(self):
                            self.groups = {}
                            self.adapter = type("Ad", (), {"remote": None, "list_agents": lambda _s: []})()

                        def load_snapshot(self, snap):
                            pass

                        def start(self, stop_ev):
                            pass

                        def save(self):
                            pass

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("gm_stop")
                            return True

                    class StubDesk:
                        def close(self):
                            return True

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("desk_stop")
                            return True

                    def fake_stop_bus(log=None, timeout=None):
                        if leader_box:
                            cleaned.append("bus_stop")
                        return True

                    q_timeout = 0.05 if "term_ignoring" in mode else 3.0

                    def make_leader(me, nodes, r, stop, transport, log):
                        ldr = sb.Leader(
                            me, nodes, root=r, stop=stop, transport=transport, log=log,
                            popen=fake_consumer_popen,
                            build=lambda t, s, l, o=None, **bk: StubGM(),
                            quiet=lambda *a: (True, []),
                            frontdesk=lambda: StubDesk(),
                            home=home, state_path=root / "server_state.json",
                            groups_store=root / "groups.json",
                            remote_state_path=root / "remote_state.json",
                            style_state_path=root / "group_style.json",
                            quiesce_timeout=q_timeout,
                        )
                        ldr._consumer_kill_grace_s = 0.6
                        ldr.route = lambda ev: routed_events.append(ev.get("message_id"))
                        leader_box.append(ldr)
                        return ldr

                    try:
                        with patch.object(sb, "HERE", tmp_p), \
                             patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(sb.Leader, "catch_up", lambda _s, since=None: None), \
                             patch.object(sb, "leader_lock", side_effect=track_lk), \
                             patch.object(sb.common, "open_private_append", side_effect=patched_open_private_append), \
                             patch.object(sb, "open", side_effect=patched_open, create=True):
                            def _run_node():
                                node_rc_box.append(sb.run_node(
                                    "n1", root=root, stop=stop, log=lambda m: None,
                                    leader_factory=make_leader,
                                    relay_factory=lambda r, me, log=None: sr.Relay(
                                        r, me, nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                        poll_every=0.01, kill_grace_s=0.1, log=log,
                                    ),
                                    bus=lambda: ("down", None),
                                    stop_own_bus=fake_stop_bus,
                                    heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                                ))

                            node_thread = threading.Thread(target=_run_node, daemon=True)
                            node_thread.start()
                            self.assertTrue(close_entered.wait(5.0), f"{mode}: must reach consumer log __exit__")
                            child_pid = int(child_pid_file.read_text().strip())
                            ldr = leader_box[0]

                            if mode == "concurrent_stop_stalled_log_close_term_ignoring":
                                # Trigger ONLY external stop while log close is still stalled
                                t0 = time.monotonic()
                                stop.set()
                                node_thread.join(timeout=5.0)
                                elapsed = time.monotonic() - t0
                                self.assertFalse(close_release.is_set())
                                self.assertFalse(node_thread.is_alive())
                                self.assertLess(elapsed, 0.45, f"{mode}: exceeded budget ({elapsed:.3f}s)")
                                self.assertEqual(node_rc_box, [1])
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("desk_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertFalse(ldr.quiesce())
                                self.assertEqual(sr.read_leader_status(root)[0], "active")
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                                # Release log close (which raises EIO): owning reaper kills child PGID dead
                                close_release.set()
                                dl_l = time.monotonic() + 5.0
                                while time.monotonic() < dl_l and (ldr._consumer_launchers or ldr._consumer_launching):
                                    time.sleep(0.01)
                                self.assertFalse(ldr._consumer_launchers)
                                self.assertEqual(routed_events, [])
                                self.assertTrue(wait_dead(child_pid, timeout=3.0), "owning reaper must SIGKILL child PGID")
                                dl_r = time.monotonic() + 5.0
                                while time.monotonic() < dl_r and (ldr._consumer_handles or ldr._consumer_reapers.has_active()):
                                    time.sleep(0.01)
                                self.assertFalse(ldr._consumer_handles)
                                self.assertFalse(ldr._consumer_reapers.has_active())
                                self.assertFalse(ldr.quiesce())
                                self.assertEqual(sr.read_leader_status(root)[0], "active")
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                            elif mode == "concurrent_stop_stalled_log_close_obedient_within_budget":
                                rel_timer = threading.Timer(0.06, close_release.set)
                                rel_timer.start()
                                try:
                                    stop.set()
                                    node_thread.join(timeout=5.0)
                                finally:
                                    rel_timer.cancel()
                                self.assertFalse(node_thread.is_alive())
                                self.assertEqual(routed_events, [])
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("desk_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertFalse(_proc_alive(child_pid), "obedient child must be reaped before retirement")
                                self.assertFalse(sr._pgroup_alive(child_pid))
                                self.assertFalse(ldr._consumer_handles)
                                self.assertFalse(ldr._consumer_launchers)
                                self.assertTrue(ldr.quiesce())
                                self.assertEqual(sr.read_leader_status(root)[0], "retired")
                                self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                            elif mode == "term_ignoring_short_budget":
                                t0 = time.monotonic()
                                node_thread.join(timeout=5.0)
                                elapsed = time.monotonic() - t0
                                self.assertFalse(node_thread.is_alive())
                                self.assertLess(elapsed, 0.45, f"{mode}: exceeded budget ({elapsed:.3f}s)")
                                self.assertEqual(node_rc_box, [1])
                                self.assertEqual(routed_events, [])
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("desk_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertFalse(ldr.quiesce())
                                self.assertEqual(sr.read_leader_status(root)[0], "active")
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                                self.assertTrue(wait_dead(child_pid, timeout=3.0), "owning reaper must SIGKILL child PGID")
                                dl_r = time.monotonic() + 5.0
                                while time.monotonic() < dl_r and (ldr._consumer_handles or ldr._consumer_reapers.has_active()):
                                    time.sleep(0.01)
                                self.assertFalse(ldr._consumer_handles)
                                self.assertFalse(ldr._consumer_reapers.has_active())
                                self.assertFalse(ldr.quiesce(), "late completion must not flip quiesce to True")
                                self.assertEqual(sr.read_leader_status(root)[0], "active")
                                self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                            else:  # obedient_normal_exception
                                node_thread.join(timeout=5.0)
                                self.assertFalse(node_thread.is_alive())
                                self.assertEqual(node_rc_box, [1], "log close EIO must fail node under supervision")
                                self.assertEqual(routed_events, [], "failed launch must never route events")
                                self.assertIn("gm_stop", cleaned)
                                self.assertIn("desk_stop", cleaned)
                                self.assertIn("bus_stop", cleaned)
                                self.assertFalse(_proc_alive(child_pid), "child must be reaped dead before retirement")
                                self.assertFalse(sr._pgroup_alive(child_pid))
                                self.assertFalse(ldr._consumer_handles)
                                self.assertFalse(ldr._consumer_launchers)
                                self.assertTrue(ldr.quiesce())
                                self.assertEqual(sr.read_leader_status(root)[0], "retired")
                                self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                    finally:
                        stop.set()
                        close_release.set()
                        if node_thread is not None and node_thread.is_alive():
                            node_thread.join(timeout=5.0)
                        for p, g in spawned_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))

    def test_leader_retirement_read_write_and_invalid_states_fail_closed_with_flock(self):
        """Verify _retire_leader_record() under fence_lock fails closed (node_rc=1, sticky quiesce
        failure, _claimed preserved, lifetime leader.lock held against independent flock) on real
        leader.json open/read/write EIO and on missing/legacy/unsafe/invalid states, while never
        overwriting a verified active successor epoch and preserving idempotent normal retirement."""
        real_popen = subprocess.Popen
        real_run = subprocess.run
        real_kill_group = sr._kill_group
        real_leader_lock = sb.leader_lock
        real_os_read = os.read
        real_os_open = os.open
        real_write_leader = sb._write_leader_record_under_fence

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = real_run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        for case in (
            "retire_os_read_eio",
            "retire_os_open_eio",
            "retire_write_eio",
            "retire_unsafe_mode_0644",
            "retire_invalid_json",
            "retire_missing_file",
            "retire_legacy_record",
            "retire_valid_successor_active_not_overwritten",
            "retire_normal_success_idempotent",
        ):
            with self.subTest(retire_case=case):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    child_pid_file = tmp_p / "consumer.pid"
                    child_code = (
                        "import json, os, sys, time; "
                        f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid())); "
                        "print(json.dumps({'message_id': 'om_ret1', 'chat_type': 'p2p', 'sender_id': 'ou_someone', 'content': 'ok'}), flush=True); "
                        "time.sleep(60)"
                    )
                    first_event = threading.Event()
                    in_retire = [False]
                    fault_fired = [0]
                    leader_json_path = root / "leader.json"
                    leader_file_id = [None]
                    successor_bytes = [None]
                    cleaned = []
                    held_locks = []
                    leader_box = []
                    spawned_procs = []
                    node_rc_box = []
                    stop = threading.Event()
                    node_thread = None

                    def track_lk(r):
                        lk = real_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    def fake_consumer_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", child_code], **kw)
                        spawned_procs.append((p, p.pid))
                        return p

                    class StubGM:
                        def __init__(self):
                            self.groups = {}
                            self.adapter = type("Ad", (), {"remote": None, "list_agents": lambda _s: []})()

                        def load_snapshot(self, snap):
                            pass

                        def start(self, stop_ev):
                            pass

                        def save(self):
                            pass

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("gm_stop")
                            return True

                    class StubDesk:
                        def close(self):
                            return True

                        def stop_and_join(self, timeout=10.0):
                            cleaned.append("desk_stop")
                            return True

                    def fake_stop_bus(log=None, timeout=None):
                        if leader_box:
                            cleaned.append("bus_stop")
                        return True

                    def patched_os_read(fd, n):
                        if case == "retire_os_read_eio" and in_retire[0] and fault_fired[0] == 0 and leader_file_id[0] is not None:
                            try:
                                st = os.fstat(fd)
                            except OSError:
                                st = None
                            if st is not None and (st.st_dev, st.st_ino) == leader_file_id[0]:
                                fault_fired[0] += 1
                                raise OSError(errno.EIO, "injected leader.json os.read EIO during retirement")
                        return real_os_read(fd, n)

                    root_st = os.stat(root)
                    root_dir_id = (root_st.st_dev, root_st.st_ino)

                    def patched_os_open(path, flags, *args, **kwargs):
                        if case == "retire_os_open_eio" and in_retire[0] and fault_fired[0] == 0:
                            is_leader = False
                            dir_fd = kwargs.get("dir_fd")
                            if dir_fd is not None and str(path) == "leader.json":
                                try:
                                    dst = os.fstat(dir_fd)
                                    is_leader = (dst.st_dev, dst.st_ino) == root_dir_id
                                except OSError:
                                    is_leader = False
                            else:
                                try:
                                    is_leader = Path(path) == leader_json_path
                                except TypeError:
                                    is_leader = False
                            if is_leader:
                                fault_fired[0] += 1
                                raise OSError(errno.EIO, "injected leader.json os.open EIO during retirement")
                        return real_os_open(path, flags, *args, **kwargs)

                    def patched_write_leader(r, rec):
                        if case == "retire_write_eio" and in_retire[0] and fault_fired[0] == 0:
                            fault_fired[0] += 1
                            raise OSError(errno.EIO, "injected leader.json write EIO during retirement")
                        return real_write_leader(r, rec)

                    def make_leader(me, nodes, r, stop, transport, log):
                        ldr = sb.Leader(
                            me, nodes, root=r, stop=stop, transport=transport, log=log,
                            popen=fake_consumer_popen,
                            build=lambda t, s, l, o=None, **bk: StubGM(),
                            quiet=lambda *a: (True, []),
                            frontdesk=lambda: StubDesk(),
                            home=home, state_path=root / "server_state.json",
                            groups_store=root / "groups.json",
                            remote_state_path=root / "remote_state.json",
                            style_state_path=root / "group_style.json",
                            quiesce_timeout=3.0,
                        )
                        orig_retire = ldr._retire_leader_record

                        def wrapped_retire():
                            if leader_json_path.exists():
                                st_l = os.lstat(leader_json_path)
                                leader_file_id[0] = (st_l.st_dev, st_l.st_ino)
                            if case == "retire_unsafe_mode_0644":
                                os.chmod(leader_json_path, 0o644)
                            elif case == "retire_invalid_json":
                                sfx.secure_write_atomic(leader_json_path, b"{broken-json", mode=0o600, check_parent_private=True)
                            elif case == "retire_missing_file":
                                leader_json_path.unlink()
                            elif case == "retire_legacy_record":
                                sfx.secure_write_atomic(
                                    leader_json_path,
                                    json.dumps({"node": "n1", "epoch": "legacy-ep"}).encode("utf-8"),
                                    mode=0o600, check_parent_private=True,
                                )
                            elif case == "retire_valid_successor_active_not_overwritten":
                                succ_raw = (json.dumps({
                                    "version": sr.LEADER_VERSION,
                                    "node": "n2",
                                    "pid": os.getpid(),
                                    "epoch": "n2:999:succ-ep",
                                    "since": time.time(),
                                    "active": True,
                                }) + "\n").encode("utf-8")
                                sfx.secure_write_atomic(leader_json_path, succ_raw, mode=0o600, check_parent_private=True)
                                successor_bytes[0] = leader_json_path.read_bytes()
                            in_retire[0] = True
                            try:
                                return orig_retire()
                            finally:
                                in_retire[0] = False

                        ldr._retire_leader_record = wrapped_retire
                        ldr.route = lambda ev: first_event.set()
                        leader_box.append(ldr)
                        return ldr

                    try:
                        with patch.object(sb, "HERE", tmp_p), \
                             patch.object(sb.config, "SERVER_NODES", {"n1": "n1"}, create=True), \
                             patch.object(sb.config, "FRONTDESK_NODE", "n1", create=True), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(sb.Leader, "catch_up", lambda _s, since=None: None), \
                             patch.object(sb, "leader_lock", side_effect=track_lk), \
                             patch.object(os, "read", side_effect=patched_os_read), \
                             patch.object(os, "open", side_effect=patched_os_open), \
                             patch.object(sb, "_write_leader_record_under_fence", side_effect=patched_write_leader):
                            def _run_node():
                                node_rc_box.append(sb.run_node(
                                    "n1", root=root, stop=stop, log=lambda m: None,
                                    leader_factory=make_leader,
                                    relay_factory=lambda r, me, log=None: sr.Relay(
                                        r, me, nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                                        poll_every=0.01, kill_grace_s=0.1, log=log,
                                    ),
                                    bus=lambda: ("down", None),
                                    stop_own_bus=fake_stop_bus,
                                    heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                                ))

                            node_thread = threading.Thread(target=_run_node, daemon=True)
                            node_thread.start()
                            self.assertTrue(first_event.wait(5.0), f"{case}: leader must start and route first event")
                            child_pid = int(child_pid_file.read_text().strip())
                            stop.set()
                            node_thread.join(timeout=5.0)

                        self.assertFalse(node_thread.is_alive())
                        self.assertIn("gm_stop", cleaned)
                        self.assertIn("desk_stop", cleaned)
                        self.assertIn("bus_stop", cleaned)
                        self.assertFalse(_proc_alive(child_pid), "consumer must be reaped cleanly before retirement")
                        ldr = leader_box[0]

                        if case in ("retire_normal_success_idempotent", "retire_valid_successor_active_not_overwritten"):
                            self.assertEqual(node_rc_box, [0], f"{case}: clean shutdown must return rc=0")
                            self.assertFalse(ldr._claimed)
                            self.assertIsNone(ldr.transport.epoch)
                            self.assertTrue(ldr.quiesce(), f"{case}: repeated quiesce must remain idempotent True")
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                            if case == "retire_normal_success_idempotent":
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "retired")
                            else:
                                self.assertEqual(leader_json_path.read_bytes(), successor_bytes[0],
                                                 "successor leader.json must never be overwritten")
                                lst, rec, _ = sr.read_leader_status(root)
                                self.assertEqual((lst, rec["epoch"]), ("active", "n2:999:succ-ep"))
                        else:
                            if case in ("retire_os_read_eio", "retire_os_open_eio", "retire_write_eio"):
                                self.assertEqual(fault_fired, [1], f"{case}: targeted fault must fire strictly once")
                            self.assertEqual(node_rc_box, [1], f"{case}: unverified/failed retirement must fail node (rc=1)")
                            self.assertTrue(ldr._claimed, f"{case}: unconfirmed revocation must not clear _claimed")
                            self.assertIsNone(ldr.transport.epoch, f"{case}: local transport epoch must be cleared")
                            self.assertFalse(independent_process_can_lock(root / "leader.lock"),
                                             f"{case}: lifetime leader.lock must remain held on retirement failure")
                            with self.assertRaises(OSError):
                                ldr.quiesce()
                            if case in ("retire_os_read_eio", "retire_os_open_eio", "retire_write_eio"):
                                lst, _, _ = sr.read_leader_status(root)
                                self.assertEqual(lst, "active")
                    finally:
                        stop.set()
                        if node_thread is not None and node_thread.is_alive():
                            node_thread.join(timeout=5.0)
                        for p, g in spawned_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass
                        if (root / "leader.lock").exists():
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))


# ------------------------------------------------------------------ 6. Relay liveness & process-group reaping

class RelayLivenessAndProcessGroupReapingTests(unittest.TestCase):

    def test_three_state_owner_monitor_transient_grace_reset_and_immediate_confirmed_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared"
            owner = _make_active_leader(root, node="n1", epoch="ep-live")
            now = [1000.0]
            relay = sr.Relay(
                root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                frontdesk_node="n1", clock=lambda: now[0], mono_clock=lambda: now[0],
                poll_every=0.01, owner_check_every=5.0, kill_grace_s=0.1,
            )
            sr.write_heartbeat(root, "n1", now=now[0])

            # Healthy initially
            self.assertEqual(relay._check_owner_state(owner, has_epoch=True)[0], "healthy")

            # Confirmed loss cases (immediate): different epoch, retired tombstone, unsafe 0644 leader.json, stale heartbeat
            sfx.secure_write_atomic(root / "leader.json", json.dumps({
                "version": 1, "node": "n1", "pid": os.getpid(), "epoch": "ep-other", "since": now[0], "active": True,
            }).encode())
            self.assertEqual(relay._check_owner_state(owner, has_epoch=True)[0], "confirmed_loss")

            sfx.secure_write_atomic(root / "leader.json", json.dumps({
                "version": 1, "node": "n1", "pid": os.getpid(), "epoch": "ep-live",
                "since": now[0], "active": False, "retired_at": now[0],
            }).encode())
            self.assertEqual(relay._check_owner_state(owner, has_epoch=True)[0], "confirmed_loss")

            _write_private(root / "leader.json", json.dumps({
                "version": 1, "node": "n1", "pid": os.getpid(), "epoch": "ep-live", "since": now[0], "active": True,
            }).encode(), mode=0o644)
            self.assertEqual(relay._check_owner_state(owner, has_epoch=True)[0], "confirmed_loss")

            # Restore valid leader, then make heartbeat stale (>90s)
            _make_active_leader(root, node="n1", epoch="ep-live", now=now[0])
            sfx.secure_write_atomic(
                sr.node_dir(root, "n1") / "heartbeat.json",
                json.dumps({"node": "n1", "pid": os.getpid(), "at": now[0] - 200.0}).encode("utf-8"),
                mode=0o600,
            )
            self.assertEqual(relay._check_owner_state(owner, has_epoch=True)[0], "confirmed_loss")

            # Local dead PID -> immediate confirmed loss
            local_relay = sr.Relay(root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, clock=lambda: now[0])
            sfx.secure_write_atomic(
                sr.node_dir(root, "n1") / "heartbeat.json",
                json.dumps({"node": "n1", "pid": os.getpid(), "at": now[0]}).encode("utf-8"),
                mode=0o600,
            )
            with patch.object(sr.os, "kill", side_effect=ProcessLookupError):
                self.assertEqual(local_relay._check_owner_state(owner, has_epoch=True)[0], "confirmed_loss")

            # Exercise full 3-check transient grace + healthy reset inside _monitor_and_pump:
            # Sequence: unknown, unknown, healthy (resets!), unknown, unknown, unknown (3rd kills!)
            states = [
                ("unknown", "eio1"), ("unknown", "eio2"), ("healthy", ""),
                ("unknown", "eio3"), ("unknown", "eio4"), ("unknown", "eio5"),
            ]
            idx = [0]
            killed_at = []

            class FakeProc:
                pid = 99999

                def __init__(self):
                    self.alive = True
                    self.stdin = io.BytesIO()

                def poll(self):
                    return None if self.alive else -15

                def terminate(self):
                    self.alive = False

                def kill(self):
                    self.alive = False

                def wait(self, timeout=None):
                    self.alive = False
                    return -15

            def fake_check(o, *, has_epoch):
                st = states[min(idx[0], len(states) - 1)]
                idx[0] += 1
                return st

            def fake_kill(p, **kw):
                killed_at.append(idx[0])
                p.alive = False
                return True

            def tick_sleep(dt):
                now[0] += 5.0

            relay2 = sr.Relay(
                root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                mono_clock=lambda: now[0], sleep=tick_sleep, owner_check_every=5.0,
            )
            cdir = relay2.conns() / "c_grace"
            cdir.mkdir(mode=0o700)
            dfd = os.open(str(cdir), os.O_RDONLY)
            try:
                fp = FakeProc()
                with patch.object(relay2, "_check_owner_state", side_effect=fake_check), \
                     patch.object(sr, "_kill_group", side_effect=fake_kill):
                    relay2._monitor_and_pump(
                        fp, None, cdir, dfd,
                        {"owner": owner}, "watch",
                        has_epoch=True, exec_ceiling=None, in_offset=0,
                    )
                self.assertEqual(killed_at, [6], "must survive 2 unknowns, reset on healthy, and kill on 3rd consecutive unknown")
            finally:
                os.close(dfd)

    def test_term_ignoring_descendant_holding_pipes_is_killed_after_direct_child_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-reap")
            gc_pid_file = tmp_p / "grandchild.pid"

            # Direct child spawns a SIGTERM-ignoring grandchild inheriting stdout/stderr,
            # waits until grandchild has installed SIG_IGN and written its PID, then exits 0.
            parent_py = f"""
import os, signal, subprocess, sys, time
from pathlib import Path
gc_file = Path({str(gc_pid_file)!r})
subprocess.Popen([
    sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open({str(gc_pid_file)!r}, 'w').write(str(os.getpid())); "
    "print('grandchild_alive', flush=True); time.sleep(60)"
])
t0 = time.monotonic()
while time.monotonic() - t0 < 5.0 and not gc_file.exists():
    time.sleep(0.01)
time.sleep(0.05)
sys.exit(0)
"""
            relay = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", parent_py],
                poll_every=0.02, kill_grace_s=0.2,
            )
            stop = threading.Event()
            rth = threading.Thread(target=relay.serve, args=(stop,), daemon=True)
            rth.start()
            gc_pid = None
            try:
                c_stage = relay.conns() / ".tmp_c_reap"
                c = relay.conns() / "c_reap"
                c_stage.mkdir(mode=0o700)
                _write_private(c_stage / "spec.json", json.dumps({
                    "version": 1, "kind": "agent",
                    "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-reap"},
                }).encode())
                _write_private(c_stage / "in", b'{"op":"hello","mode":"probe"}\n')
                _write_private(c_stage / "in.eof", b"")
                c_stage.rename(c)

                # Without any kill marker, direct child exit must trigger PGID TERM->grace->KILL reaping
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not (c / "exit").exists():
                    time.sleep(0.02)
                self.assertTrue((c / "exit").exists(), "direct child exit must trigger automatic PGID reap")
                self.assertTrue(gc_pid_file.exists())
                gc_pid = int(gc_pid_file.read_text().strip())
                self.assertFalse(_proc_alive(gc_pid), "SIGTERM-ignoring grandchild must be killed by SIGKILL")
                self.assertEqual(json.loads((c / "exit").read_text())["rc"], 0)
                self.assertIn(b"grandchild_alive", (c / "out").read_bytes())
            finally:
                stop.set()
                rth.join(timeout=5.0)
                if gc_pid and _proc_alive(gc_pid):
                    os.kill(gc_pid, signal.SIGKILL)

    def test_relay_stop_and_injected_serve_exception_leave_no_live_children_or_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-clean")
            pid_file = tmp_p / "child.pid"
            sleeper = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); print('hi', flush=True); time.sleep(60)"

            # Case 1: Relay.serve() stop tears down running child and joins all workers
            relay = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", sleeper], poll_every=0.02, kill_grace_s=0.15,
            )
            stop = threading.Event()
            rth = threading.Thread(target=relay.serve, args=(stop,), daemon=True)
            rth.start()
            c1_stage = relay.conns() / ".tmp_c_stop"
            c1 = relay.conns() / "c_stop"
            c1_stage.mkdir(mode=0o700)
            _write_private(c1_stage / "spec.json", json.dumps({
                "version": 1, "kind": "agent", "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-clean"},
            }).encode())
            _write_private(c1_stage / "in", b'{"op":"hello","mode":"watch"}\n')
            c1_stage.rename(c1)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not pid_file.exists():
                time.sleep(0.02)
            self.assertTrue(pid_file.exists())
            child_pid = int(pid_file.read_text().strip())
            self.assertTrue(_proc_alive(child_pid))

            stop.set()
            rth.join(timeout=5.0)
            self.assertFalse(rth.is_alive())
            self.assertFalse(_proc_alive(child_pid))
            self.assertEqual(relay._workers, {})
            self.assertEqual(relay._procs, {})

            # Case 2: Injected exception inside _serve() still kills child & cleans up worker/procs
            pid_file2 = tmp_p / "child2.pid"
            sleeper2 = f"import os, time; open({str(pid_file2)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
            relay2 = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", sleeper2], poll_every=0.02, kill_grace_s=0.15,
            )
            c2 = relay2.conns() / "c_boom"
            c2.mkdir(mode=0o700)
            _write_private(c2 / "spec.json", json.dumps({
                "version": 1, "kind": "agent", "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-clean"},
            }).encode())
            _write_private(c2 / "in", b'{"op":"hello","mode":"watch"}\n')

            def boom_monitor(*a, **kw):
                # Wait briefly so child spawns and writes pid_file2
                t0 = time.monotonic()
                while time.monotonic() - t0 < 2.0 and not pid_file2.exists():
                    time.sleep(0.01)
                raise RuntimeError("injected monitor boom")

            with patch.object(relay2, "_monitor_and_pump", side_effect=boom_monitor):
                relay2._serve(c2.name)
            self.assertTrue((c2 / "exit").exists())
            self.assertEqual(json.loads((c2 / "exit").read_text())["rc"], 255)
            if pid_file2.exists():
                self.assertFalse(_proc_alive(int(pid_file2.read_text().strip())))
            self.assertEqual(relay2._procs, {})


# ------------------------------------------------------------------ 7. Pairing concurrency, rate limits & crash recovery

class PairingConcurrencyRateLimitsAndCrashRecoveryTests(unittest.TestCase):

    def test_independent_subprocesses_concurrent_same_code_commit_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(mode=0o700)
            code, rec = sp.issue(now=1700000000)
            cfg = home / ".config" / "lark-bridge"
            cfg.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg, 0o700)
            sfx.secure_write_atomic(cfg / "server-pairing.json", json.dumps(rec).encode())

            go_file = Path(tmp) / "go"
            worker_code = f"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, {str(HERE)!r})
import _bootstrap
import server_pairing as sp

sender, chat = sys.argv[1], sys.argv[2]
go = Path({str(go_file)!r})
while not go.exists():
    time.sleep(0.005)
desk = sp.Desk(home=Path({str(home)!r}), clock=lambda: 1700000010)
out, reply, owner = desk.check_with_owner(sender, chat, {code!r})
print(json.dumps({{"sender": sender, "out": out, "owner": owner}}))
"""
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, f"ou_racer{i}", f"oc_chat{i}"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for i in range(4)
            ]
            time.sleep(0.1)
            go_file.write_text("start")
            results = []
            for p in procs:
                out_s, err_s = p.communicate(timeout=10.0)
                self.assertEqual(p.returncode, 0, err_s)
                results.append(json.loads(out_s.strip()))

            paired = [r for r in results if r["out"] == "paired"]
            already = [r for r in results if r["out"] == "already_paired"]
            self.assertEqual(len(paired), 1, results)
            self.assertEqual(len(already), 3, results)
            winner = paired[0]["owner"]
            for r in already:
                self.assertEqual(r["owner"], winner)
            self.assertEqual(sp.read_owner(home), winner)
            self.assertFalse((cfg / "server-pairing.json").exists())

    def test_per_sender_global_window_restart_clock_and_storage_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(mode=0o700)
            cfg = home / ".config" / "lark-bridge"
            cfg.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg, 0o700)

            t = [1700000000]
            code, rec = sp.issue(now=t[0])
            wrong = "00000000" if code != "00000000" else "99999999"
            sfx.secure_write_atomic(cfg / "server-pairing.json", json.dumps(rec).encode())

            desk = sp.Desk(home=home, clock=lambda: t[0])

            # 1. Stranger makes 5 wrong guesses spaced 10s apart
            for i in range(5):
                t[0] = 1700000000 + i * 10
                out, _, _ = desk.check_with_owner("ou_stranger", "oc_s", wrong)
                self.assertEqual(out, "wrong")
            # 6th try by same stranger does NOT consume global attempt
            t[0] = 1700000060
            out6, _, _ = desk.check_with_owner("ou_stranger", "oc_s", wrong)
            self.assertEqual(out6, "wrong")
            saved = json.loads((cfg / "server-pairing.json").read_text())
            self.assertEqual(saved["attempts"], 5)
            # Raw sender IDs MUST NOT appear in either ledger
            self.assertNotIn("ou_stranger", (cfg / "server-pairing.json").read_text())
            self.assertNotIn("ou_stranger", (cfg / "server-pairing-rate.json").read_text())

            # Owner's correct code STILL succeeds (test with a fresh copy before continuing global tests)
            # First verify restart persistence on a new Desk instance
            desk2 = sp.Desk(home=home, clock=lambda: t[0])
            # Backward clock suppresses replies and never grants new window
            t[0] = 1700000005  # earlier than last_attempt (1700000040)
            out_back, rep_back, _ = desk2.check_with_owner("ou_other1", "oc_o1", wrong)
            self.assertEqual(out_back, "wrong")
            self.assertIsNone(rep_back, "backward clock must suppress reply")

            # Advance forward to fresh window and test 10/60s global window cap
            t[0] = 1700000120  # window 2
            for i in range(10):
                out_w, _, _ = desk2.check_with_owner(f"ou_rot_{i}", "oc_r", wrong)
                self.assertEqual(out_w, "wrong")
            # 11th sender in same 60s window rejected without consuming attempt
            saved_before = json.loads((cfg / "server-pairing.json").read_text())
            self.assertEqual(saved_before["window_attempts"], 10)
            out_cap, _, _ = desk2.check_with_owner("ou_rot_extra", "oc_r", wrong)
            self.assertEqual(out_cap, "wrong")
            self.assertEqual(json.loads((cfg / "server-pairing.json").read_text())["attempts"], saved_before["attempts"])

            # Push global attempts up to 49 across subsequent 60s windows, then 50th attempt with correct code succeeds!
            sender_idx = 100
            win = 3
            while json.loads((cfg / "server-pairing.json").read_text())["attempts"] < 49:
                t[0] = 1700000000 + win * 60
                for _ in range(10):
                    if json.loads((cfg / "server-pairing.json").read_text())["attempts"] >= 49:
                        break
                    desk2.check_with_owner(f"ou_fill_{sender_idx}", "oc_f", wrong)
                    sender_idx += 1
                win += 1

            # 50th admitted comparison in next window succeeds for owner!
            t[0] = 1700000000 + win * 60
            out_win, _, owner_id = desk2.check_with_owner("ou_realowner", "oc_realchat", code)
            self.assertEqual(out_win, "paired")
            self.assertEqual(owner_id, "ou_realowner")

            # Also verify rate-file sender storage cap (<=64) on non-code messages
            home2 = Path(tmp) / "home2"
            home2.mkdir(mode=0o700)
            cfg2 = home2 / ".config" / "lark-bridge"
            cfg2.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg2, 0o700)
            t2 = [1700000000]
            _, rec2 = sp.issue(now=t2[0])
            sfx.secure_write_atomic(cfg2 / "server-pairing.json", json.dumps(rec2).encode())
            d_cap = sp.Desk(home=home2, clock=lambda: t2[0])
            for i in range(80):
                t2[0] = 1700000000 + (i // 10) * 60
                d_cap.check_with_owner(f"ou_spam_{i}", "oc_sp", "not-a-code")
            rate_obj = json.loads((cfg2 / "server-pairing-rate.json").read_text())
            self.assertLessEqual(len(rate_obj["senders"]), 64)

    def test_crash_injection_before_owner_write_after_owner_write_and_unsafe_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir(mode=0o700)
            cfg = home / ".config" / "lark-bridge"
            cfg.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg, 0o700)

            code, rec = sp.issue(now=1700000000)
            sfx.secure_write_atomic(cfg / "server-pairing.json", json.dumps(rec).encode())

            # 1. Crash BEFORE owner write: attempt is persisted, no owner written, code still live
            desk_pre = sp.Desk(
                home=home, clock=lambda: 1700000010,
                before_owner_write=lambda: (_ for _ in ()).throw(RuntimeError("crash before owner")),
            )
            with self.assertRaises(RuntimeError):
                desk_pre.check_with_owner("ou_owner1", "oc_c1", code)
            self.assertEqual(sp.read_owner_status(home)[0], "missing")
            self.assertTrue((cfg / "server-pairing.json").exists())
            self.assertEqual(json.loads((cfg / "server-pairing.json").read_text())["attempts"], 1)

            # 2. Crash AFTER owner write (before code unlink): owner committed, residual code still exists
            desk_post = sp.Desk(
                home=home, clock=lambda: 1700000025,
                after_owner_write=lambda: (_ for _ in ()).throw(RuntimeError("crash after owner")),
            )
            with self.assertRaises(RuntimeError):
                desk_post.check_with_owner("ou_owner1", "oc_c1", code)
            self.assertEqual(sp.read_owner_status(home)[0], "ok")
            self.assertTrue((cfg / "server-pairing.json").exists())

            # Next check by a competing sender MUST recover committed owner (ou_owner1), remove residual code,
            # and NEVER assign competing sender as owner!
            desk_rec = sp.Desk(home=home, clock=lambda: 1700000040)
            out, _, committed = desk_rec.check_with_owner("ou_competitor", "oc_c2", code)
            self.assertEqual(out, "already_paired")
            self.assertEqual(committed, "ou_owner1")
            self.assertEqual(sp.read_owner(home), "ou_owner1")
            self.assertFalse((cfg / "server-pairing.json").exists())

            # 3. Unsafe residual code file with valid owner: left untouched & reported without reopening pairing
            _write_private(cfg / "server-pairing.json", b'{"fake":1}', mode=0o644)
            cleanup_ok, cleanup_status = sp.cleanup_residual_code(home)
            self.assertFalse(cleanup_ok)
            self.assertEqual(cleanup_status, "residual_code_unsafe")
            self.assertTrue((cfg / "server-pairing.json").exists())
            # remote_agent.pairing_setup also refuses to overwrite existing valid owner
            ps_res = ra.pairing_setup(str(home), rec)
            self.assertFalse(ps_res["ok"])
            self.assertEqual(ps_res["reason"], "already_paired")

            # 4. Unsafe existing owner blocks both issuance and acceptance
            _write_private(cfg / "server-owner.json", b"{corrupt", mode=0o600)
            self.assertEqual(install_linux.owner_status(home)[0], "invalid")
            self.assertFalse(install_linux.paired(home))
            ps_bad = ra.pairing_setup(str(home), rec)
            self.assertFalse(ps_bad["ok"])
            self.assertTrue(ps_bad["reason"].startswith("owner_file_"))
            out_bad, _, _ = desk_rec.check_with_owner("ou_any", "oc_any", code)
            self.assertEqual(out_bad, "security_error")

    def test_pairing_exact_1800s_validity_boundaries_and_legacy_migration_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Exact 1800s version-1 record: valid at +1799s, expired at +1800s and +1801s
            for check_offset, expect_outcome in [(1799, "paired"), (1800, "wrong"), (1801, "wrong")]:
                home = base / f"exact_{check_offset}"
                home.mkdir(mode=0o700)
                code, rec = sp.issue(now=10000)
                self.assertEqual(rec["expires"] - rec["issued_at"], 1800)
                res = ra.pairing_setup(str(home), rec, now=10000)
                self.assertTrue(res["ok"], res)
                desk = sp.Desk(home=home, clock=lambda off=check_offset: 10000 + off)
                out, _, owner = desk.check_with_owner("ou_owner1", "oc_chat1", code)
                self.assertEqual(out, expect_outcome, check_offset)
                if expect_outcome == "paired":
                    self.assertEqual(owner, "ou_owner1")

            # 2. Version-1 records with lifetime != 1800 (1799, 1801, 3600) rejected by BOTH issuer and reader
            for bad_delta in (1799, 1801, 3600):
                home = base / f"bad_delta_{bad_delta}"
                home.mkdir(mode=0o700)
                code, rec = sp.issue(now=10000)
                tampered = dict(rec, expires=10000 + bad_delta)
                res = ra.pairing_setup(str(home), tampered, now=10000)
                self.assertFalse(res["ok"], bad_delta)
                self.assertEqual(res["reason"], "bad_input", bad_delta)

                # Even if written directly to disk, Desk must reject as security_error
                cfg = home / ".config" / "lark-bridge"
                cfg.mkdir(parents=True, exist_ok=True)
                os.chmod(cfg, 0o700)
                sfx.secure_write_atomic(cfg / "server-pairing.json", json.dumps(tampered).encode())
                desk = sp.Desk(home=home, clock=lambda: 10010)
                out, _, owner = desk.check_with_owner("ou_owner1", "oc_chat1", code)
                self.assertEqual(out, "security_error", bad_delta)
                self.assertIsNone(owner)

            # 3. Version-1 record missing issued_at rejected by pairing_setup
            home_no_iss = base / "no_issued_at"
            home_no_iss.mkdir(mode=0o700)
            _, rec_v1 = sp.issue(now=10000)
            rec_missing = {k: v for k, v in rec_v1.items() if k != "issued_at"}
            self.assertEqual(ra.pairing_setup(str(home_no_iss), rec_missing, now=10000)["reason"], "bad_input")

            # 4. Legacy 4-field migration preserves original expiry & attempts without extending lifetime
            home_leg = base / "legacy"
            home_leg.mkdir(mode=0o700)
            cfg_leg = home_leg / ".config" / "lark-bridge"
            cfg_leg.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg_leg, 0o700)
            code_l, rec_l = sp.issue(now=10000)
            legacy_rec = {"salt": rec_l["salt"], "hash": rec_l["hash"], "expires": 11500, "attempts": 2}
            sfx.secure_write_atomic(cfg_leg / "server-pairing.json", json.dumps(legacy_rec).encode())
            # Rejected if trying to pair at 11500 (expired) even though issued_at derived = 9700
            desk_exp = sp.Desk(home=home_leg, clock=lambda: 11500)
            self.assertEqual(desk_exp.check_with_owner("ou_owner1", "oc_chat1", code_l)[0], "wrong")
            # Accepted before original expiry (11499), preserving attempts before increment
            desk_ok = sp.Desk(home=home_leg, clock=lambda: 11499)
            out_l, _, owner_l = desk_ok.check_with_owner("ou_owner1", "oc_chat1", code_l)
            self.assertEqual(out_l, "paired")
            self.assertEqual(owner_l, "ou_owner1")

            # Legacy input with >1800s remaining (>now+1805) rejected by both pairing_setup and Desk
            home_leg_bad = base / "legacy_bad"
            home_leg_bad.mkdir(mode=0o700)
            self.assertEqual(
                ra.pairing_setup(
                    str(home_leg_bad),
                    {"salt": rec_l["salt"], "hash": rec_l["hash"], "expires": 13600},
                    now=10000,
                )["reason"],
                "bad_input",
            )
            cfg_lb = home_leg_bad / ".config" / "lark-bridge"
            cfg_lb.mkdir(parents=True, exist_ok=True)
            os.chmod(cfg_lb, 0o700)
            sfx.secure_write_atomic(
                cfg_lb / "server-pairing.json",
                json.dumps({"salt": rec_l["salt"], "hash": rec_l["hash"], "expires": 13600, "attempts": 0}).encode(),
            )
            self.assertEqual(
                sp.Desk(home=home_leg_bad, clock=lambda: 10000).check_with_owner("ou_owner1", "oc_chat1", code_l)[0],
                "security_error",
            )

    def test_standalone_linux_wording_never_requires_mac_or_claims_pair_changes_owner(self):
        self.assertIn("python3 install.py --platform linux --pair", sp.NEUTRAL)
        self.assertNotIn("Mac 终端", sp.NOT_PAIRED)
        self.assertIn("安装终端中显示的 8 位配对码", sp.NOT_PAIRED)
        src = (ROUTER / "install_linux.py").read_text(encoding="utf-8")
        self.assertNotIn("换个主人", src)
        self.assertNotIn("重置主人", src)


# ------------------------------------------------------------------ 8. Unified runtime supervision, backpressure, PGID & pump errors

class UnifiedRuntimeSupervisionTests(unittest.TestCase):

    @staticmethod
    def _make_store_files_payload(total_bytes: int = 1024 * 1024) -> bytes:
        blob = b"A" * total_bytes
        hello = {
            "op": "hello", "mode": "store_files", "day": "20261129",
            "files": [{
                "name": "big.bin", "size": len(blob),
                "sha256": hashlib.sha256(blob).hexdigest(),
                "kind": "file", "shown": "big.bin",
            }],
        }
        return (json.dumps(hello, separators=(",", ":")) + "\n").encode("utf-8") + blob

    @staticmethod
    def _make_watch_child_code(pid_path: Path, log_path: Path, *, expect_bootstrap: bool) -> str:
        """Fake watch child that consumes binary remote.payload() bootstrap (header, length,
        SHA-256, zlib) when running on gateway ssh, validates the JSON hello line, and only
        then emits ready and processes ping/watch frames."""
        return f"""
import hashlib, json, os, sys, time, zlib
open({str(pid_path)!r}, 'w').write(str(os.getpid()))
r = sys.stdin.buffer
if {bool(expect_bootstrap)!r}:
    hdr = r.readline().split()
    if len(hdr) != 3 or hdr[0] != b'LARKAGENT1' or not hdr[1].isdigit():
        sys.stderr.write('bad_bootstrap_header\\n'); sys.stderr.flush(); sys.exit(3)
    size = int(hdr[1])
    buf = bytearray()
    while len(buf) < size:
        chunk = r.read(size - len(buf))
        if not chunk:
            sys.stderr.write('short_bootstrap\\n'); sys.stderr.flush(); sys.exit(3)
        buf.extend(chunk)
    blob = bytes(buf)
    if hashlib.sha256(blob).hexdigest().encode() != hdr[2]:
        sys.stderr.write('bad_bootstrap_sha\\n'); sys.stderr.flush(); sys.exit(3)
    try:
        zlib.decompress(blob)
    except Exception:
        sys.stderr.write('bad_bootstrap_zlib\\n'); sys.stderr.flush(); sys.exit(3)
hello_raw = r.readline()
if not hello_raw:
    sys.stderr.write('missing_hello\\n'); sys.stderr.flush(); sys.exit(4)
hello_obj = json.loads(hello_raw.decode('utf-8'))
if hello_obj.get('op') != 'hello' or hello_obj.get('mode') != 'watch':
    sys.stderr.write('bad_hello\\n'); sys.stderr.flush(); sys.exit(5)
sys.stdout.write(json.dumps({{"ev": "hello", "bootstrap": {bool(expect_bootstrap)!r}, "label": hello_obj.get("label")}}) + "\\n")
sys.stdout.flush()
while True:
    raw = r.readline()
    if not raw:
        break
    line = raw.decode('utf-8')
    obj = json.loads(line)
    with open({str(log_path)!r}, 'a', encoding='utf-8') as f:
        f.write(line)
        f.flush()
    if obj.get('op') == 'ping':
        sys.stdout.write('{{"ev":"pong"}}\\n')
        sys.stdout.flush()
time.sleep(30)
"""

    @staticmethod
    def _kill_pgid_best_effort(pid: int):
        if not pid or pid <= 1:
            return
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def test_local_watch_freezes_admitted_owner_and_monitors_idle_ping_transient_and_epoch_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-old")

            log_path = tmp_p / "watch_seen.log"
            pid_path = tmp_p / "watch_child.pid"
            real_popen = subprocess.Popen

            def make_watch_popen(expect_bootstrap: bool):
                code = self._make_watch_child_code(pid_path, log_path, expect_bootstrap=expect_bootstrap)
                return lambda argv, **kw: real_popen([sys.executable, "-c", code], **kw)

            # 1. Mutating Transport.epoch after admission CANNOT authorize a frame on an old watch connection
            for target_kind, target_name in [("agent", "n1"), ("ssh", "ext1")]:
                with self.subTest(epoch_tamper=target_kind):
                    log_path.unlink(missing_ok=True)
                    pid_path.unlink(missing_ok=True)
                    _make_active_leader(root, node="n1", epoch="ep-old")
                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-old", local_popen=make_watch_popen(target_kind == "ssh"),
                        poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.15,
                    )
                    proc = tr.popen(remote.command(target_name))
                    child_pid = None
                    try:
                        proc.stdin.write(json.dumps({"op": "hello", "mode": "watch", "label": target_name}).encode() + b"\n")
                        ready_line = proc.stdout.readline()
                        if not ready_line:
                            self.fail(f"missing ready line; stderr={proc.stderr.read()!r}")
                        ready_obj = json.loads(ready_line.decode("utf-8"))
                        self.assertEqual(ready_obj["ev"], "hello")
                        self.assertEqual(ready_obj["bootstrap"], target_kind == "ssh")
                        child_pid = int(pid_path.read_text().strip())
                        self.assertTrue(_proc_alive(child_pid))

                        # Verify connection stays healthy and error-free under healthy owner BEFORE switching epoch
                        proc.stdin.write(b'{"op":"ping"}\n')
                        pong_line = proc.stdout.readline()
                        self.assertEqual(json.loads(pong_line.decode("utf-8"))["ev"], "pong")
                        time.sleep(0.08)
                        self.assertIsNone(proc.poll(), "healthy watch connection must stay alive")
                        self.assertTrue(_proc_alive(child_pid))

                        # Leader changes to ep-new AND caller mutates tr.epoch to ep-new
                        _make_active_leader(root, node="n1", epoch="ep-new")
                        tr.epoch = "ep-new"

                        # Side-effect screen frame MUST be rejected against frozen ep-old and terminate old child
                        proc.stdin.write(b'{"op":"screen","sid":"s1","req":"r1"}\n')
                        rc = proc.wait(timeout=4.0)
                        err_out = proc.stderr.read()
                        self.assertNotEqual(rc, 0)
                        self.assertEqual(err_out, b"", f"unexpected child stderr: {err_out!r}")
                        self.assertFalse(_proc_alive(child_pid))
                        seen_txt = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
                        self.assertIn('"ping"', seen_txt)
                        self.assertNotIn('"screen"', seen_txt)
                    finally:
                        proc.kill()
                        try:
                            proc.wait(timeout=4.0)
                        except Exception:
                            pass
                        if child_pid:
                            self._kill_pgid_best_effort(child_pid)
                        for s in (proc.stdout, proc.stderr):
                            s.close()

            # 2. Idle local watch AND ping-only local watch terminated on leader retire, unsafe heartbeat & epoch switch
            for scenario in ("idle_retired", "ping_unsafe_heartbeat", "ssh_idle_epoch_switch"):
                with self.subTest(monitor=scenario):
                    log_path.unlink(missing_ok=True)
                    pid_path.unlink(missing_ok=True)
                    _make_active_leader(root, node="n1", epoch="ep-watch")
                    is_ssh = scenario.startswith("ssh_")
                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-watch", local_popen=make_watch_popen(is_ssh),
                        poll_every=0.01, owner_check_every=0.05, kill_grace_s=0.15,
                    )
                    tgt = "ext1" if is_ssh else "n1"
                    proc = tr.popen(remote.command(tgt))
                    child_pid = None
                    try:
                        proc.stdin.write(json.dumps({"op": "hello", "mode": "watch", "label": tgt}).encode() + b"\n")
                        ready_obj = json.loads(proc.stdout.readline().decode("utf-8"))
                        self.assertEqual(ready_obj["ev"], "hello")
                        self.assertEqual(ready_obj["bootstrap"], is_ssh)
                        child_pid = int(pid_path.read_text().strip())

                        # Assert healthy liveness across multiple owner checks BEFORE mutating owner state
                        proc.stdin.write(b'{"op":"ping"}\n')
                        self.assertEqual(json.loads(proc.stdout.readline().decode("utf-8"))["ev"], "pong")
                        time.sleep(0.14)
                        self.assertIsNone(proc.poll(), "connection must stay alive while owner is healthy")
                        self.assertTrue(_proc_alive(child_pid))

                        if scenario == "ping_unsafe_heartbeat":
                            proc.stdin.write(b'{"op":"ping"}\n')
                            os.chmod(sr.node_dir(root, "n1") / "heartbeat.json", 0o644)
                        elif scenario == "idle_retired":
                            sfx.secure_write_atomic(root / "leader.json", json.dumps({
                                "version": 1, "node": "n1", "pid": os.getpid(), "epoch": "ep-watch",
                                "since": time.time(), "active": False, "retired_at": time.time(),
                            }).encode())
                        else:
                            _make_active_leader(root, node="n1", epoch="ep-other")
                        rc = proc.wait(timeout=4.0)
                        err_out = proc.stderr.read()
                        self.assertNotEqual(rc, 0)
                        self.assertEqual(err_out, b"", f"unexpected child stderr: {err_out!r}")
                        self.assertFalse(_proc_alive(child_pid))
                    finally:
                        proc.kill()
                        try:
                            proc.wait(timeout=4.0)
                        except Exception:
                            pass
                        if child_pid:
                            self._kill_pgid_best_effort(child_pid)
                        for s in (proc.stdout, proc.stderr):
                            s.close()

            # 3. Local watch survives 2 transient unknowns, resets on healthy, terminates on 3rd consecutive unknown
            _make_active_leader(root, node="n1", epoch="ep-grace")
            log_path.unlink(missing_ok=True)
            pid_path.unlink(missing_ok=True)
            real_read_leader = sr.read_leader_status
            seq = [
                ("unreadable", None, "eio1"),
                ("unreadable", None, "eio2"),
                "healthy",
                ("unreadable", None, "eio3"),
                ("unreadable", None, "eio4"),
                ("unreadable", None, "eio5"),
            ]
            calls = [0]
            admitted_done = [False]

            def flaky_leader(r):
                if not admitted_done[0]:
                    return real_read_leader(r)
                i = calls[0]
                calls[0] += 1
                item = seq[min(i, len(seq) - 1)]
                return real_read_leader(r) if item == "healthy" else item

            tr_g = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-grace", local_popen=make_watch_popen(False),
                poll_every=0.01, owner_check_every=0.04, kill_grace_s=0.15,
            )
            with patch.object(sr, "read_leader_status", side_effect=flaky_leader):
                proc_g = tr_g.popen(remote.command("n1"))
                child_pid = None
                try:
                    proc_g.stdin.write(b'{"op":"hello","mode":"watch","label":"n1"}\n')
                    self.assertEqual(json.loads(proc_g.stdout.readline().decode("utf-8"))["ev"], "hello")
                    child_pid = int(pid_path.read_text().strip())
                    admitted_done[0] = True
                    rc_g = proc_g.wait(timeout=4.0)
                    self.assertNotEqual(rc_g, 0)
                    self.assertFalse(_proc_alive(child_pid))
                    self.assertGreaterEqual(calls[0], 6, "must survive 2 unknowns, reset on healthy, kill on 3rd unknown")
                finally:
                    proc_g.kill()
                    try:
                        proc_g.wait(timeout=4.0)
                    except Exception:
                        pass
                    if child_pid:
                        self._kill_pgid_best_effort(child_pid)
                    for s in (proc_g.stdout, proc_g.stderr):
                        s.close()

            # 4. Local Transport.run and Transport.gate_command also run ongoing 3-state owner monitoring
            _make_active_leader(root, node="n1", epoch="ep-run-old")
            run_pid = tmp_p / "run_child.pid"
            sleep_code = f"import os, time; open({str(run_pid)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
            tr_r = sr.Transport(
                root, "n1", ["n1"], gateways={"ext1": "n1"},
                owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                epoch="ep-run-old",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", sleep_code], **kw),
                poll_every=0.01, owner_check_every=0.05, kill_grace_s=0.15,
            )

            def switch_leader_once_started(pfile: Path):
                t0 = time.monotonic()
                while time.monotonic() - t0 < 3.0 and not pfile.exists():
                    time.sleep(0.01)
                _make_active_leader(root, node="n1", epoch="ep-run-new")
                tr_r.epoch = "ep-run-new"

            sw_th = threading.Thread(target=switch_leader_once_started, args=(run_pid,), daemon=True)
            sw_th.start()
            res_run = tr_r.run(
                remote.command("n1"),
                input=b'{"op":"hello","mode":"make_test","name":"t1"}\n',
                timeout=10.0,
            )
            sw_th.join(timeout=3.0)
            self.assertEqual(res_run.returncode, 125)
            self.assertIn(b"owner_lost", res_run.stderr)
            self.assertFalse(_proc_alive(int(run_pid.read_text().strip())))

            # Same check for local Transport.gate_command("status")
            _make_active_leader(root, node="n1", epoch="ep-gate-old")
            tr_r.epoch = "ep-gate-old"
            run_pid.unlink(missing_ok=True)
            sw_th2 = threading.Thread(target=switch_leader_once_started, args=(run_pid,), daemon=True)
            sw_th2.start()
            with patch.object(access_gate, "command", return_value=["/bin/true", "status"]):
                res_gate = tr_r.gate_command("status", timeout=10.0)
            sw_th2.join(timeout=3.0)
            self.assertEqual(res_gate.returncode, 125)
            self.assertIn(b"owner_lost", res_gate.stderr)
            self.assertFalse(_proc_alive(int(run_pid.read_text().strip())))

    def test_stdin_backpressure_never_blocks_cancel_timeout_or_owner_loss_local_and_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-bp")
            payload_1m = self._make_store_files_payload(1024 * 1024)
            pid_file = tmp_p / "nonreader.pid"
            nonreader_code = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
            real_popen = subprocess.Popen

            def nonreader_popen(argv, **kw):
                return real_popen([sys.executable, "-c", nonreader_code], **kw)

            # 1. Local deferred popen (direct agent & gateway ssh): 1 MiB store_files -> close & kill never block
            for tgt in ("n1", "ext1"):
                with self.subTest(local_popen_backpressure=tgt):
                    pid_file.unlink(missing_ok=True)
                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch=None, local_popen=nonreader_popen,
                        poll_every=0.01, kill_grace_s=0.15,
                    )
                    proc = tr.popen(remote.command(tgt))
                    try:
                        proc.stdin.write(payload_1m)
                        t0 = time.monotonic()
                        proc.stdin.close()
                        self.assertLess(time.monotonic() - t0, 1.0, "stdin.close must not block on child pipe")
                        deadline = time.monotonic() + 3.0
                        while time.monotonic() < deadline and not pid_file.exists():
                            time.sleep(0.01)
                        self.assertTrue(pid_file.exists())
                        child_pid = int(pid_file.read_text().strip())

                        t1 = time.monotonic()
                        proc.kill()
                        self.assertLess(time.monotonic() - t1, 1.0, "kill must not block on stdin write lock")
                        rc = proc.wait(timeout=4.0)
                        self.assertNotEqual(rc, 0)
                        self.assertFalse(_proc_alive(child_pid))
                        self.assertFalse(proc._writer._thread.is_alive())
                    finally:
                        for s in (proc.stdout, proc.stderr):
                            s.close()

            # 2. Local deferred popen & Transport.run execution ceiling starts at launch even while stdin is blocked
            pid_file.unlink(missing_ok=True)
            tr_to = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch=None, local_popen=nonreader_popen, poll_every=0.01, kill_grace_s=0.15,
            )
            with patch.dict(sr.EXEC_CEILINGS, {"store_files": 0.2}):
                proc_to = tr_to.popen(remote.command("n1"))
                try:
                    proc_to.stdin.write(payload_1m)
                    proc_to.stdin.close()
                    rc_to = proc_to.wait(timeout=4.0)
                    self.assertNotEqual(rc_to, 0)
                    self.assertFalse(_proc_alive(int(pid_file.read_text().strip())))
                finally:
                    for s in (proc_to.stdout, proc_to.stderr):
                        s.close()

            pid_file.unlink(missing_ok=True)
            with self.assertRaises(subprocess.TimeoutExpired):
                tr_to.run(remote.command("n1"), input=payload_1m, timeout=0.2)
            self.assertFalse(_proc_alive(int(pid_file.read_text().strip())))

            # 3. Shared Relay (direct agent & gateway ssh): 1 MiB store_files + kill & ceiling never block monitor
            for kind, tgt in [("agent", "n1"), ("ssh", "ext1")]:
                with self.subTest(relay_backpressure=kind):
                    pid_file.unlink(missing_ok=True)
                    relay = sr.Relay(
                        root, "n1", nodes=["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        popen=nonreader_popen, poll_every=0.01, kill_grace_s=0.15,
                    )
                    stop = threading.Event()
                    rth = threading.Thread(target=relay.serve, args=(stop,), daemon=True)
                    rth.start()
                    try:
                        c_stage = relay.conns() / f".tmp_bp_{kind}"
                        c = relay.conns() / f"bp_{kind}"
                        c_stage.mkdir(mode=0o700)
                        spec = {
                            "version": 1, "kind": kind,
                            "owner": {"node": "n1", "pid": os.getpid(), "epoch": None},
                        }
                        if kind == "ssh":
                            spec["target"] = tgt
                        _write_private(c_stage / "spec.json", json.dumps(spec).encode())
                        _write_private(c_stage / "in", payload_1m)
                        _write_private(c_stage / "in.eof", b"")
                        c_stage.rename(c)

                        deadline = time.monotonic() + 4.0
                        while time.monotonic() < deadline and not pid_file.exists():
                            time.sleep(0.01)
                        self.assertTrue(pid_file.exists())
                        child_pid = int(pid_file.read_text().strip())

                        # Trigger kill marker while 1 MiB stdin pipe is blocked -> must kill & emit exit promptly
                        _write_private(c / "kill", b"")
                        deadline = time.monotonic() + 4.0
                        while time.monotonic() < deadline and not (c / "exit").exists():
                            time.sleep(0.02)
                        self.assertTrue((c / "exit").exists())
                        self.assertNotEqual(json.loads((c / "exit").read_text())["rc"], 0)
                        self.assertFalse(_proc_alive(child_pid))
                    finally:
                        stop.set()
                        rth.join(timeout=5.0)
                        self.assertFalse(rth.is_alive())
                        self.assertEqual(relay._workers, {})

            # 4. Shared Relay watch flooded with continuous frames to non-reading child still honors kill promptly
            pid_file.unlink(missing_ok=True)
            relay_w = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                popen=nonreader_popen, poll_every=0.01, kill_grace_s=0.15,
            )
            stop_w = threading.Event()
            rth_w = threading.Thread(target=relay_w.serve, args=(stop_w,), daemon=True)
            rth_w.start()
            try:
                cs = relay_w.conns() / ".tmp_bp_watch"
                cw = relay_w.conns() / "bp_watch"
                cs.mkdir(mode=0o700)
                _write_private(cs / "spec.json", json.dumps({
                    "version": 1, "kind": "agent",
                    "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-bp"},
                }).encode())
                # Hello + 300 valid ping frames (overflowing bounded async writer queue!)
                flood = b'{"op":"hello","mode":"watch","label":"n1"}\n' + (b'{"op":"ping"}\n' * 300)
                _write_private(cs / "in", flood)
                cs.rename(cw)
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and not (cw / "exit").exists():
                    time.sleep(0.02)
                self.assertTrue((cw / "exit").exists())
                self.assertNotEqual(json.loads((cw / "exit").read_text())["rc"], 0)
                if pid_file.exists():
                    self.assertFalse(_proc_alive(int(pid_file.read_text().strip())))
            finally:
                stop_w.set()
                rth_w.join(timeout=5.0)

    def test_local_run_gate_and_deferred_popen_reap_process_groups_and_grandchildren(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-pgid")
            real_popen = subprocess.Popen

            # Subcase A: Parent alive with TERM-ignoring grandchild -> Transport.run & gate_command timeout kill both
            for is_gate in (False, True):
                with self.subTest(timeout_with_grandchild=("gate" if is_gate else "run")):
                    p_file = tmp_p / f"p_{is_gate}.pid"
                    gc_file = tmp_p / f"gc_{is_gate}.pid"
                    script = f"""
import os, signal, subprocess, sys, time
open({str(p_file)!r}, 'w').write(str(os.getpid()))
subprocess.Popen([
    sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open({str(gc_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
])
time.sleep(60)
"""
                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-pgid",
                        local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", script], **kw),
                        poll_every=0.01, kill_grace_s=0.15,
                    )
                    if is_gate:
                        with patch.object(access_gate, "command", return_value=["/bin/true", "status"]):
                            with self.assertRaises(subprocess.TimeoutExpired):
                                tr.gate_command("status", timeout=0.25)
                    else:
                        with self.assertRaises(subprocess.TimeoutExpired):
                            tr.run(remote.command("n1"), input=b'{"op":"hello","mode":"probe"}\n', timeout=0.25)
                    self.assertFalse(_proc_alive(int(p_file.read_text().strip())))
                    if gc_file.exists():
                        self.assertFalse(_proc_alive(int(gc_file.read_text().strip())))

            # Subcase B: Deferred popen where parent exits 0 while TERM-ignoring grandchild holds stdout/stderr open
            # (NO shortened ceiling — direct child exit alone must trigger immediate PGID reaping!)
            gc_hold = tmp_p / "gc_hold.pid"
            hold_script = f"""
import os, signal, subprocess, sys, time
from pathlib import Path
gc_file = Path({str(gc_hold)!r})
subprocess.Popen([
    sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open({str(gc_hold)!r}, 'w').write(str(os.getpid())); "
    "print('holding', flush=True); time.sleep(60)"
])
t0 = time.monotonic()
while time.monotonic() - t0 < 5.0 and not gc_file.exists():
    time.sleep(0.01)
time.sleep(0.05)
sys.exit(0)
"""
            tr_hold = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch=None,
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", hold_script], **kw),
                poll_every=0.01, kill_grace_s=0.15,
            )
            proc_h = tr_hold.popen(remote.command("n1"))
            gc_hold_pid = None
            try:
                proc_h.stdin.write(b'{"op":"hello","mode":"probe"}\n')
                proc_h.stdin.close()
                rc_h = proc_h.wait(timeout=4.0)
                self.assertEqual(rc_h, 0)
                self.assertTrue(gc_hold.exists())
                gc_hold_pid = int(gc_hold.read_text().strip())
                self.assertFalse(_proc_alive(gc_hold_pid))
                self.assertIn(b"holding", proc_h.stdout.read())
                self.assertFalse(any(t.is_alive() for t in proc_h._pumps))
                self.assertFalse(proc_h._writer._thread.is_alive())
                self.assertFalse(proc_h._supervisor.is_alive())
                self.assertFalse(proc_h._deadline_thread.is_alive())
            finally:
                if gc_hold_pid:
                    self._kill_pgid_best_effort(gc_hold_pid)
                for s in (proc_h.stdout, proc_h.stderr):
                    s.close()

            # Subcase C: Parent exits 0 while TERM-ignoring grandchild CLOSES pipes and keeps running in same PGID
            for via in ("run", "popen"):
                with self.subTest(silent_grandchild=via):
                    gc_silent = tmp_p / f"gc_silent_{via}.pid"
                    silent_script = f"""
import os, signal, subprocess, sys
devnull = open(os.devnull, 'r+b')
subprocess.Popen([
    sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open({str(gc_silent)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
], stdin=devnull, stdout=devnull, stderr=devnull)
print('{{"ok":true}}', flush=True)
sys.exit(0)
"""
                    tr_s = sr.Transport(
                        root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                        epoch=None,
                        local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", silent_script], **kw),
                        poll_every=0.01, kill_grace_s=0.15,
                    )
                    if via == "run":
                        r_s = tr_s.run(remote.command("n1"), input=b'{"op":"hello","mode":"probe"}\n', timeout=5.0)
                        self.assertEqual(r_s.returncode, 0)
                    else:
                        p_s = tr_s.popen(remote.command("n1"))
                        try:
                            p_s.stdin.write(b'{"op":"hello","mode":"probe"}\n')
                            p_s.stdin.close()
                            self.assertEqual(p_s.wait(timeout=5.0), 0)
                            self.assertFalse(any(t.is_alive() for t in p_s._pumps))
                            self.assertFalse(p_s._writer._thread.is_alive())
                            self.assertFalse(p_s._supervisor.is_alive())
                            self.assertFalse(p_s._deadline_thread.is_alive())
                        finally:
                            for s in (p_s.stdout, p_s.stderr):
                                s.close()
                    if gc_silent.exists():
                        self.assertFalse(_proc_alive(int(gc_silent.read_text().strip())),
                                         "silent same-PGID grandchild must be reaped before return")

    def test_relay_output_pump_io_error_kills_child_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-pump")

            for fail_stream in ("out", "err", "out_and_exit"):
                with self.subTest(stream=fail_stream):
                    pid_file = tmp_p / f"pump_{fail_stream}.pid"
                    emit_target = "sys.stderr" if fail_stream == "err" else "sys.stdout"
                    child_code = f"""
import os, sys, time
open({str(pid_file)!r}, 'w').write(str(os.getpid()))
print('chunk_trigger', file={emit_target}, flush=True)
time.sleep(60)
"""
                    logs = []
                    relay = sr.Relay(
                        root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                        argv=lambda: [sys.executable, "-c", child_code],
                        poll_every=0.01, kill_grace_s=0.15, log=logs.append,
                    )
                    c = relay.conns() / f"c_pump_{fail_stream}"
                    c.mkdir(mode=0o700)
                    _write_private(c / "spec.json", json.dumps({
                        "version": 1, "kind": "agent",
                        "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-pump"},
                    }).encode())
                    _write_private(c / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')

                    real_append = sr.append
                    real_write_atomic = sr.write_atomic
                    target_name = "err" if fail_stream == "err" else "out"

                    def fail_append(path, chunk):
                        if Path(path).name == target_name:
                            raise OSError(errno.ENOSPC, "No space left on device")
                        return real_append(path, chunk)

                    def fail_exit(path, data):
                        if fail_stream == "out_and_exit" and Path(path).name == "exit":
                            raise OSError(errno.ENOSPC, "No space left on device")
                        return real_write_atomic(path, data)

                    with patch.object(sr, "append", side_effect=fail_append), \
                         patch.object(sr, "write_atomic", side_effect=fail_exit):
                        relay._serve(c.name)

                    self.assertTrue(pid_file.exists())
                    self.assertFalse(_proc_alive(int(pid_file.read_text().strip())),
                                     "child PGID must be reaped when output pump fails")
                    self.assertEqual(relay._procs, {})
                    if fail_stream == "out_and_exit":
                        self.assertTrue(any("failed to write exit" in m for m in logs), logs)
                    else:
                        ex = json.loads((c / "exit").read_text())
                        self.assertEqual(ex["rc"], 255)
                        self.assertEqual(ex["why"], "pump_error")

    def test_relay_terminal_exit_never_precedes_pgid_reap_and_propagates_reap_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-term")

            # 1. Barrier pauses _kill_group after direct child exits 0 with silent grandchild
            gc_file = tmp_p / "gc_term.pid"
            child_code = f"""
import os, signal, subprocess, sys
sys.stdin.buffer.readline()
devnull = open(os.devnull, 'r+b')
subprocess.Popen([
    sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open({str(gc_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
], stdin=devnull, stdout=devnull, stderr=devnull)
print('{{"ok":true}}', flush=True)
sys.exit(0)
"""
            in_reap = threading.Event()
            release_reap = threading.Event()
            real_kill_group = sr._kill_group

            def gated_kill_group(proc, **kw):
                in_reap.set()
                release_reap.wait(5.0)
                return real_kill_group(proc, **kw)

            relay = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", child_code],
                poll_every=0.01, kill_grace_s=0.15,
            )
            stop = threading.Event()
            rth = threading.Thread(target=relay.serve, args=(stop,), daemon=True)
            with patch.object(sr, "_kill_group", side_effect=gated_kill_group):
                rth.start()
                try:
                    fp = sr.FsProcess(
                        root, "n1", poll_every=0.01,
                        initial=b'{"op":"hello","mode":"probe","label":"n1"}\n', eof=True,
                        spec={"version": 1, "kind": "agent"}, epoch=None, owner_node="n1",
                    )
                    self.assertTrue(in_reap.wait(5.0), "epilogue must enter _kill_group after child exits")
                    # While paused inside _kill_group: terminal exit MUST NOT exist and FsProcess MUST NOT finish!
                    self.assertFalse((fp.dir / "exit").exists())
                    self.assertIsNone(fp.poll())
                    release_reap.set()
                    rc = fp.wait(timeout=5.0)
                    self.assertEqual(rc, 0)
                    self.assertTrue((fp.dir / "exit").exists())
                    if gc_file.exists():
                        self.assertFalse(_proc_alive(int(gc_file.read_text().strip())))
                finally:
                    release_reap.set()
                    stop.set()
                    rth.join(timeout=5.0)

            # 2. Failed PGID reap while child STILL holds real pipes open: pumps must unblock in bounded time
            # and propagate rc=255 why="reap_failed" (never hanging or returning rc=0)
            live_pid_file = tmp_p / "live_reap_fail.pid"
            live_script = (
                f"import os, sys, time; open({str(live_pid_file)!r}, 'w').write(str(os.getpid())); "
                "print('still_open', flush=True); print('err_open', file=sys.stderr, flush=True); time.sleep(60)"
            )
            relay2 = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", live_script],
                poll_every=0.01, kill_grace_s=0.15,
            )
            c2 = relay2.conns() / "c_reap_fail"
            c2.mkdir(mode=0o700)
            _write_private(c2 / "spec.json", json.dumps({
                "version": 1, "kind": "agent",
                "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-term"},
            }).encode())
            _write_private(c2 / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')

            captured = []

            def fail_reap_keep_alive(proc, **kw):
                captured.append((proc, kw.get("pgid")))
                return False

            def trigger_kill_once_alive():
                t0 = time.monotonic()
                while time.monotonic() - t0 < 3.0 and not live_pid_file.exists():
                    time.sleep(0.01)
                _write_private(c2 / "kill", b"")

            kth = threading.Thread(target=trigger_kill_once_alive, daemon=True)
            kth.start()
            try:
                with patch.object(sr, "_kill_group", side_effect=fail_reap_keep_alive):
                    relay2._serve(c2.name)
                kth.join(timeout=3.0)
                ex2 = json.loads((c2 / "exit").read_text())
                self.assertEqual(ex2["rc"], 255)
                self.assertEqual(ex2["why"], "reap_failed")
                self.assertTrue(live_pid_file.exists())
                # Child is genuinely still alive holding stdout/stderr when exit was published!
                self.assertTrue(_proc_alive(int(live_pid_file.read_text().strip())))
                self.assertFalse(relay2.cleanup_ok)
                self.assertIn(c2.name, relay2._unreaped)
            finally:
                for p_live, g_live in captured:
                    real_kill_group(p_live, pgid=g_live, grace_s=0.05)

    def test_watch_direct_child_exit_immediately_reaps_pipe_holding_grandchild_without_ceiling(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-watch-exit")
            real_popen = subprocess.Popen

            def make_exiting_watch_code(gc_file: Path, *, expect_bootstrap: bool) -> str:
                return f"""
import hashlib, json, os, signal, subprocess, sys, time, zlib
from pathlib import Path
r = sys.stdin.buffer
if {bool(expect_bootstrap)!r}:
    hdr = r.readline().split()
    assert len(hdr) == 3 and hdr[0] == b'LARKAGENT1' and hdr[1].isdigit()
    size = int(hdr[1])
    buf = bytearray()
    while len(buf) < size:
        chunk = r.read(size - len(buf))
        if not chunk:
            sys.exit(3)
        buf.extend(chunk)
    assert hashlib.sha256(bytes(buf)).hexdigest().encode() == hdr[2]
    zlib.decompress(bytes(buf))
hello = json.loads(r.readline().decode('utf-8'))
assert hello.get('op') == 'hello' and hello.get('mode') == 'watch'
sys.stdout.write('{{"ev":"hello"}}\\n'); sys.stdout.flush()
gc_path = Path({str(gc_file)!r})
subprocess.Popen([
    sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open({str(gc_file)!r}, 'w').write(str(os.getpid())); "
    "print('gc_holding_watch_pipes', flush=True); time.sleep(60)"
])
t0 = time.monotonic()
while time.monotonic() - t0 < 5.0 and not gc_path.exists():
    time.sleep(0.01)
time.sleep(0.05)
sys.exit(0)
"""

            # 1. Local deferred popen unlimited watch (direct agent & gateway ssh)
            for target_kind, target_name in [("agent", "n1"), ("ssh", "ext1")]:
                with self.subTest(local_watch_exit=target_kind):
                    gc_file = tmp_p / f"gc_local_{target_kind}.pid"
                    code = make_exiting_watch_code(gc_file, expect_bootstrap=(target_kind == "ssh"))
                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-watch-exit",
                        local_popen=lambda argv, c=code, **kw: real_popen([sys.executable, "-c", c], **kw),
                        poll_every=0.01, owner_check_every=0.05, kill_grace_s=0.15,
                    )
                    proc = tr.popen(remote.command(target_name))
                    gc_pid = None
                    try:
                        proc.stdin.write(json.dumps({"op": "hello", "mode": "watch", "label": target_name}).encode() + b"\n")
                        self.assertIsNone(proc._exec_ceiling, "watch must not have an execution ceiling")
                        rc = proc.wait(timeout=4.0)
                        self.assertEqual(rc, 0)
                        self.assertTrue(gc_file.exists())
                        gc_pid = int(gc_file.read_text().strip())
                        self.assertFalse(_proc_alive(gc_pid), "pipe-holding TERM-ignoring grandchild must be reaped")
                        out_b = proc.stdout.read()
                        self.assertIn(b'"ev":"hello"', out_b)
                        self.assertIn(b"gc_holding_watch_pipes", out_b)
                        self.assertFalse(any(t.is_alive() for t in proc._pumps))
                        self.assertFalse(proc._writer._thread.is_alive())
                        self.assertFalse(proc._supervisor.is_alive())
                        self.assertFalse(proc._deadline_thread.is_alive())
                    finally:
                        if gc_pid:
                            self._kill_pgid_best_effort(gc_pid)
                        for s in (proc.stdout, proc.stderr):
                            s.close()

            # 2. Shared Relay unlimited watch (direct agent & gateway ssh)
            for target_kind, target_name in [("agent", "n1"), ("ssh", "ext1")]:
                with self.subTest(relay_watch_exit=target_kind):
                    gc_file = tmp_p / f"gc_relay_{target_kind}.pid"
                    code = make_exiting_watch_code(gc_file, expect_bootstrap=(target_kind == "ssh"))
                    relay = sr.Relay(
                        root, "n1", nodes=["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        popen=lambda argv, c=code, **kw: real_popen([sys.executable, "-c", c], **kw),
                        poll_every=0.01, owner_check_every=0.05, kill_grace_s=0.15,
                    )
                    stop = threading.Event()
                    rth = threading.Thread(target=relay.serve, args=(stop,), daemon=True)
                    rth.start()
                    gc_pid = None
                    try:
                        c_stage = relay.conns() / f".tmp_we_{target_kind}"
                        c = relay.conns() / f"we_{target_kind}"
                        c_stage.mkdir(mode=0o700)
                        spec = {
                            "version": 1, "kind": target_kind,
                            "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-watch-exit"},
                        }
                        if target_kind == "ssh":
                            spec["target"] = target_name
                        _write_private(c_stage / "spec.json", json.dumps(spec).encode())
                        _write_private(c_stage / "in", json.dumps({"op": "hello", "mode": "watch", "label": target_name}).encode() + b"\n")
                        c_stage.rename(c)

                        deadline = time.monotonic() + 4.0
                        while time.monotonic() < deadline and not (c / "exit").exists():
                            time.sleep(0.02)
                        self.assertTrue((c / "exit").exists(), "watch child exit must reap grandchild without ceiling")
                        self.assertEqual(json.loads((c / "exit").read_text())["rc"], 0)
                        self.assertTrue(gc_file.exists())
                        gc_pid = int(gc_file.read_text().strip())
                        self.assertFalse(_proc_alive(gc_pid))
                        out_b = (c / "out").read_bytes()
                        self.assertIn(b'"ev":"hello"', out_b)
                        self.assertIn(b"gc_holding_watch_pipes", out_b)
                        self.assertTrue(relay.cleanup_ok)
                    finally:
                        stop.set()
                        rth.join(timeout=5.0)
                        self.assertEqual(relay._workers, {})
                        self.assertEqual(relay._procs, {})
                        if gc_pid:
                            self._kill_pgid_best_effort(gc_pid)

    def test_real_reap_failure_with_live_pipe_holding_child_unblocks_pumps_and_propagates_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-rf")
            real_popen = subprocess.Popen
            real_kill_group = sr._kill_group

            def make_holder(pid_file: Path) -> str:
                return (
                    f"import os, sys, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
                    "print('{\"ev\":\"hello\"}', flush=True); print('err_live', file=sys.stderr, flush=True); time.sleep(60)"
                )

            # 1. Local Transport.run with real live child holding pipes when _kill_group returns False
            pid_run = tmp_p / "rf_run.pid"
            live_handles = []

            def fail_reap_only(proc, **kw):
                live_handles.append((proc, kw.get("pgid")))
                return False

            tr_run = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-rf",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", make_holder(pid_run)], **kw),
                poll_every=0.01, kill_grace_s=0.1,
            )
            try:
                with patch.object(sr, "_kill_group", side_effect=fail_reap_only):
                    t0 = time.monotonic()
                    res = tr_run.run(
                        remote.command("n1"),
                        input=b'{"op":"hello","mode":"probe"}\n',
                        timeout=0.15,
                    )
                    elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 3.0, "reap failure must not hang on blocking pump join")
                self.assertEqual(res.returncode, 255)
                self.assertIn(b"reap_failed", res.stderr)
                self.assertTrue(_proc_alive(int(pid_run.read_text().strip())))
                self.assertFalse(tr_run.cleanup_ok)
                self.assertTrue(tr_run.retry_unreaped())
                self.assertTrue(tr_run.cleanup_ok)
                self.assertFalse(_proc_alive(int(pid_run.read_text().strip())))
            finally:
                for p, g in live_handles:
                    real_kill_group(p, pgid=g, grace_s=0.05)

            # 2. Local deferred Transport.popen watch with real live child holding pipes
            pid_pop = tmp_p / "rf_popen.pid"
            live_handles.clear()
            tr_pop = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-rf",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", make_holder(pid_pop)], **kw),
                poll_every=0.01, kill_grace_s=0.1,
            )
            proc = tr_pop.popen(remote.command("n1"))
            try:
                with patch.object(sr, "_kill_group", side_effect=fail_reap_only):
                    proc.stdin.write(b'{"op":"hello","mode":"watch","label":"n1"}\n')
                    self.assertIn(b'"ev":"hello"', proc.stdout.readline())
                    proc.kill()
                    rc = proc.wait(timeout=3.0)
                self.assertEqual(rc, 255)
                self.assertIs(proc._reap_ok, False)
                self.assertFalse(tr_pop.cleanup_ok)
                self.assertTrue(_proc_alive(int(pid_pop.read_text().strip())))
                self.assertFalse(any(t.is_alive() for t in proc._pumps))
                self.assertFalse(proc._writer._thread.is_alive())
                self.assertFalse(proc._supervisor.is_alive())
                self.assertTrue(tr_pop.retry_unreaped())
                self.assertFalse(_proc_alive(int(pid_pop.read_text().strip())))
            finally:
                for s in (proc.stdout, proc.stderr):
                    s.close()
                for p, g in live_handles:
                    real_kill_group(p, pgid=g, grace_s=0.05)

            # 3. Shared Relay: live pipe-holding child + reap_failed propagates to cancel_epoch() and serve()
            pid_rel = tmp_p / "rf_relay.pid"
            live_handles.clear()
            relay = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", make_holder(pid_rel)],
                poll_every=0.01, kill_grace_s=0.1,
            )
            stop = threading.Event()
            serve_result = []
            try:
                with patch.object(sr, "_kill_group", side_effect=fail_reap_only):
                    rth = threading.Thread(
                        target=lambda: serve_result.append(relay.serve(stop)),
                        daemon=True,
                    )
                    rth.start()
                    cs = relay.conns() / ".tmp_rf_rel"
                    cr = relay.conns() / "rf_rel"
                    cs.mkdir(mode=0o700)
                    _write_private(cs / "spec.json", json.dumps({
                        "version": 1, "kind": "agent",
                        "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-rf"},
                    }).encode())
                    _write_private(cs / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')
                    cs.rename(cr)

                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and not pid_rel.exists():
                        time.sleep(0.01)
                    self.assertTrue(pid_rel.exists())

                    # cancel_epoch must complete in bounded time and return False while child remains alive
                    self.assertFalse(relay.cancel_epoch("ep-rf"))
                    self.assertTrue((cr / "exit").exists())
                    ex = json.loads((cr / "exit").read_text())
                    self.assertEqual(ex["rc"], 255)
                    self.assertEqual(ex["why"], "reap_failed")
                    self.assertTrue(_proc_alive(int(pid_rel.read_text().strip())))
                    self.assertFalse(relay.cleanup_ok)
                    self.assertIn("rf_rel", relay._unreaped)

                    stop.set()
                    rth.join(timeout=4.0)
                    self.assertFalse(rth.is_alive())
                    self.assertEqual(serve_result, [False])
                    self.assertFalse(relay.cleanup_ok)
                # Once real _kill_group is active, Relay still owns the handle and can reap it
                self.assertTrue(relay._retry_unreaped())
                self.assertFalse(_proc_alive(int(pid_rel.read_text().strip())))
            finally:
                stop.set()
                for p, g in live_handles:
                    real_kill_group(p, pgid=g, grace_s=0.05)

    def test_async_stdin_writer_errors_notify_supervisor_and_reap_local_and_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-wr")
            real_popen = subprocess.Popen

            # 1. Admitted watch closes stdin while staying alive; one ping fails EPIPE, NO further frames sent
            close_stdin_watch = lambda pf: f"""
import json, os, sys, time
open({str(pf)!r}, 'w').write(str(os.getpid()))
line = sys.stdin.buffer.readline()
assert json.loads(line.decode('utf-8')).get('mode') == 'watch'
sys.stdout.write('{{"ev":"hello"}}\\n'); sys.stdout.flush()
sys.stdin.close()
try:
    os.close(0)
except OSError:
    pass
sys.stdout.write('{{"ev":"stdin_closed"}}\\n'); sys.stdout.flush()
time.sleep(60)
"""
            # 1a. Local deferred popen watch
            pf_loc = tmp_p / "epipe_loc_watch.pid"
            tr_w = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-wr",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", close_stdin_watch(pf_loc)], **kw),
                poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.15,
            )
            proc_w = tr_w.popen(remote.command("n1"))
            try:
                proc_w.stdin.write(b'{"op":"hello","mode":"watch","label":"n1"}\n')
                self.assertIn(b'"ev":"hello"', proc_w.stdout.readline())
                self.assertIn(b'"ev":"stdin_closed"', proc_w.stdout.readline())
                child_pid = int(pf_loc.read_text().strip())
                # Send ONE ping frame and NO subsequent frames -> writer EPIPE must wake supervisor & reap child
                proc_w.stdin.write(b'{"op":"ping"}\n')
                rc_w = proc_w.wait(timeout=4.0)
                self.assertNotEqual(rc_w, 0)
                self.assertTrue(proc_w._writer.failed())
                self.assertIsInstance(proc_w._writer.error(), OSError)
                self.assertFalse(_proc_alive(child_pid))
                self.assertFalse(proc_w._writer._thread.is_alive())
                self.assertFalse(proc_w._supervisor.is_alive())
            finally:
                if pf_loc.exists():
                    self._kill_pgid_best_effort(int(pf_loc.read_text().strip()))
                for s in (proc_w.stdout, proc_w.stderr):
                    s.close()

            # 1b. Shared Relay watch
            pf_rel = tmp_p / "epipe_rel_watch.pid"
            relay_w = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                argv=lambda: [sys.executable, "-c", close_stdin_watch(pf_rel)],
                poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.15,
            )
            stop_w = threading.Event()
            rth_w = threading.Thread(target=relay_w.serve, args=(stop_w,), daemon=True)
            rth_w.start()
            try:
                cs = relay_w.conns() / ".tmp_epipe_w"
                cw = relay_w.conns() / "epipe_w"
                cs.mkdir(mode=0o700)
                _write_private(cs / "spec.json", json.dumps({
                    "version": 1, "kind": "agent",
                    "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-wr"},
                }).encode())
                _write_private(cs / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')
                cs.rename(cw)

                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if (cw / "out").exists() and b"stdin_closed" in (cw / "out").read_bytes():
                        break
                    time.sleep(0.01)
                self.assertTrue((cw / "out").exists() and b"stdin_closed" in (cw / "out").read_bytes())
                # Append ONE ping frame and NO further frames -> writer EPIPE must terminate connection
                sr.append(cw / "in", b'{"op":"ping"}\n')
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and not (cw / "exit").exists():
                    time.sleep(0.02)
                self.assertTrue((cw / "exit").exists(), "writer EPIPE must wake relay monitor without further frames")
                ex_w = json.loads((cw / "exit").read_text())
                self.assertNotEqual(ex_w["rc"], 0)
                self.assertEqual(ex_w["why"], "stdin_write_error")
                self.assertFalse(_proc_alive(int(pf_rel.read_text().strip())))
            finally:
                stop_w.set()
                rth_w.join(timeout=5.0)
                if pf_rel.exists():
                    self._kill_pgid_best_effort(int(pf_rel.read_text().strip()))

            # 2. Initial bootstrap / 1 MiB body EPIPE (child closes stdin immediately and sleeps)
            close_init_code = lambda pf: f"""
import os, sys, time
open({str(pf)!r}, 'w').write(str(os.getpid()))
sys.stdin.close()
try:
    os.close(0)
except OSError:
    pass
time.sleep(60)
"""
            payload_1m = self._make_store_files_payload(1024 * 1024)

            # 2a. Local Transport.run (gateway ssh bootstrap + 1 MiB body)
            pf_init_run = tmp_p / "epipe_init_run.pid"
            tr_ir = sr.Transport(
                root, "n1", ["n1"], gateways={"ext1": "n1"},
                owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                epoch="ep-wr",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", close_init_code(pf_init_run)], **kw),
                poll_every=0.01, kill_grace_s=0.15,
            )
            res_ir = tr_ir.run(remote.command("ext1"), input=payload_1m, timeout=10.0)
            self.assertEqual(res_ir.returncode, 125)
            self.assertIn(b"stdin_write_error", res_ir.stderr)
            self.assertFalse(_proc_alive(int(pf_init_run.read_text().strip())))

            # 2b. Local deferred popen (gateway ssh bootstrap + 1 MiB body)
            pf_init_pop = tmp_p / "epipe_init_pop.pid"
            tr_ip = sr.Transport(
                root, "n1", ["n1"], gateways={"ext1": "n1"},
                owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                epoch="ep-wr",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", close_init_code(pf_init_pop)], **kw),
                poll_every=0.01, kill_grace_s=0.15,
            )
            proc_ip = tr_ip.popen(remote.command("ext1"))
            try:
                proc_ip.stdin.write(payload_1m)
                proc_ip.stdin.close()
                rc_ip = proc_ip.wait(timeout=4.0)
                self.assertNotEqual(rc_ip, 0)
                self.assertTrue(proc_ip._writer.failed())
                self.assertFalse(_proc_alive(int(pf_init_pop.read_text().strip())))
            finally:
                if pf_init_pop.exists():
                    self._kill_pgid_best_effort(int(pf_init_pop.read_text().strip()))
                for s in (proc_ip.stdout, proc_ip.stderr):
                    s.close()

            # 2c. Shared Relay (gateway ssh bootstrap + 1 MiB body)
            pf_init_rel = tmp_p / "epipe_init_rel.pid"
            relay_i = sr.Relay(
                root, "n1", nodes=["n1"], gateways={"ext1": "n1"},
                owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                popen=lambda argv, **kw: real_popen([sys.executable, "-c", close_init_code(pf_init_rel)], **kw),
                poll_every=0.01, kill_grace_s=0.15,
            )
            c_ir = relay_i.conns() / "c_epipe_init"
            c_ir.mkdir(mode=0o700)
            _write_private(c_ir / "spec.json", json.dumps({
                "version": 1, "kind": "ssh", "target": "ext1",
                "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-wr"},
            }).encode())
            _write_private(c_ir / "in", payload_1m)
            _write_private(c_ir / "in.eof", b"")
            relay_i._serve(c_ir.name)
            ex_ir = json.loads((c_ir / "exit").read_text())
            self.assertNotEqual(ex_ir["rc"], 0)
            self.assertEqual(ex_ir["why"], "stdin_write_error")
            self.assertFalse(_proc_alive(int(pf_init_rel.read_text().strip())))

            # 3. Spool read EIO notifies supervisor on both local run and shared Relay
            class FailingSpool:
                def __init__(self):
                    self.closed = False

                def read(self, n=-1):
                    raise OSError(errno.EIO, "simulated spool read failure")

                def close(self):
                    self.closed = True

            spawned_sp_run = []
            sleeper_code = "import time; time.sleep(60)"

            def track_sp_run(argv, **kw):
                p = real_popen([sys.executable, "-c", sleeper_code], **kw)
                spawned_sp_run.append(p)
                return p

            tr_sp = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-wr",
                local_popen=track_sp_run,
                poll_every=0.01, kill_grace_s=0.15,
            )
            bad_spool = FailingSpool()
            try:
                with patch.object(sr.InputFramer, "detach_body_spool", return_value=bad_spool):
                    res_sp = tr_sp.run(remote.command("n1"), input=self._make_store_files_payload(128), timeout=10.0)
                self.assertEqual(res_sp.returncode, 125)
                self.assertIn(b"stdin_write_error", res_sp.stderr)
                self.assertTrue(bad_spool.closed)
                self.assertEqual(len(spawned_sp_run), 1)
                self.assertIsNotNone(spawned_sp_run[0].poll())
                self.assertFalse(_proc_alive(spawned_sp_run[0].pid))
            finally:
                for p in spawned_sp_run:
                    self._kill_pgid_best_effort(p.pid)

            spawned_sp_rel = []

            def track_sp_rel(argv, **kw):
                p = real_popen([sys.executable, "-c", sleeper_code], **kw)
                spawned_sp_rel.append(p)
                return p

            relay_sp = sr.Relay(
                root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                popen=track_sp_rel,
                poll_every=0.01, kill_grace_s=0.15,
            )
            c_sp = relay_sp.conns() / "c_spool_eio"
            c_sp.mkdir(mode=0o700)
            _write_private(c_sp / "spec.json", json.dumps({
                "version": 1, "kind": "agent",
                "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-wr"},
            }).encode())
            _write_private(c_sp / "in", self._make_store_files_payload(128))
            _write_private(c_sp / "in.eof", b"")
            bad_spool_rel = FailingSpool()
            try:
                with patch.object(sr.InputFramer, "detach_body_spool", return_value=bad_spool_rel):
                    relay_sp._serve(c_sp.name)
                ex_sp = json.loads((c_sp / "exit").read_text())
                self.assertNotEqual(ex_sp["rc"], 0)
                self.assertEqual(ex_sp["why"], "stdin_write_error")
                self.assertTrue(bad_spool_rel.closed)
                self.assertEqual(len(spawned_sp_rel), 1)
                self.assertIsNotNone(spawned_sp_rel[0].poll())
                self.assertFalse(_proc_alive(spawned_sp_rel[0].pid))
            finally:
                for p in spawned_sp_rel:
                    self._kill_pgid_best_effort(p.pid)

            # 4. Normal EOF and intentional cancellation do NOT falsely set writer.failed()
            r_pipe, w_pipe = os.pipe()
            try:
                w_file = os.fdopen(w_pipe, "wb", buffering=0)
                w_pipe = -1
                wr_ok = sr._AsyncStdinWriter(w_file, b"hello\n", close_after_initial=True).start()
                self.assertEqual(os.read(r_pipe, 64), b"hello\n")
                self.assertEqual(os.read(r_pipe, 64), b"")
                wr_ok.join(timeout=2.0)
                self.assertFalse(wr_ok.failed())
                self.assertIsNone(wr_ok.error())
                self.assertTrue(wr_ok.done())
            finally:
                if w_pipe >= 0:
                    os.close(w_pipe)
                os.close(r_pipe)

            r_pipe2, w_pipe2 = os.pipe()
            try:
                w_file2 = os.fdopen(w_pipe2, "wb", buffering=0)
                w_pipe2 = -1
                cev = threading.Event()
                wr_c = sr._AsyncStdinWriter(w_file2, b"X" * (512 * 1024), close_after_initial=True, cancel_ev=cev).start()
                time.sleep(0.05)
                wr_c.stop()
                wr_c.join(timeout=2.0)
                self.assertFalse(wr_c.failed())
                self.assertIsNone(wr_c.error())
                self.assertTrue(wr_c.done())
            finally:
                if w_pipe2 >= 0:
                    os.close(w_pipe2)
                os.close(r_pipe2)

    def test_thread_start_failure_reaps_child_cleans_fds_and_reports_error_all_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-startfail")
            real_popen = subprocess.Popen
            real_thread_start = threading.Thread.start
            payload_body = self._make_store_files_payload(256)

            def open_fd_count() -> int:
                return len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else -1

            def make_tracking_popen(spawned: list):
                def _popen(argv, **kw):
                    p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
                    spawned.append(p)
                    return p
                return _popen

            # 1. Local Transport.run: fail each thread start (pump-out, pump-err, stdin writer)
            for fail_name in ("local-run-out", "local-run-err", "local-run-stdin"):
                with self.subTest(local_run_fail=fail_name):
                    spawned = []
                    tr = sr.Transport(
                        root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                        epoch="ep-startfail", local_popen=make_tracking_popen(spawned),
                        poll_every=0.01, kill_grace_s=0.15,
                    )
                    fds_before = open_fd_count()

                    def fail_target_start(th_self):
                        if th_self.name == fail_name:
                            raise RuntimeError(f"injected start failure on {fail_name}")
                        return real_thread_start(th_self)

                    try:
                        with patch.object(threading.Thread, "start", autospec=True, side_effect=fail_target_start):
                            res = tr.run(remote.command("n1"), input=payload_body, timeout=5.0)
                        self.assertEqual(res.returncode, 255)
                        self.assertIn(b"start_failed:RuntimeError", res.stderr)
                        self.assertEqual(len(spawned), 1)
                        p = spawned[0]
                        self.assertIsNotNone(p.poll(), "child must be reaped on thread start failure")
                        self.assertFalse(_proc_alive(p.pid))
                        self.assertTrue(p.stdin.closed)
                        self.assertTrue(p.stdout.closed)
                        self.assertTrue(p.stderr.closed)
                        self.assertEqual([t for t in threading.enumerate() if t.name.startswith("local-run-")], [])
                        if fds_before >= 0:
                            self.assertLessEqual(open_fd_count(), fds_before + 1)
                    finally:
                        for p in spawned:
                            self._kill_pgid_best_effort(p.pid)

            # 2. Local deferred Transport.popen: fail each of pump-out, pump-err, writer, supervisor
            #    Verify cleanup runs synchronously on caller thread without spawning any extra thread
            for mode_kind in ("oneshot", "watch"):
                for fail_name in ("transport-pump-out", "transport-pump-err", "transport-stdin-writer", "transport-supervisor"):
                    with self.subTest(local_popen_fail=(mode_kind, fail_name)):
                        spawned = []
                        starts_after_fail = [0]
                        failed_once = [False]
                        tr = sr.Transport(
                            root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                            epoch="ep-startfail", local_popen=make_tracking_popen(spawned),
                            poll_every=0.01, kill_grace_s=0.15,
                        )
                        fds_before = open_fd_count()
                        proc = tr.popen(remote.command("n1"))

                        def fail_deferred_start(th_self):
                            if failed_once[0]:
                                starts_after_fail[0] += 1
                            if th_self.name == fail_name:
                                failed_once[0] = True
                                raise RuntimeError(f"injected start failure on {fail_name}")
                            return real_thread_start(th_self)

                        try:
                            with patch.object(threading.Thread, "start", autospec=True, side_effect=fail_deferred_start):
                                if mode_kind == "oneshot":
                                    proc.stdin.write(payload_body)
                                    proc.stdin.close()
                                else:
                                    proc.stdin.write(b'{"op":"hello","mode":"watch","label":"n1"}\n')
                            self.assertEqual(starts_after_fail[0], 0, "cleanup must not spawn auxiliary threads")
                            rc = proc.wait(timeout=4.0)
                            self.assertEqual(rc, 255)
                            self.assertEqual(len(spawned), 1)
                            p = spawned[0]
                            self.assertIsNotNone(p.poll())
                            self.assertFalse(_proc_alive(p.pid))
                            self.assertIsNone(proc._supervisor)
                            self.assertFalse(any(t.is_alive() for t in proc._pumps))
                            if proc._writer is not None:
                                self.assertFalse(proc._writer._thread.is_alive())
                            self.assertFalse(proc._deadline_thread.is_alive())
                            # Proxy pipes must reach clean EOF without blocking
                            self.assertEqual(proc.stdout.read(), b"")
                            _ = proc.stderr.read()
                        finally:
                            for s in (proc.stdout, proc.stderr):
                                s.close()
                            for p in spawned:
                                self._kill_pgid_best_effort(p.pid)
                        if fds_before >= 0:
                            self.assertLessEqual(open_fd_count(), fds_before + 1)

            # 3. Shared Relay._serve: fail each of relay-out, relay-err, relay-in (both oneshot & watch)
            for mode_kind in ("oneshot", "watch"):
                for prefix_fail in ("relay-out-", "relay-err-", "relay-in-"):
                    with self.subTest(relay_fail=(mode_kind, prefix_fail)):
                        spawned = []
                        relay = sr.Relay(
                            root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                            popen=make_tracking_popen(spawned), poll_every=0.01, kill_grace_s=0.15,
                        )
                        entry = f"sf_{mode_kind}_{prefix_fail.strip('-')}"
                        c = relay.conns() / entry
                        c.mkdir(mode=0o700)
                        _write_private(c / "spec.json", json.dumps({
                            "version": 1, "kind": "agent",
                            "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-startfail"},
                        }).encode())
                        if mode_kind == "oneshot":
                            _write_private(c / "in", payload_body)
                            _write_private(c / "in.eof", b"")
                        else:
                            _write_private(c / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')

                        fds_before = open_fd_count()

                        def fail_relay_start(th_self):
                            if th_self.name.startswith(prefix_fail):
                                raise RuntimeError(f"injected start failure on {th_self.name}")
                            return real_thread_start(th_self)

                        try:
                            with patch.object(threading.Thread, "start", autospec=True, side_effect=fail_relay_start):
                                relay._serve(entry)
                            self.assertEqual(len(spawned), 1)
                            p = spawned[0]
                            self.assertIsNotNone(p.poll())
                            self.assertFalse(_proc_alive(p.pid))
                            self.assertTrue((c / "exit").exists(), "exit must be written despite thread start failure")
                            ex = json.loads((c / "exit").read_text())
                            self.assertEqual(ex["rc"], 255)
                            self.assertEqual(ex["why"], "RuntimeError")
                            self.assertEqual(relay._procs, {})
                            self.assertEqual(relay._epochs, {})
                            self.assertEqual(relay._cancels, {})
                            self.assertEqual(relay._wakes, {})
                            self.assertEqual(relay._workers, {})
                            self.assertEqual(relay.active, set())
                            self.assertEqual([t for t in threading.enumerate() if entry in t.name], [])
                            if fds_before >= 0:
                                self.assertLessEqual(open_fd_count(), fds_before + 1)
                        finally:
                            for p in spawned:
                                self._kill_pgid_best_effort(p.pid)

    def test_relay_cancel_epoch_closes_epoch_and_blocks_readiness_popen_publish_and_pre_writer_races(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-old")
            real_popen = subprocess.Popen
            real_writer_start = sr._AsyncStdinWriter.start

            # 1. Barrier during readiness, during Popen (before handle return), and right before writer.start()
            for stage in ("readiness", "during_popen", "pre_writer"):
                with self.subTest(stage=stage):
                    _make_active_leader(root, node="n1", epoch="ep-old")
                    stdin_log = tmp_p / f"b9_{stage}_stdin.log"
                    child_code = (
                        f"import sys, time\n"
                        f"data = sys.stdin.buffer.read(64)\n"
                        f"if data:\n"
                        f"    open({str(stdin_log)!r}, 'wb').write(data)\n"
                        f"time.sleep(60)\n"
                    )
                    hit_barrier = threading.Event()
                    release_barrier = threading.Event()
                    spawned = []

                    def gated_popen(argv, **kw):
                        p = real_popen([sys.executable, "-c", child_code], **kw)
                        spawned.append(p)
                        if stage == "during_popen":
                            hit_barrier.set()
                            release_barrier.wait(5.0)
                        return p

                    def gated_writer_start(wr_self):
                        if stage == "pre_writer":
                            hit_barrier.set()
                            release_barrier.wait(5.0)
                        return real_writer_start(wr_self)

                    relay = sr.Relay(
                        root, "n1", nodes=["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                        popen=gated_popen, poll_every=0.01, kill_grace_s=0.15,
                    )
                    c_stage = relay.conns() / f".tmp_b9_{stage}"
                    c = relay.conns() / f"b9_{stage}"
                    c_stage.mkdir(mode=0o700)
                    _write_private(c_stage / "spec.json", json.dumps({
                        "version": 1, "kind": "agent",
                        "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-old"},
                    }).encode())
                    if stage != "readiness":
                        _write_private(c_stage / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')
                    c_stage.rename(c)

                    cancel_box = []
                    try:
                        with patch.object(sr._AsyncStdinWriter, "start", autospec=True, side_effect=gated_writer_start):
                            relay.scan()
                            if stage == "readiness":
                                # Wait until worker has claimed and registered ep-old in readiness
                                deadline = time.monotonic() + 3.0
                                while time.monotonic() < deadline and "ep-old" not in relay._epochs.values():
                                    time.sleep(0.01)
                                self.assertIn("ep-old", relay._epochs.values())
                                self.assertTrue(relay.cancel_epoch("ep-old"))
                            else:
                                self.assertTrue(hit_barrier.wait(5.0), f"barrier not hit for {stage}")
                                cth = threading.Thread(
                                    target=lambda: cancel_box.append(relay.cancel_epoch("ep-old")),
                                    daemon=True,
                                )
                                cth.start()
                                time.sleep(0.08)
                                # cancel_epoch MUST NOT return prematurely while launching worker is still in flight
                                self.assertTrue(cth.is_alive(), f"cancel_epoch returned before {stage} worker finished")
                                release_barrier.set()
                                cth.join(timeout=5.0)
                                self.assertFalse(cth.is_alive())
                                self.assertEqual(cancel_box, [True])

                        self.assertTrue((c / "exit").exists())
                        ex = json.loads((c / "exit").read_text())
                        self.assertNotEqual(ex["rc"], 0)
                        self.assertEqual(ex["why"], "epoch_closed")
                        self.assertFalse(stdin_log.exists(), f"{stage}: cancelled old-epoch child received stdin bytes!")
                        for p in spawned:
                            self.assertIsNotNone(p.poll())
                            self.assertFalse(_proc_alive(p.pid))
                        self.assertTrue(relay.cleanup_ok)
                        self.assertEqual(relay._workers, {})

                        # 2. A subsequent connection with the closed ep-old is rejected immediately without spawning
                        c2_stage = relay.conns() / f".tmp_b9_after_{stage}"
                        c2 = relay.conns() / f"b9_after_{stage}"
                        c2_stage.mkdir(mode=0o700)
                        _write_private(c2_stage / "spec.json", json.dumps({
                            "version": 1, "kind": "agent",
                            "owner": {"node": "n1", "pid": os.getpid(), "epoch": "ep-old"},
                        }).encode())
                        _write_private(c2_stage / "in", b'{"op":"hello","mode":"watch","label":"n1"}\n')
                        c2_stage.rename(c2)
                        before_spawns = len(spawned)
                        relay._serve(c2.name)
                        self.assertEqual(len(spawned), before_spawns, "closed epoch must never spawn a child")
                        self.assertEqual(json.loads((c2 / "exit").read_text())["why"], "epoch_closed")

                        # 3. Valid new epoch AND legitimate epoch-less one-shot STILL succeed on the same Relay
                        _make_active_leader(root, node="n1", epoch="ep-new")
                        relay.popen = lambda argv, **kw: real_popen(
                            [sys.executable, "-c", "import sys; print(sys.stdin.readline().strip(), flush=True)"], **kw,
                        )
                        for extra_name, ep_val, payload_b, need_eof in [
                            ("ok_new_epoch", "ep-new", b'{"op":"hello","mode":"watch","label":"n1"}\n', False),
                            ("ok_no_epoch", None, b'{"op":"hello","mode":"probe"}\n', True),
                        ]:
                            ce = relay.conns() / f"{stage}_{extra_name}"
                            ce.mkdir(mode=0o700)
                            _write_private(ce / "spec.json", json.dumps({
                                "version": 1, "kind": "agent",
                                "owner": {"node": "n1", "pid": os.getpid(), "epoch": ep_val},
                            }).encode())
                            _write_private(ce / "in", payload_b)
                            if need_eof:
                                _write_private(ce / "in.eof", b"")
                            relay._serve(ce.name)
                            self.assertEqual(json.loads((ce / "exit").read_text())["rc"], 0, extra_name)
                    finally:
                        release_barrier.set()
                        for p in spawned:
                            self._kill_pgid_best_effort(p.pid)

    def test_transport_retry_unreaped_preserves_concurrent_additions_and_serializes_dual_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "shared"
            _make_active_leader(root, node="n1", epoch="ep-retry")
            tr = sr.Transport(root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1", kill_grace_s=0.1)
            real_kill_group = sr._kill_group

            proc_a = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            proc_b = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
            in_kill_a = threading.Event()
            release_kill_a = threading.Event()
            kill_calls = []
            try:
                tr._record_unreaped(proc_a, proc_a.pid)
                self.assertFalse(tr.cleanup_ok)

                def gated_kill_group(proc, **kw):
                    kill_calls.append(proc.pid)
                    if proc is proc_a:
                        in_kill_a.set()
                        release_kill_a.wait(5.0)
                    return real_kill_group(proc, **kw)

                # 1. Concurrent insertion of B during retry of A: retry MUST return False & retain B!
                r1_box = []
                with patch.object(sr, "_kill_group", side_effect=gated_kill_group):
                    th1 = threading.Thread(target=lambda: r1_box.append(tr.retry_unreaped()), daemon=True)
                    th1.start()
                    self.assertTrue(in_kill_a.wait(5.0))
                    # Register B while retry of A is in progress (must NOT deadlock on retry lock)
                    tr._record_unreaped(proc_b, proc_b.pid)
                    release_kill_a.set()
                    th1.join(timeout=5.0)
                self.assertFalse(th1.is_alive())
                self.assertEqual(r1_box, [False], "retry_unreaped must return False when B was added concurrently")
                self.assertFalse(tr.cleanup_ok)
                self.assertFalse(_proc_alive(proc_a.pid))
                self.assertTrue(_proc_alive(proc_b.pid))
                self.assertEqual(len(tr._unreaped), 1)

                # 2. Dual concurrent retries on B + C: serialized (never double-killing B) and both finish cleanly!
                proc_c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
                try:
                    in_kill_b = threading.Event()
                    release_kill_b = threading.Event()
                    dual_calls = []

                    def gated_kill_b(proc, **kw):
                        dual_calls.append(proc.pid)
                        if proc is proc_b:
                            in_kill_b.set()
                            release_kill_b.wait(5.0)
                        return real_kill_group(proc, **kw)

                    res_d1, res_d2 = [], []
                    with patch.object(sr, "_kill_group", side_effect=gated_kill_b):
                        td1 = threading.Thread(target=lambda: res_d1.append(tr.retry_unreaped()), daemon=True)
                        td1.start()
                        self.assertTrue(in_kill_b.wait(5.0))
                        tr._record_unreaped(proc_c, proc_c.pid)
                        td2 = threading.Thread(target=lambda: res_d2.append(tr.retry_unreaped()), daemon=True)
                        td2.start()
                        time.sleep(0.06)
                        # td2 MUST wait on serialization lock instead of double-killing proc_b
                        self.assertEqual(dual_calls, [proc_b.pid])
                        release_kill_b.set()
                        td1.join(timeout=5.0)
                        td2.join(timeout=5.0)
                    self.assertEqual(dual_calls.count(proc_b.pid), 1, "serialized retries must not double-kill B")
                    self.assertEqual(dual_calls.count(proc_c.pid), 1)
                    self.assertEqual(res_d1, [False])
                    self.assertEqual(res_d2, [True])
                    self.assertTrue(tr.cleanup_ok)
                    self.assertFalse(_proc_alive(proc_b.pid))
                    self.assertFalse(_proc_alive(proc_c.pid))
                finally:
                    self._kill_pgid_best_effort(proc_c.pid)
            finally:
                release_kill_a.set()
                self._kill_pgid_best_effort(proc_a.pid)
                self._kill_pgid_best_effort(proc_b.pid)

    def test_local_output_pump_errors_propagate_to_supervisor_and_reap_watch_and_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            root = tmp_p / "shared"
            _make_active_leader(root, node="n1", epoch="ep-locpump")
            real_popen = subprocess.Popen
            real_os_read = os.read
            real_os_write = os.write

            # 1. Local deferred popen unlimited watch (direct agent & gateway ssh, stdout EIO):
            #    healthy owner, NO further frames sent -> pump EIO wakes supervisor, kills PGID, rc=255
            for target_kind, target_name in [("agent", "n1"), ("ssh", "ext1")]:
                with self.subTest(local_watch_pump_out_eio=target_kind):
                    pid_file = tmp_p / f"wp_{target_kind}_out.pid"
                    log_file = tmp_p / f"wp_{target_kind}_out.log"
                    code = self._make_watch_child_code(pid_file, log_file, expect_bootstrap=(target_kind == "ssh"))
                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-locpump",
                        local_popen=lambda argv, c=code, **kw: real_popen([sys.executable, "-c", c], **kw),
                        poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.15,
                    )
                    eio_armed = threading.Event()

                    def inject_pump_read_eio(fd, n):
                        if eio_armed.is_set() and threading.current_thread().name == "transport-pump-out":
                            raise OSError(errno.EIO, "simulated local pump read EIO")
                        return real_os_read(fd, n)

                    proc = tr.popen(remote.command(target_name))
                    child_pid = None
                    try:
                        with patch.object(sr.os, "read", side_effect=inject_pump_read_eio):
                            proc.stdin.write(json.dumps({"op": "hello", "mode": "watch", "label": target_name}).encode() + b"\n")
                            self.assertEqual(json.loads(proc.stdout.readline().decode("utf-8"))["ev"], "hello")
                            child_pid = int(pid_file.read_text().strip())
                            eio_armed.set()
                            proc.stdin.write(b'{"op":"ping"}\n')
                            rc = proc.wait(timeout=4.0)
                            self.assertEqual(rc, 255)
                            self.assertTrue(proc._pump_err_ev.is_set())
                            self.assertFalse(_proc_alive(child_pid))
                            self.assertFalse(any(t.is_alive() for t in proc._pumps))
                            self.assertFalse(proc._writer._thread.is_alive())
                            self.assertFalse(proc._supervisor.is_alive())
                    finally:
                        proc.kill()
                        try:
                            proc.wait(timeout=4.0)
                        except Exception:
                            pass
                        if child_pid:
                            self._kill_pgid_best_effort(child_pid)
                        for s in (proc.stdout, proc.stderr):
                            s.close()

            # 1b. Dedicated stderr EIO on unlimited watch (direct agent & gateway ssh, no frames sent after hello)
            for target_kind, target_name in [("agent", "n1"), ("ssh", "ext1")]:
                with self.subTest(local_watch_pump_err_eio=target_kind):
                    pid_we = tmp_p / f"wp_stderr_{target_kind}.pid"
                    expect_bs = (target_kind == "ssh")
                    stderr_watch_code = (
                        f"import hashlib, os, sys, time, zlib\n"
                        f"open({str(pid_we)!r}, 'w').write(str(os.getpid()))\n"
                        f"r = sys.stdin.buffer\n"
                        f"if {expect_bs!r}:\n"
                        f"    hdr = r.readline().split()\n"
                        f"    sz = int(hdr[1])\n"
                        f"    b = bytearray()\n"
                        f"    while len(b) < sz:\n"
                        f"        b.extend(r.read(sz - len(b)))\n"
                        f"    assert hashlib.sha256(bytes(b)).hexdigest().encode() == hdr[2]\n"
                        f"    zlib.decompress(bytes(b))\n"
                        f"r.readline()\n"
                        f"print('{{\"ev\":\"hello\"}}', flush=True)\n"
                        f"time.sleep(0.08)\n"
                        f"print('err_trigger', file=sys.stderr, flush=True)\n"
                        f"time.sleep(60)\n"
                    )
                    spawned_we = []

                    def track_we_popen(argv, c=stderr_watch_code, **kw):
                        p = real_popen([sys.executable, "-c", c], **kw)
                        spawned_we.append(p)
                        return p

                    tr_we = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-locpump",
                        local_popen=track_we_popen,
                        poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.15,
                    )
                    err_eio_armed = threading.Event()

                    def inject_err_read_eio(fd, n):
                        if err_eio_armed.is_set() and threading.current_thread().name == "transport-pump-err":
                            raise OSError(errno.EIO, "simulated stderr EIO")
                        return real_os_read(fd, n)

                    proc_we = tr_we.popen(remote.command(target_name))
                    try:
                        with patch.object(sr.os, "read", side_effect=inject_err_read_eio):
                            proc_we.stdin.write(json.dumps({"op": "hello", "mode": "watch", "label": target_name}).encode() + b"\n")
                            self.assertIn(b'"ev":"hello"', proc_we.stdout.readline())
                            err_eio_armed.set()
                            rc_we = proc_we.wait(timeout=4.0)
                        self.assertEqual(rc_we, 255)
                        self.assertTrue(proc_we._pump_err_ev.is_set())
                        self.assertEqual(len(spawned_we), 1)
                        self.assertFalse(_proc_alive(spawned_we[0].pid))
                    finally:
                        for p in spawned_we:
                            self._kill_pgid_best_effort(p.pid)
                        for s in (proc_we.stdout, proc_we.stderr):
                            s.close()

            # 2. Local deferred popen proxy forwarding write error (dst_fd EIO) also wakes supervisor & reaps child
            pid_pw = tmp_p / "wp_proxywrite.pid"
            pw_code = (
                f"import os, sys, time; open({str(pid_pw)!r}, 'w').write(str(os.getpid())); "
                "sys.stdin.buffer.readline(); print('trigger_proxy_write', flush=True); time.sleep(60)"
            )
            tr_pw = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-locpump",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", pw_code], **kw),
                poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.15,
            )

            def inject_proxy_write_eio(fd, data):
                if threading.current_thread().name == "transport-pump-out":
                    raise OSError(errno.EIO, "simulated proxy dst write EIO")
                return real_os_write(fd, data)

            proc_pw = tr_pw.popen(remote.command("n1"))
            try:
                with patch.object(sr.os, "write", side_effect=inject_proxy_write_eio):
                    proc_pw.stdin.write(b'{"op":"hello","mode":"watch","label":"n1"}\n')
                    rc_pw = proc_pw.wait(timeout=4.0)
                self.assertEqual(rc_pw, 255)
                self.assertTrue(proc_pw._pump_err_ev.is_set())
                self.assertFalse(_proc_alive(int(pid_pw.read_text().strip())))
            finally:
                if pid_pw.exists():
                    self._kill_pgid_best_effort(int(pid_pw.read_text().strip()))
                for s in (proc_pw.stdout, proc_pw.stderr):
                    s.close()

            # 3. Local Transport.run (direct & gateway, out & err): child exits rc=0 while pump hits EIO -> rc=255!
            for target_kind, target_name in [("agent", "n1"), ("ssh", "ext1")]:
                for err_stream in ("out", "err"):
                    with self.subTest(local_run_pump_eio=(target_kind, err_stream)):
                        emit_stream = "sys.stderr" if err_stream == "err" else "sys.stdout"
                        ok_exit_code = f"import sys; print('payload_chunk', file={emit_stream}, flush=True); sys.exit(0)"
                        tr_r = sr.Transport(
                            root, "n1", ["n1"], gateways={"ext1": "n1"},
                            owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                            epoch=None,
                            local_popen=lambda argv, c=ok_exit_code, **kw: real_popen([sys.executable, "-c", c], **kw),
                            poll_every=0.01, kill_grace_s=0.15,
                        )
                        target_name_th = f"local-run-{err_stream}"

                        def inject_run_eio(fd, n, th_name=target_name_th):
                            if threading.current_thread().name == th_name:
                                raise OSError(errno.EIO, "simulated local-run pump EIO")
                            return real_os_read(fd, n)

                        with patch.object(sr.os, "read", side_effect=inject_run_eio):
                            res = tr_r.run(remote.command(target_name), input=b'{"op":"hello","mode":"probe"}\n', timeout=5.0)
                        self.assertEqual(res.returncode, 255, "pump EIO must not be masked by child rc=0")
                        self.assertIn(b"pump_error", res.stderr)

            # 4. Normal EOF and intentional cancel do NOT falsely set pump_err_ev
            tr_ok = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-locpump",
                local_popen=lambda argv, **kw: real_popen(
                    [sys.executable, "-c", "import sys; sys.stdin.buffer.readline(); print('ok', flush=True)"], **kw
                ),
                poll_every=0.01, kill_grace_s=0.15,
            )
            p_ok = tr_ok.popen(remote.command("n1"))
            try:
                p_ok.stdin.write(b'{"op":"hello","mode":"probe"}\n')
                p_ok.stdin.close()
                self.assertEqual(p_ok.wait(timeout=4.0), 0)
                self.assertFalse(p_ok._pump_err_ev.is_set())
            finally:
                for s in (p_ok.stdout, p_ok.stderr):
                    s.close()

            tr_k = sr.Transport(
                root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                epoch="ep-locpump",
                local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(60)"], **kw),
                poll_every=0.01, kill_grace_s=0.15,
            )
            p_k = tr_k.popen(remote.command("n1"))
            try:
                p_k.stdin.write(b'{"op":"hello","mode":"watch","label":"n1"}\n')
                self.assertEqual(p_k.stdout.readline(), b"hi\n")
                p_k.kill()
                self.assertNotEqual(p_k.wait(timeout=4.0), 0)
                self.assertFalse(p_k._pump_err_ev.is_set(), "intentional cancel must not falsely report pump_error")
            finally:
                for s in (p_k.stdout, p_k.stderr):
                    s.close()

    def test_hostlink_ownership_exceptions_pinger_start_and_close_launch_races_direct_gateway_local_shared(self):
        """HostLink must retain full connection ownership across Popen, hello, pinger.start(), stdout read,
        and on_event() callbacks across direct/gateway and local/shared transports: exceptions immediately
        cancel & reap (or retain sticky failure preventing retirement/lock release), and close() racing Popen
        must never write hello or launch a child."""
        real_popen = subprocess.Popen
        real_kill_group = sr._kill_group
        real_thread_start = threading.Thread.start

        def make_quiet_watch(pid_file: Path, is_gateway: bool) -> str:
            boot_part = (
                "h = r.readline().split()\n"
                "assert len(h) == 3 and h[0] == b'LARKAGENT1' and h[1].isdigit()\n"
                "packed = r.read(int(h[1]))\n"
                "assert hashlib.sha256(packed).hexdigest().encode() == h[2]\n"
                "assert len(zlib.decompress(packed)) > 0\n"
            ) if is_gateway else ""
            return (
                "import hashlib, os, sys, time, zlib\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "r = sys.stdin.buffer\n"
                f"{boot_part}"
                "hello = r.readline()\n"
                "print('{\"ev\":\"hello\",\"version\":1}', flush=True)\n"
                "time.sleep(60)\n"
            )

        def independent_process_can_lock(lock_path: Path) -> bool:
            probe = (
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    print('ACQUIRED')\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "except BlockingIOError:\n"
                "    print('LOCKED')\n"
                "finally:\n"
                "    os.close(fd)\n"
            )
            r = subprocess.run([sys.executable, "-c", probe, str(lock_path)], capture_output=True, text=True, timeout=5.0)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip() == "ACQUIRED"

        # 1. on_event() raises OSError("state save failed") across local/shared x direct/gateway
        #    - Healthy reap: child & supervisor & pinger die immediately (without 5s owner check), quiesce=True & retired
        #    - Reap failure: link, backend, transport, and Leader.quiesce() all fail, leader stays active & lock held
        cases = [
            ("local_direct", False, False, False),
            ("local_gateway", False, True, False),
            ("shared_direct", True, False, False),
            ("shared_gateway", True, True, False),
            ("local_direct_reap_fail", False, False, True),
            ("shared_direct_reap_fail", True, False, True),
        ]
        for tag, is_shared, is_gateway, inject_reap_fail in cases:
            with self.subTest(on_event_exc=tag):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    home = tmp_p / "home"
                    root.mkdir(mode=0o700)
                    home.mkdir(mode=0o700)
                    _make_owner_file(home)

                    pid_file = tmp_p / f"{tag}.pid"
                    watch_code = make_quiet_watch(pid_file, is_gateway)
                    live_procs = []

                    def spawn_watch(argv, **kw):
                        p = real_popen([sys.executable, "-c", watch_code], **kw)
                        live_procs.append((p, p.pid))
                        return p

                    def maybe_fail_kill(proc, *, pgid=None, grace_s=sr.KILL_GRACE_S, log=None):
                        if inject_reap_fail and any(p is proc for p, _ in live_procs):
                            return False
                        return real_kill_group(proc, pgid=pgid, grace_s=grace_s, log=log)

                    label = ("ext2" if is_gateway else "n2") if is_shared else ("ext1" if is_gateway else "n1")
                    gateways = {"ext1": "n1", "ext2": "n2"}
                    owned = {"n1": "n1", "n2": "n2", "ext1": "ext1", "ext2": "ext2"}
                    sr.write_heartbeat(root, "n1", leader=True, bus="running")
                    sr.write_heartbeat(root, "n2", leader=False, bus="down")

                    remote_relay = None
                    stop_remote = threading.Event()
                    rth = None
                    if is_shared:
                        remote_relay = sr.Relay(
                            root, "n2", nodes=["n1", "n2"], gateways=gateways, owned_hosts=owned,
                            frontdesk_node="n1", popen=spawn_watch, poll_every=0.01,
                            owner_check_every=60.0, kill_grace_s=0.1,
                        )
                        rth = threading.Thread(target=remote_relay.serve, args=(stop_remote,), daemon=True)

                    cb_fired = threading.Event()
                    observed_proxy = []
                    held_locks = []
                    leader_box = []
                    orig_leader_lock = sb.leader_lock

                    def track_lk(r):
                        lk = orig_leader_lock(r)
                        held_locks.append(lk)
                        return lk

                    node_stop = threading.Event()

                    class CallbackErrLeader(sb.Leader):
                        def run(self_l):
                            leader_box.append(self_l)
                            try:
                                self_l.claim()
                                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                                sr.write_heartbeat(root, "n2", leader=False, bus="down")
                                orig_pop = self_l.transport.popen

                                def cap_pop(*a, **kw):
                                    pr = orig_pop(*a, **kw)
                                    observed_proxy.append(pr)
                                    return pr

                                def failing_on_event(lb, ev):
                                    if ev.get("ev") == "hello":
                                        cb_fired.set()
                                        raise OSError("state save failed")

                                link = remote.HostLink(
                                    label, label, failing_on_event, lambda m: None, popen=cap_pop,
                                )
                                backend = rb.RemoteBackend(
                                    {label: label}, owner="ou_test", send=lambda *a, **k: None,
                                    log=lambda m: None, link_factory=lambda *a, **k: link,
                                    state_path=root / "remote_state.json",
                                )
                                self_l._test_link = link
                                self_l._test_backend = backend
                                self_l.gm = type(
                                    "StubGM", (),
                                    {
                                        "adapter": type(
                                            "A", (),
                                            {
                                                "remote": type("R", (), {"backend": backend})(),
                                                "list_agents": lambda _s: [],
                                            },
                                        )(),
                                        "groups": {},
                                        "stop_and_join": lambda _s: backend.stop_and_join(timeout=3.0),
                                        "save": lambda _s: None,
                                    },
                                )()
                                backend.start(self_l.stop)
                                self.assertTrue(cb_fired.wait(5.0), f"{tag}: hello callback must run")
                                # Wait for the link worker thread to unwind its exception & finally teardown
                                for t in list(backend._threads):
                                    if t.name == f"remote-{label}":
                                        t.join(timeout=4.0)
                                        self.assertFalse(t.is_alive())
                                node_stop.set()
                                return "stopped"
                            finally:
                                self_l.quiesce(stop_bus_fn=lambda log=None: True)

                    class StubLocRel:
                        cleanup_ok = True

                        def serve(self, s):
                            s.wait()
                            return True

                        def cancel_epoch(self, ep):
                            return True

                    try:
                        with patch.object(sr, "_kill_group", side_effect=maybe_fail_kill), \
                             patch.object(sb, "leader_lock", side_effect=track_lk), \
                             patch.object(sb, "config_problem", return_value=""), \
                             patch.object(sb, "ensure_profile", return_value=""), \
                             patch.object(config, "SERVER_NODES", {"n1": "h1", "n2": "h2"}, create=True):
                            if rth is not None:
                                rth.start()
                            t0 = time.monotonic()
                            rc = sb.run_node(
                                "n1", root=root, stop=node_stop, log=lambda m: None,
                                leader_factory=lambda me, nodes, root, stop, transport, log: CallbackErrLeader(
                                    me, nodes, root=root, stop=stop, transport=sr.Transport(
                                        root, "n1", ["n1", "n2"], gateways=gateways, owned_hosts=owned,
                                        frontdesk_node="n1",
                                        local_popen=(spawn_watch if not is_shared else real_popen),
                                        poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.1,
                                    ), log=log, home=home, state_path=root / "server_state.json",
                                    groups_store=root / "groups.json",
                                    remote_state_path=root / "remote_state.json",
                                    style_state_path=root / "group_style.json",
                                    quiesce_timeout=3.0,
                                ),
                                relay_factory=lambda *a, **kw: StubLocRel(),
                                bus=lambda: ("down", None),
                                stop_own_bus=lambda log=None: True,
                                heartbeat_every=0.05, leader_poll=0.05, leader_cooldown=0.05,
                            )
                            elapsed = time.monotonic() - t0
                        ldr = leader_box[0]
                        self.assertEqual(len(observed_proxy), 1)
                        pr = observed_proxy[0]
                        self.assertTrue(pid_file.exists())
                        child_pid = int(pid_file.read_text().strip())
                        if not inject_reap_fail:
                            self.assertLess(elapsed, 4.5, f"{tag}: callback teardown must not wait for 5s/60s owner check")
                            self.assertEqual(rc, 0, f"{tag}: clean callback teardown must quiesce cleanly")
                            self.assertFalse(_proc_alive(child_pid), f"{tag}: child must be dead after callback error")
                            self.assertIsNotNone(pr.poll(), f"{tag}: proxy must have terminated")
                            if not is_shared:
                                self.assertFalse(pr._supervisor.is_alive())
                            self.assertIsNone(ldr._test_link.proc)
                            self.assertTrue(ldr._test_link.cleanup_ok)
                            self.assertTrue(ldr._test_link.join_pingers(timeout=0.5))
                            self.assertTrue(ldr.transport.cleanup_ok)
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "retired")
                            self.assertTrue(independent_process_can_lock(root / "leader.lock"))
                        else:
                            self.assertEqual(rc, 1, f"{tag}: failed reap after callback error must return rc=1")
                            self.assertTrue(_proc_alive(child_pid), f"{tag}: child genuinely remains alive")
                            self.assertFalse(ldr._test_link.stop_and_join(timeout=1.0))
                            self.assertFalse(ldr._test_backend.stop_and_join(timeout=1.0))
                            self.assertFalse(ldr.transport.cleanup_ok)
                            self.assertFalse(ldr.quiesce())
                            lst, _, _ = sr.read_leader_status(root)
                            self.assertEqual(lst, "active")
                            self.assertFalse(independent_process_can_lock(root / "leader.lock"))
                    finally:
                        stop_remote.set()
                        if rth is not None:
                            rth.join(timeout=5.0)
                        for p, g in live_procs:
                            real_kill_group(p, pgid=g, grace_s=0.05)
                        for lk in held_locks:
                            try:
                                lk.release()
                            except Exception:
                                pass

        # 2. stdout.readline() raises OSError AND pinger Thread.start() raises RuntimeError
        for fault_kind in ("stdout_read_error", "pinger_start_error"):
            for target_case in (("local_direct", False, False), ("local_gateway", False, True), ("shared_direct", True, False)):
                tname, is_shared, is_gateway = target_case
                if fault_kind == "stdout_read_error" and is_gateway:
                    continue
                with self.subTest(fault=fault_kind, target=tname):
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_p = Path(tmp)
                        root = tmp_p / "shared"
                        root.mkdir(mode=0o700)
                        _make_active_leader(root, node="n1", epoch="ep-b12-f")
                        sr.write_heartbeat(root, "n1", leader=True, bus="running")
                        sr.write_heartbeat(root, "n2", leader=False, bus="down")

                        pid_f = tmp_p / "fault.pid"
                        code = make_quiet_watch(pid_f, is_gateway)
                        live_p = []

                        def sp_f(argv, **kw):
                            p = real_popen([sys.executable, "-c", code], **kw)
                            live_p.append((p, p.pid))
                            return p

                        gateways = {"ext1": "n1"}
                        owned = {"n1": "n1", "n2": "n2", "ext1": "ext1"}
                        label = "n2" if is_shared else ("ext1" if is_gateway else "n1")
                        rel = None
                        stop_rel = threading.Event()
                        rth = None
                        if is_shared:
                            rel = sr.Relay(
                                root, "n2", nodes=["n1", "n2"], gateways=gateways, owned_hosts=owned,
                                popen=sp_f, poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.1,
                            )
                            rth = threading.Thread(target=rel.serve, args=(stop_rel,), daemon=True)
                            rth.start()
                        tr = sr.Transport(
                            root, "n1", ["n1", "n2"], gateways=gateways, owned_hosts=owned,
                            epoch="ep-b12-f",
                            local_popen=(sp_f if not is_shared else real_popen),
                            poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.1,
                        )
                        try:
                            if fault_kind == "stdout_read_error":
                                orig_pop = tr.popen

                                def wrap_read_err(*a, **kw):
                                    pr = orig_pop(*a, **kw)
                                    orig_rl = pr.stdout.readline
                                    calls = [0]

                                    def bad_rl(*ra, **rkw):
                                        calls[0] += 1
                                        if calls[0] == 1:
                                            return orig_rl(*ra, **rkw)
                                        raise OSError(errno.EIO, "simulated stdout read error")

                                    pr.stdout.readline = bad_rl
                                    return pr

                                link = remote.HostLink(label, label, lambda lb, ev: None, lambda m: None, popen=wrap_read_err)
                                with self.assertRaises(OSError):
                                    link.run_once(mode="watch")
                            else:
                                def fail_pinger_start(self_t):
                                    if self_t.name.startswith("pinger-"):
                                        raise RuntimeError("cannot start pinger thread")
                                    return real_thread_start(self_t)

                                link = remote.HostLink(label, label, lambda lb, ev: None, lambda m: None, popen=tr.popen)
                                with patch.object(threading.Thread, "start", fail_pinger_start):
                                    with self.assertRaises(RuntimeError):
                                        link.run_once(mode="watch")
                            if pid_f.exists():
                                self.assertFalse(_proc_alive(int(pid_f.read_text().strip())))
                            self.assertIsNone(link.proc)
                            self.assertTrue(link.stop_and_join(timeout=3.0))
                            self.assertTrue(tr.cleanup_ok)
                        finally:
                            stop_rel.set()
                            if rth is not None:
                                rth.join(timeout=5.0)
                            for p, g in live_p:
                                real_kill_group(p, pgid=g, grace_s=0.05)

        # 3. close() racing Popen / publication barrier across local/shared x direct/gateway:
        #    pending launch MUST NOT write hello or start a child!
        for tname, is_shared, is_gateway in (
            ("local_direct", False, False),
            ("local_gateway", False, True),
            ("shared_direct", True, False),
            ("shared_gateway", True, True),
        ):
            with self.subTest(close_race=tname):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    root.mkdir(mode=0o700)
                    _make_active_leader(root, node="n1", epoch="ep-b12-race")
                    sr.write_heartbeat(root, "n1", leader=True, bus="running")
                    sr.write_heartbeat(root, "n2", leader=False, bus="down")

                    spawn_count = [0]
                    hello_writes = [0]

                    def forbid_spawn(argv, **kw):
                        spawn_count[0] += 1
                        return real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)

                    gateways = {"ext1": "n1", "ext2": "n2"}
                    owned = {"n1": "n1", "n2": "n2", "ext1": "ext1", "ext2": "ext2"}
                    label = ("ext2" if is_gateway else "n2") if is_shared else ("ext1" if is_gateway else "n1")
                    rel = None
                    stop_rel = threading.Event()
                    rth = None
                    if is_shared:
                        rel = sr.Relay(
                            root, "n2", nodes=["n1", "n2"], gateways=gateways, owned_hosts=owned,
                            popen=forbid_spawn, poll_every=0.01, kill_grace_s=0.1,
                        )
                        rth = threading.Thread(target=rel.serve, args=(stop_rel,), daemon=True)
                        rth.start()
                    tr = sr.Transport(
                        root, "n1", ["n1", "n2"], gateways=gateways, owned_hosts=owned,
                        epoch="ep-b12-race",
                        local_popen=(forbid_spawn if not is_shared else real_popen),
                        poll_every=0.01, kill_grace_s=0.1,
                    )
                    in_popen = threading.Event()
                    release_popen = threading.Event()
                    orig_pop = tr.popen

                    def gated_popen(*a, **kw):
                        pr = orig_pop(*a, **kw)
                        orig_w = pr.stdin.write

                        def track_w(data):
                            hello_writes[0] += 1
                            return orig_w(data)

                        pr.stdin.write = track_w
                        in_popen.set()
                        release_popen.wait(5.0)
                        return pr

                    link = remote.HostLink(label, label, lambda lb, ev: None, lambda m: None, popen=gated_popen)
                    stop_res = []
                    try:
                        run_th = threading.Thread(target=lambda: link.run_once(mode="watch"), daemon=True)
                        run_th.start()
                        self.assertTrue(in_popen.wait(5.0))
                        # Close + stop_and_join concurrently while run_once is blocked inside popen()
                        stop_th = threading.Thread(target=lambda: stop_res.append(link.stop_and_join(timeout=5.0)), daemon=True)
                        stop_th.start()
                        deadline = time.monotonic() + 2.0
                        while not link._closed and time.monotonic() < deadline:
                            time.sleep(0.005)
                        self.assertTrue(link._closed)
                        release_popen.set()
                        run_th.join(timeout=5.0)
                        stop_th.join(timeout=5.0)
                        self.assertFalse(run_th.is_alive())
                        self.assertFalse(stop_th.is_alive())
                        self.assertEqual(stop_res, [True])
                        self.assertEqual(hello_writes[0], 0, f"{tname}: closed pending launch must never write hello")
                        self.assertEqual(spawn_count[0], 0, f"{tname}: closed pending launch must never spawn child")
                        self.assertIsNone(link.proc)
                        self.assertTrue(link.cleanup_ok)
                        self.assertTrue(tr.cleanup_ok)
                    finally:
                        release_popen.set()
                        stop_rel.set()
                        if rth is not None:
                            rth.join(timeout=5.0)

    def test_deferred_local_watch_and_probe_launch_and_eof_cancel_barriers_direct_and_gateway(self):
        """Closing HostLink during actual deferred local_popen(), right before writer.start(), mid-write,
        or while a probe hello is buffered before EOF must immediately revoke admission without blocking,
        deliver zero hello/input to any child, never spawn a buffered probe on close, and leave zero live
        PGIDs, writers, pumps, or supervisors across both direct agent and gateway ssh paths."""
        real_popen = subprocess.Popen
        real_kill_group = sr._kill_group
        real_writer_start = sr._AsyncStdinWriter.start

        def make_stdin_recorder(pid_file: Path, stdin_file: Path, is_gateway: bool, block_read: bool = False) -> str:
            if block_read:
                return (
                    "import os, sys, time\n"
                    f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                    "time.sleep(60)\n"
                )
            return (
                "import os, sys, time\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "raw = sys.stdin.buffer.read()\n"
                "if raw:\n"
                f"    open({str(stdin_file)!r}, 'wb').write(raw)\n"
                "time.sleep(60)\n"
            )

        # 1. Local direct & gateway WATCH: cancel during actual local_popen(), pre-writer, and mid-write
        for target_kind, label in (("direct", "n1"), ("gateway", "ext1")):
            is_gw = (target_kind == "gateway")
            for stage in ("during_local_popen", "pre_writer_start", "mid_writer"):
                with self.subTest(watch_cancel=(target_kind, stage)):
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_p = Path(tmp)
                        root = tmp_p / "shared"
                        root.mkdir(mode=0o700)
                        _make_active_leader(root, node="n1", epoch="ep-def-cancel")
                        sr.write_heartbeat(root, "n1", leader=True, bus="running")

                        pid_file = tmp_p / "child.pid"
                        stdin_file = tmp_p / "child_stdin.bin"
                        entered = threading.Event()
                        release = threading.Event()
                        spawned = []
                        proxies = []

                        code = make_stdin_recorder(pid_file, stdin_file, is_gw, block_read=(stage == "mid_writer"))

                        def local_popen_hook(argv, **kw):
                            if stage == "during_local_popen":
                                entered.set()
                                release.wait(5.0)
                            p = real_popen([sys.executable, "-c", code], **kw)
                            spawned.append((p, p.pid))
                            return p

                        def gated_writer_start(self_w):
                            if stage == "pre_writer_start":
                                entered.set()
                                release.wait(5.0)
                            elif stage == "mid_writer":
                                real_writer_start(self_w)
                                entered.set()
                                return
                            return real_writer_start(self_w)

                        tr = sr.Transport(
                            root, "n1", ["n1"], gateways={"ext1": "n1"},
                            owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                            epoch="ep-def-cancel", local_popen=local_popen_hook,
                            poll_every=0.01, owner_check_every=60.0, kill_grace_s=0.1,
                        )
                        orig_pop = tr.popen

                        def cap_pop(*a, **kw):
                            pr = orig_pop(*a, **kw)
                            proxies.append(pr)
                            return pr

                        link = remote.HostLink(label, label, lambda lb, ev: None, lambda m: None, popen=cap_pop)
                        try:
                            with patch.object(sr._AsyncStdinWriter, "start", gated_writer_start):
                                rth = threading.Thread(target=lambda: link.run_once(mode="watch"), daemon=True)
                                rth.start()
                                self.assertTrue(entered.wait(5.0), f"{target_kind}/{stage}: must reach barrier")
                                # Wait briefly in mid_writer so writer enters non-blocking pipe loop
                                if stage == "mid_writer":
                                    deadline = time.monotonic() + 2.0
                                    while not pid_file.exists() and time.monotonic() < deadline:
                                        time.sleep(0.01)
                                t0 = time.monotonic()
                                self.assertTrue(link.close(), f"{target_kind}/{stage}: close() must succeed")
                                close_dt = time.monotonic() - t0
                                self.assertLess(close_dt, 0.5, f"{target_kind}/{stage}: close() must not block on launch lock")
                                self.assertTrue(link._closed)
                                self.assertEqual(len(proxies), 1)
                                self.assertTrue(proxies[0]._killed)
                                release.set()
                                rth.join(timeout=5.0)
                                self.assertFalse(rth.is_alive())
                            self.assertTrue(link.stop_and_join(timeout=3.0))
                            self.assertIsNone(link.proc)
                            self.assertTrue(link.cleanup_ok)
                            self.assertTrue(tr.cleanup_ok)
                            pr = proxies[0]
                            self.assertTrue(pr._done_ev.is_set())
                            self.assertFalse(any(t.is_alive() for t in pr._pumps))
                            if pr._writer is not None:
                                self.assertFalse(pr._writer.is_alive())
                            if pr._supervisor is not None:
                                self.assertFalse(pr._supervisor.is_alive())
                            self.assertEqual(len(spawned), 1)
                            self.assertFalse(_proc_alive(spawned[0][1]), f"{target_kind}/{stage}: child must be reaped")
                            if stage in ("during_local_popen", "pre_writer_start"):
                                self.assertFalse(
                                    stdin_file.exists(),
                                    f"{target_kind}/{stage}: cancelled child must receive zero hello/bootstrap bytes",
                                )
                        finally:
                            release.set()
                            for p, g in spawned:
                                real_kill_group(p, pgid=g, grace_s=0.05)

        # 2. Local direct & gateway PROBE: hello buffered BEFORE EOF -> HostLink.close() & _stop_proc()
        #    MUST NOT commit EOF or spawn any child!
        for target_kind, label in (("direct", "n1"), ("gateway", "ext1")):
            with self.subTest(probe_cancel_before_eof=target_kind):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    root = tmp_p / "shared"
                    root.mkdir(mode=0o700)
                    _make_active_leader(root, node="n1", epoch="ep-probe-cancel")
                    sr.write_heartbeat(root, "n1", leader=True, bus="running")

                    spawn_count = [0]
                    spawned = []

                    def forbid_probe_spawn(argv, **kw):
                        spawn_count[0] += 1
                        p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
                        spawned.append((p, p.pid))
                        return p

                    tr = sr.Transport(
                        root, "n1", ["n1"], gateways={"ext1": "n1"},
                        owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                        epoch="ep-probe-cancel", local_popen=forbid_probe_spawn,
                        poll_every=0.01, kill_grace_s=0.1,
                    )
                    hello_buffered = threading.Event()
                    release_before_eof = threading.Event()
                    orig_pop = tr.popen

                    def gated_probe_pop(*a, **kw):
                        pr = orig_pop(*a, **kw)
                        orig_flush = pr.stdin.flush

                        def pause_after_hello_before_eof():
                            orig_flush()
                            hello_buffered.set()
                            release_before_eof.wait(5.0)

                        pr.stdin.flush = pause_after_hello_before_eof
                        return pr

                    link = remote.HostLink(label, label, lambda lb, ev: None, lambda m: None, popen=gated_probe_pop)
                    try:
                        rth = threading.Thread(target=lambda: link.run_once(mode="probe"), daemon=True)
                        rth.start()
                        self.assertTrue(hello_buffered.wait(5.0), f"{target_kind}: probe hello must be buffered")
                        self.assertEqual(spawn_count[0], 0, "no child before EOF")
                        self.assertTrue(link.close())
                        self.assertEqual(spawn_count[0], 0, f"{target_kind}: close() must NOT trigger probe EOF launch")
                        release_before_eof.set()
                        rth.join(timeout=5.0)
                        self.assertFalse(rth.is_alive())
                        self.assertEqual(spawn_count[0], 0, f"{target_kind}: probe must never spawn after close()")
                        self.assertTrue(link.stop_and_join(timeout=3.0))
                        self.assertIsNone(link.proc)
                        self.assertTrue(link.cleanup_ok)
                        self.assertTrue(tr.cleanup_ok)

                        # Direct _stop_proc(force_stop=True) on a buffered probe must also never spawn!
                        pr2 = tr.popen(remote.command(label))
                        try:
                            pr2.stdin.write(remote.payload() + json.dumps({"op": "hello", "mode": "probe", "label": label}).encode() + b"\n")
                            self.assertEqual(spawn_count[0], 0)
                            self.assertTrue(link._stop_proc(pr2, force_stop=True, timeout=3.0))
                            self.assertEqual(spawn_count[0], 0, f"{target_kind}: _stop_proc must NOT launch buffered probe")
                            self.assertTrue(tr.cleanup_ok)
                        finally:
                            for s in (pr2.stdout, pr2.stderr):
                                s.close()
                    finally:
                        release_before_eof.set()
                        for p, g in spawned:
                            real_kill_group(p, pgid=g, grace_s=0.05)

        # 3. Shared Relay PROBE with hello buffered before in.eof: close() writes kill and NOT in.eof -> 0 spawns!
        with self.subTest("shared_relay_probe_cancel_before_eof"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                root = tmp_p / "shared"
                root.mkdir(mode=0o700)
                _make_active_leader(root, node="n1", epoch="ep-rel-probe")
                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                sr.write_heartbeat(root, "n2", leader=False, bus="down")

                rel_spawns = [0]
                rel = sr.Relay(
                    root, "n2", nodes=["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                    popen=lambda argv, **kw: (rel_spawns.__setitem__(0, rel_spawns[0] + 1),
                                              real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw))[1],
                    poll_every=0.01, kill_grace_s=0.1,
                )
                stop_rel = threading.Event()
                rth_rel = threading.Thread(target=rel.serve, args=(stop_rel,), daemon=True)
                rth_rel.start()
                tr_s = sr.Transport(
                    root, "n1", ["n1", "n2"], owned_hosts={"n1": "n1", "n2": "n2"},
                    epoch="ep-rel-probe", poll_every=0.01, kill_grace_s=0.1,
                )
                buf_ev = threading.Event()
                rel_ev = threading.Event()
                seen_fp = []
                orig_pop = tr_s.popen

                def gated_shared_pop(*a, **kw):
                    fp = orig_pop(*a, **kw)
                    seen_fp.append(fp)
                    orig_fl = fp.stdin.flush

                    def pause_fl():
                        orig_fl()
                        buf_ev.set()
                        rel_ev.wait(5.0)

                    fp.stdin.flush = pause_fl
                    return fp

                link_s = remote.HostLink("n2", "n2", lambda lb, ev: None, lambda m: None, popen=gated_shared_pop)
                try:
                    th_s = threading.Thread(target=lambda: link_s.run_once(mode="probe"), daemon=True)
                    th_s.start()
                    self.assertTrue(buf_ev.wait(5.0))
                    self.assertTrue(link_s.close())
                    self.assertTrue((seen_fp[0].dir / "kill").exists())
                    self.assertFalse((seen_fp[0].dir / "in.eof").exists(), "killed FsProcess must not touch in.eof")
                    rel_ev.set()
                    th_s.join(timeout=5.0)
                    self.assertFalse(th_s.is_alive())
                    self.assertTrue(link_s.stop_and_join(timeout=3.0))
                    self.assertEqual(rel_spawns[0], 0, "shared Relay probe cancelled before EOF must not spawn child")
                    self.assertTrue(tr_s.cleanup_ok)
                finally:
                    rel_ev.set()
                    stop_rel.set()
                    rth_rel.join(timeout=5.0)

    def test_async_stdin_writer_real_fd_init_failure_fails_closed_across_all_paths(self):
        """Real FD non-blocking/selector initialization failures in _AsyncStdinWriter must fail closed
        immediately (zero blocking self._stdin.write fallback), notify supervision synchronously, reap
        PGID before waiting on writer.join(), and clean up writer/supervisor/worker across local run,
        deferred popen, and shared Relay (direct & gateway), while preserving genuine no-FD streams,
        normal EOF, and active cancellation."""
        import contextlib as _contextlib
        import selectors as _selectors

        payload_1m = self._make_store_files_payload(1024 * 1024)
        real_popen = subprocess.Popen
        real_set_blocking = os.set_blocking
        real_default_selector = _selectors.DefaultSelector
        real_kill_group = sr._kill_group
        writer_thread_prefixes = ("local-run-stdin", "transport-stdin-writer", "relay-in-")

        def _is_writer_thread() -> bool:
            return threading.current_thread().name.startswith(writer_thread_prefixes)

        class _WriteTrackingPipeProxy:
            """Transparent proxy over a real Popen stdin pipe that keeps its real OS fileno()
            while counting any high-level .write() fallback calls."""

            def __init__(self, inner, counter):
                self._inner = inner
                self._counter = counter

            def fileno(self):
                return self._inner.fileno()

            def write(self, data):
                self._counter[0] += 1
                return self._inner.write(data)

            def flush(self):
                return self._inner.flush()

            def close(self):
                return self._inner.close()

        @_contextlib.contextmanager
        def _inject_writer_init_fault(fault_kind: str):
            if fault_kind == "set_blocking_eio":
                def faulty_set_blocking(fd, blocking):
                    if _is_writer_thread() and blocking is False:
                        raise OSError(errno.EIO, "injected set_blocking EIO")
                    return real_set_blocking(fd, blocking)
                with patch.object(sr.os, "set_blocking", side_effect=faulty_set_blocking):
                    yield
            elif fault_kind == "selector_create_emfile":
                def faulty_selector():
                    if _is_writer_thread():
                        raise OSError(errno.EMFILE, "injected selector EMFILE")
                    return real_default_selector()
                with patch.object(sr.selectors, "DefaultSelector", side_effect=faulty_selector):
                    yield
            elif fault_kind == "selector_register_ebadf":
                class FaultyRegSelector:
                    def __init__(self):
                        self._inner = real_default_selector()

                    def register(self, fileobj, events, data=None):
                        if _is_writer_thread():
                            raise OSError(errno.EBADF, "injected register EBADF")
                        return self._inner.register(fileobj, events, data)

                    def select(self, timeout=None):
                        return self._inner.select(timeout=timeout)

                    def close(self):
                        return self._inner.close()

                with patch.object(sr.selectors, "DefaultSelector", side_effect=FaultyRegSelector):
                    yield
            else:
                raise AssertionError(f"unknown fault_kind={fault_kind}")

        # 1. Local run, local deferred popen (auto-wake & active cancel), and shared Relay (direct + gateway)
        for fault_kind in ("set_blocking_eio", "selector_create_emfile", "selector_register_ebadf"):
            for target_kind, label in (("direct", "n1"), ("gateway", "ext1")):
                with self.subTest(path="local_run", fault=fault_kind, target=target_kind):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp) / "shared"
                        _make_active_leader(root, node="n1", epoch="ep-fdinit-run")
                        sr.write_heartbeat(root, "n1", leader=True, bus="running")
                        spawned = []
                        fallback_writes = [0]

                        def nonreader_popen(argv, **kw):
                            p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
                            p.stdin = _WriteTrackingPipeProxy(p.stdin, fallback_writes)
                            spawned.append((p, p.pid))
                            return p

                        tr = sr.Transport(
                            root, "n1", ["n1"], gateways={"ext1": "n1"},
                            owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                            epoch="ep-fdinit-run", local_popen=nonreader_popen,
                            poll_every=0.01, kill_grace_s=0.1,
                        )
                        try:
                            with _inject_writer_init_fault(fault_kind):
                                t0 = time.monotonic()
                                cp = tr.run(
                                    remote.command(label),
                                    input=remote.payload() + payload_1m,
                                    timeout=5.0,
                                )
                                elapsed = time.monotonic() - t0
                            self.assertLess(elapsed, 3.0, f"blocking fallback hung: {elapsed:.2f}s")
                            self.assertEqual(fallback_writes[0], 0, "must never fall back to blocking stdin.write")
                            self.assertEqual(cp.returncode, 125)
                            self.assertIn(b"stdin_write_error", cp.stderr)
                            self.assertEqual(len(spawned), 1)
                            self.assertFalse(_proc_alive(spawned[0][1]), "non-reading child PGID must be reaped")
                            self.assertTrue(tr.cleanup_ok)
                        finally:
                            for p, g in spawned:
                                real_kill_group(p, pgid=g, grace_s=0.05)

                for cancel_mode in ("auto_wake", "active_cancel"):
                    with self.subTest(path="local_deferred_popen", fault=fault_kind, target=target_kind, mode=cancel_mode):
                        with tempfile.TemporaryDirectory() as tmp:
                            root = Path(tmp) / "shared"
                            _make_active_leader(root, node="n1", epoch="ep-fdinit-pop")
                            sr.write_heartbeat(root, "n1", leader=True, bus="running")
                            spawned = []
                            fallback_writes = [0]

                            def nonreader_popen(argv, **kw):
                                p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
                                p.stdin = _WriteTrackingPipeProxy(p.stdin, fallback_writes)
                                spawned.append((p, p.pid))
                                return p

                            tr = sr.Transport(
                                root, "n1", ["n1"], gateways={"ext1": "n1"},
                                owned_hosts={"n1": "n1", "ext1": "ext1"}, frontdesk_node="n1",
                                epoch="ep-fdinit-pop", local_popen=nonreader_popen,
                                poll_every=0.01, kill_grace_s=0.1,
                            )
                            pr = None
                            try:
                                with _inject_writer_init_fault(fault_kind):
                                    pr = tr.popen(remote.command(label))
                                    pr.stdin.write(remote.payload() + payload_1m)
                                    pr.stdin.close()
                                    if cancel_mode == "auto_wake":
                                        rc = pr.wait(timeout=3.0)
                                        self.assertNotEqual(rc, 0)
                                        self.assertTrue(pr._writer.failed())
                                        self.assertIsInstance(pr._writer.error(), OSError)
                                    else:
                                        self.assertTrue(
                                            pr.terminate_and_wait(timeout=1.5),
                                            "active cancel must terminate cleanly without blocking writer",
                                        )
                                        self.assertNotEqual(pr.returncode, 0)
                                    self.assertEqual(fallback_writes[0], 0, "must never fall back to blocking stdin.write")
                                    self.assertFalse(pr._writer.is_alive())
                                    self.assertFalse(pr._supervisor.is_alive())
                                    self.assertEqual(len(spawned), 1)
                                    self.assertFalse(_proc_alive(spawned[0][1]))
                                    self.assertTrue(pr.cleanup_ok)
                                    self.assertTrue(tr.cleanup_ok)
                            finally:
                                if pr is not None:
                                    for s in (pr.stdout, pr.stderr):
                                        try:
                                            s.close()
                                        except Exception:
                                            pass
                                for p, g in spawned:
                                    real_kill_group(p, pgid=g, grace_s=0.05)

                with self.subTest(path="shared_relay", fault=fault_kind, target=target_kind):
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp) / "shared"
                        _make_active_leader(root, node="n1", epoch="ep-fdinit-rel")
                        sr.write_heartbeat(root, "n1", leader=True, bus="running")
                        sr.write_heartbeat(root, "n2", leader=False, bus="down")
                        spawned = []
                        fallback_writes = [0]
                        rel_target = "n2" if target_kind == "direct" else "ext2"

                        def nonreader_popen(argv, **kw):
                            p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
                            p.stdin = _WriteTrackingPipeProxy(p.stdin, fallback_writes)
                            spawned.append((p, p.pid))
                            return p

                        rel = sr.Relay(
                            root, "n2", nodes=["n1", "n2"], gateways={"ext2": "n2"},
                            owned_hosts={"n1": "n1", "n2": "n2", "ext2": "ext2"}, frontdesk_node="n1",
                            popen=nonreader_popen, poll_every=0.01, kill_grace_s=0.1,
                        )
                        stop_rel = threading.Event()
                        rth = threading.Thread(target=rel.serve, args=(stop_rel,), daemon=True)
                        tr_s = sr.Transport(
                            root, "n1", ["n1", "n2"], gateways={"ext2": "n2"},
                            owned_hosts={"n1": "n1", "n2": "n2", "ext2": "ext2"}, frontdesk_node="n1",
                            epoch="ep-fdinit-rel", poll_every=0.01, kill_grace_s=0.1,
                        )
                        fp = None
                        try:
                            with _inject_writer_init_fault(fault_kind):
                                rth.start()
                                fp = tr_s.popen(remote.command(rel_target))
                                fp.stdin.write(remote.payload() + payload_1m)
                                fp.stdin.close()
                                rc = fp.wait(timeout=5.0)
                                self.assertNotEqual(rc, 0)
                                self.assertEqual(fallback_writes[0], 0, "must never fall back to blocking stdin.write")
                                exit_info = json.loads((fp.dir / "exit").read_text())
                                self.assertEqual(exit_info.get("why"), "stdin_write_error")
                                self.assertTrue(exit_info.get("cleaned"))
                                self.assertTrue(fp.cleanup_ok)
                                self.assertEqual(len(spawned), 1)
                                self.assertFalse(_proc_alive(spawned[0][1]))
                                fp.cleanup()
                            stop_rel.set()
                            rth.join(timeout=5.0)
                            self.assertFalse(rth.is_alive())
                            self.assertTrue(rel.cleanup_ok)
                            self.assertTrue(tr_s.cleanup_ok)
                        finally:
                            stop_rel.set()
                            if rth.ident is not None:
                                rth.join(timeout=5.0)
                            for p, g in spawned:
                                real_kill_group(p, pgid=g, grace_s=0.05)

        # 2. Teardown ordering: _kill_group MUST execute BEFORE writer.join() so a blocked writer cannot prevent kill
        with self.subTest("kill_group_runs_before_writer_join"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "shared"
                _make_active_leader(root, node="n1", epoch="ep-order")
                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                order_events = []
                writer_blocked = threading.Event()
                unblock_writer = threading.Event()
                spawned = []

                class BlockingNoFdStream:
                    def write(self, data):
                        writer_blocked.set()
                        unblock_writer.wait(5.0)
                        return len(data)

                    def flush(self):
                        pass

                    def close(self):
                        pass

                def popen_with_blocking_stream(argv, **kw):
                    p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
                    spawned.append((p, p.pid))
                    p.stdin.close()
                    p.stdin = BlockingNoFdStream()
                    return p

                def observing_kill_group(proc, **kw):
                    order_events.append("kill_group")
                    unblock_writer.set()
                    return real_kill_group(proc, **kw)

                tr = sr.Transport(
                    root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                    epoch="ep-order", local_popen=popen_with_blocking_stream,
                    poll_every=0.01, kill_grace_s=0.1,
                )
                pr = None
                try:
                    with patch.object(sr, "_kill_group", side_effect=observing_kill_group):
                        pr = tr.popen(remote.command("n1"))
                        pr.stdin.write(remote.payload() + json.dumps({"op": "hello", "mode": "watch", "label": "n1"}).encode() + b"\n")
                        self.assertTrue(writer_blocked.wait(3.0))
                        self.assertTrue(pr.terminate_and_wait(timeout=3.0))
                    self.assertIn("kill_group", order_events)
                    self.assertFalse(_proc_alive(spawned[0][1]))
                    self.assertTrue(tr.cleanup_ok)
                finally:
                    unblock_writer.set()
                    if pr is not None:
                        for s in (pr.stdout, pr.stderr):
                            try:
                                s.close()
                            except Exception:
                                pass
                    for p, g in spawned:
                        real_kill_group(p, pgid=g, grace_s=0.05)

        # 3. Genuine no-FD stream (io.BytesIO), normal real-pipe EOF, and active real-pipe cancel remain intact
        with self.subTest("compat_nofd_normal_eof_and_cancel"):
            buf = io.BytesIO()
            cancel_ev = threading.Event()
            w_nofd = sr._AsyncStdinWriter(buf, b"hello-no-fd\n", close_after_initial=True, cancel_ev=cancel_ev)
            w_nofd.start()
            self.assertTrue(w_nofd.wait_done(timeout=2.0))
            w_nofd.join(timeout=2.0)
            self.assertFalse(w_nofd.failed())
            self.assertIsNone(w_nofd.error())
            self.assertTrue(buf.closed)

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "shared"
                _make_active_leader(root, node="n1", epoch="ep-compat")
                sr.write_heartbeat(root, "n1", leader=True, bus="running")
                echo_code = "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(str(len(data)).encode())"
                tr_ok = sr.Transport(
                    root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                    epoch="ep-compat",
                    local_popen=lambda argv, **kw: real_popen([sys.executable, "-c", echo_code], **kw),
                    poll_every=0.01, kill_grace_s=0.1,
                )
                cp_ok = tr_ok.run(
                    remote.command("n1"),
                    input=remote.payload() + json.dumps({"op": "hello", "mode": "probe", "label": "n1"}).encode() + b"\n",
                    timeout=5.0,
                )
                self.assertEqual(cp_ok.returncode, 0)
                self.assertGreater(int(cp_ok.stdout.decode()), 0)
                self.assertTrue(tr_ok.cleanup_ok)

                # Active cancellation on healthy real pipe with 1 MiB store_files and non-reading child
                spawned_c = []
                tr_c = sr.Transport(
                    root, "n1", ["n1"], owned_hosts={"n1": "n1"}, frontdesk_node="n1",
                    epoch="ep-compat",
                    local_popen=lambda argv, **kw: (
                        spawned_c.append(real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw))
                        or spawned_c[-1]
                    ),
                    poll_every=0.01, kill_grace_s=0.1,
                )
                pr_c = None
                try:
                    pr_c = tr_c.popen(remote.command("n1"))
                    pr_c.stdin.write(remote.payload() + payload_1m)
                    pr_c.stdin.close()
                    self.assertTrue(pr_c.terminate_and_wait(timeout=2.0))
                    self.assertFalse(pr_c._writer.failed())
                    self.assertFalse(pr_c._writer.is_alive())
                    self.assertFalse(_proc_alive(spawned_c[0].pid))
                    self.assertTrue(tr_c.cleanup_ok)
                finally:
                    if pr_c is not None:
                        for s in (pr_c.stdout, pr_c.stderr):
                            try:
                                s.close()
                            except Exception:
                                pass
                    for p in spawned_c:
                        real_kill_group(p, pgid=p.pid, grace_s=0.05)

    def test_standalone_server_helpers_initialize_verified_owner_and_fail_closed_on_unsafe_file(self):
        """On a paired server deployment where generated config.py starts USER_OPEN_ID empty,
        standalone helper subprocesses (common.send, notify.py --dm / group action, workdoc.py
        cmd_init / retry_shares) must securely load the verified owner from server-owner.json,
        while config.py alone stays empty, Leader promotion still enforces OwnerStateError, and
        missing/unsafe/corrupt owner files fail closed."""
        real_run = subprocess.run
        cfg_text, _ = sb.render_config(
            "cli_bb112233445566aa77", {"n1": "h1"}, "srv-bot",
            frontdesk_node="n1", with_manifest=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            deploy = tmp_p / "deploy_router"
            deploy.mkdir(mode=0o700)
            (deploy / "config.py").write_text(cfg_text, encoding="utf-8")
            shutil.copy2(HERE / "clusters.test.json", deploy / "clusters.json")
            for src in ROUTER.glob("*.py"):
                if src.name == "config.py":
                    continue
                shutil.copy2(src, deploy / src.name)

            def run_in_deploy(home_dir: Path, code: str):
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": str(home_dir),
                    "PYTHONPATH": str(deploy),
                }
                return real_run(
                    [sys.executable, "-c", code],
                    cwd=str(deploy), env=env, capture_output=True, text=True, timeout=15.0,
                )

            # 1. Valid 0600 paired server-owner.json
            with self.subTest(case="valid_paired_owner"):
                home_ok = tmp_p / "home_ok"
                lb = home_ok / ".config" / "lark-bridge"
                lb.mkdir(parents=True, mode=0o700)
                os.chmod(lb, 0o700)
                sfx.secure_write_atomic(
                    lb / "server-owner.json",
                    (json.dumps({"version": 1, "open_id": "ou_pairedowner99", "chat_id": "oc_dm99",
                                 "paired_at": 1700000000}) + "\n").encode("utf-8"),
                    mode=0o600, check_parent_private=True,
                )
                # Importing config alone keeps USER_OPEN_ID empty (no unchecked read_text fallback)
                r_cfg = run_in_deploy(home_ok, "import config; print(repr(config.USER_OPEN_ID))")
                self.assertEqual(r_cfg.returncode, 0, r_cfg.stderr)
                self.assertEqual(r_cfg.stdout.strip(), "''")

                # Standalone helpers importing common / notify / workdoc securely initialize owner
                helper_probe = r"""
import io, json, sys
from pathlib import Path
from unittest.mock import patch
import config, common, notify, workdoc, levels

assert common.USER_OPEN_ID == "ou_pairedowner99", f"common={common.USER_OPEN_ID!r}"
assert config.USER_OPEN_ID == "ou_pairedowner99", f"config={config.USER_OPEN_ID!r}"

# common.send() default DM destination
sent_items = []
res = common.send("default dm test", sender=lambda item: (sent_items.append(item), (True, "om_1", ""))[1])
assert res == ["om_1"] and sent_items[0]["kind"] == "user" and sent_items[0]["target"] == "ou_pairedowner99", sent_items

# notify.py --dm
dm_calls = []
caller = {"role": "session", "name": "proj-a", "sessionId": "s1", "pid": 100, "kind": "claude"}
with patch.object(notify.identity, "calling_session", return_value=caller), \
     patch.object(common, "send", side_effect=lambda text, **kw: (dm_calls.append(kw), ["om_dm"])[1]), \
     patch.object(notify, "_open_log", lambda p: io.StringIO()), \
     patch("sys.stdout", new_callable=io.StringIO):
    try:
        notify.main(["--from", "proj-a", "--dm", "hello dm"])
    except SystemExit as exc:
        assert exc.code == 0, exc.code
assert dm_calls and dm_calls[0]["user_id"] == "ou_pairedowner99", dm_calls

# notify.py group action notification preserves owner @ mention
poster_owners = []
class CapPoster:
    def __init__(self, send, send_card, patch_card, owner=""):
        poster_owners.append(owner)
    def post(self, chat, level, text, session=""):
        return ["om_grp"]
with patch.object(notify.identity, "calling_session", return_value=caller), \
     patch.object(notify, "target_group", lambda sender, info=None: "oc_grp1"), \
     patch.object(levels, "Poster", CapPoster), \
     patch.object(levels, "note_sent", lambda *a, **k: None), \
     patch.object(notify, "_open_log", lambda p: io.StringIO()), \
     patch("sys.stdout", new_callable=io.StringIO):
    try:
        notify.main(["--from", "proj-a", "需要你：确认"])
    except SystemExit as exc:
        assert exc.code == 0, exc.code
assert poster_owners == ["ou_pairedowner99"], poster_owners

# workdoc.py cmd_init and retry_shares grant full_access to verified owner
init_shares = []
with patch.object(workdoc, "STATE_DIR", Path.home() / "wd_state"), \
     patch.object(workdoc, "group_for", return_value={"chat_id": "oc_grp1"}), \
     patch.object(workdoc, "refresh", return_value=[]), \
     patch.object(common, "lark", return_value=(True, {"data": {"document": {"document_id": "doc1", "url": "https://x/doc1"}}}, "")), \
     patch.object(workdoc, "share", side_effect=lambda doc_id, mtype, mid, perm: (init_shares.append((mtype, mid, perm)), (True, ""))[1]):
    workdoc.cmd_init("proj-a", {"title": "Spec"})
assert ("openid", "ou_pairedowner99", "full_access") in init_shares, init_shares

retry_shares = []
st_retry = {"doc_id": "doc1", "chat_id": "oc_grp1", "shares": {}}
with patch.object(workdoc, "share", side_effect=lambda doc_id, mtype, mid, perm: (retry_shares.append((mtype, mid, perm)), (True, ""))[1]):
    workdoc.retry_shares(st_retry, now=2000)
assert ("openid", "ou_pairedowner99", "full_access") in retry_shares, retry_shares

print("HELPERS_OK")
"""
                r_ok = run_in_deploy(home_ok, helper_probe)
                self.assertEqual(r_ok.returncode, 0, f"stdout={r_ok.stdout}\nstderr={r_ok.stderr}")
                self.assertIn("HELPERS_OK", r_ok.stdout)

            # 2. Missing / unsafe (0644, symlink) / corrupt owner files MUST fail closed in helpers AND Leader
            for bad_kind in ("missing", "mode_0644", "symlink", "corrupt_json"):
                with self.subTest(case=f"fail_closed_{bad_kind}"):
                    home_bad = tmp_p / f"home_{bad_kind}"
                    lb = home_bad / ".config" / "lark-bridge"
                    lb.mkdir(parents=True, mode=0o700)
                    os.chmod(lb, 0o700)
                    owner_p = lb / "server-owner.json"
                    payload_bad = (json.dumps({"version": 1, "open_id": "ou_attacker99", "chat_id": "oc_dm",
                                               "paired_at": 1700000000}) + "\n").encode("utf-8")
                    if bad_kind == "mode_0644":
                        owner_p.write_bytes(payload_bad)
                        os.chmod(owner_p, 0o644)
                    elif bad_kind == "symlink":
                        real_t = tmp_p / f"sym_target_{bad_kind}.json"
                        real_t.write_bytes(payload_bad)
                        os.chmod(real_t, 0o600)
                        owner_p.symlink_to(real_t)
                    elif bad_kind == "corrupt_json":
                        owner_p.write_bytes(b"{not-valid-json")
                        os.chmod(owner_p, 0o600)

                    bad_probe = f"""
import io, threading
from pathlib import Path
from unittest.mock import patch
import config, common, notify, workdoc, server_bridge as sb

assert common.USER_OPEN_ID == "", f"must fail closed: {{common.USER_OPEN_ID!r}}"
assert config.USER_OPEN_ID == "", f"must fail closed: {{config.USER_OPEN_ID!r}}"

# notify --dm must exit 1 without calling common.send
dm_calls = []
caller = {{"role": "session", "name": "proj-a", "sessionId": "s1", "pid": 100, "kind": "claude"}}
err_buf = io.StringIO()
with patch.object(notify.identity, "calling_session", return_value=caller), \
     patch.object(common, "send", side_effect=lambda *a, **kw: (dm_calls.append(a), ["om_x"])[1]), \
     patch("sys.stderr", err_buf):
    try:
        notify.main(["--from", "proj-a", "--dm", "hi"])
        raise AssertionError("notify --dm must exit non-zero without verified owner")
    except SystemExit as exc:
        assert exc.code == 1, exc.code
assert dm_calls == [], dm_calls
assert "no_verified_owner" in err_buf.getvalue(), err_buf.getvalue()

# workdoc must never grant openid full_access to tampered owner
shares = []
st_r = {{"doc_id": "doc1", "chat_id": "oc_g1", "shares": {{}}}}
with patch.object(workdoc, "share", side_effect=lambda d, mt, mid, p: (shares.append((mt, mid, p)), (True, ""))[1]):
    workdoc.retry_shares(st_r, now=2000)
assert all(mt != "openid" for mt, _, _ in shares), shares

# Leader promotion still enforces OwnerStateError on unsafe/corrupt files
if {bad_kind!r} != "missing":
    try:
        sb.Leader("n1", ["n1"], root=Path.home() / "shared", stop=threading.Event(),
                  transport=None, log=lambda m: None, home=Path.home())
        raise AssertionError("Leader must raise OwnerStateError")
    except sb.OwnerStateError:
        pass
print("FAIL_CLOSED_OK")
"""
                    r_bad = run_in_deploy(home_bad, bad_probe)
                    self.assertEqual(r_bad.returncode, 0, f"{bad_kind}: stdout={r_bad.stdout}\nstderr={r_bad.stderr}")
                    self.assertIn("FAIL_CLOSED_OK", r_bad.stdout)

    def test_remote_backend_concurrent_state_persistence_preserves_snapshot_ordering(self):
        """Concurrent RemoteBackend.on_event() updates from multiple HostLinks must never overwrite
        a newer committed remote_state.json snapshot with an older snapshot, must not hold self.lock
        across commit I/O, and must not advance _saved_state_seq when a commit fails."""
        sess_a = [{"sid": "sid-a", "pid": 101, "procStart": "1001", "name": "proj-a", "cwd": "/tmp/a",
                   "kind": "interactive", "entrypoint": "claude", "version": "1", "tmux": "s:0.0"}]
        sess_b = [{"sid": "sid-b", "pid": 202, "procStart": "2002", "name": "proj-b", "cwd": "/tmp/b",
                   "kind": "interactive", "entrypoint": "claude", "version": "1", "tmux": "s:0.1"}]

        class DummyLink:
            def __init__(self, label, target, on_event, log):
                self.label, self.target = label, target
                self.stats = {"state": "connected"}

            def _send(self, obj):
                pass

            def close(self):
                return True

        # 1. Host A mutates first and pauses BEFORE _persist_state while Host B mutates and commits both;
        #    when Host A resumes, it must NOT overwrite {hostA, hostB} with stale {hostA}.
        with self.subTest(case="older_caller_skipped_after_newer_commit"):
            with tempfile.TemporaryDirectory() as tmp:
                st_path = Path(tmp) / "remote_state.json"
                a_before_persist = threading.Event()
                release_a = threading.Event()
                commits = []

                def writer(path, snap):
                    commits.append(sorted(snap.keys()))
                    common.write_json(path, snap)

                backend = rb.RemoteBackend(
                    {"hostA": "hostA", "hostB": "hostB"},
                    owner="ou_owner", send=lambda *a, **k: None, log=lambda m: None,
                    link_factory=DummyLink, state_path=st_path, commit_writer=writer,
                )
                orig_persist = backend._persist_state
                a_tid = [None]

                def gated_persist(target_seq):
                    if threading.get_ident() == a_tid[0]:
                        a_before_persist.set()
                        release_a.wait(5.0)
                    return orig_persist(target_seq)

                backend._persist_state = gated_persist

                def run_a():
                    a_tid[0] = threading.get_ident()
                    backend.on_event("hostA", {"ev": "sessions", "sessions": sess_a, "gen": 1})

                ta = threading.Thread(target=run_a, daemon=True)
                ta.start()
                self.assertTrue(a_before_persist.wait(5.0))
                # Host B runs and commits both hostA and hostB
                backend.on_event("hostB", {"ev": "sessions", "sessions": sess_b, "gen": 1})
                release_a.set()
                ta.join(timeout=5.0)
                self.assertFalse(ta.is_alive())

                on_disk = json.loads(st_path.read_text(encoding="utf-8"))
                self.assertEqual(sorted(on_disk.keys()), ["hostA", "hostB"])
                self.assertTrue(on_disk["hostA"]["baseline_done"])
                self.assertTrue(on_disk["hostB"]["baseline_done"])
                self.assertIn("sid-a", on_disk["hostA"]["remember"])
                self.assertIn("sid-b", on_disk["hostB"]["remember"])
                self.assertEqual(commits, [["hostA", "hostB"]], "superseded save must be skipped")

        # 2. Host A enters commit I/O first and pauses inside writer; Host B mutates without deadlocking
        #    on self.lock and queues behind _state_save_lock so disk ends monotonically with {hostA, hostB}.
        with self.subTest(case="in_flight_commit_serialized_and_lock_free"):
            with tempfile.TemporaryDirectory() as tmp:
                st_path = Path(tmp) / "remote_state.json"
                a_in_writer = threading.Event()
                release_a = threading.Event()
                commits = []

                def blocking_writer(path, snap):
                    keys = sorted(snap.keys())
                    commits.append(keys)
                    if len(commits) == 1:
                        a_in_writer.set()
                        release_a.wait(5.0)
                    common.write_json(path, snap)

                backend = rb.RemoteBackend(
                    {"hostA": "hostA", "hostB": "hostB"},
                    owner="ou_owner", send=lambda *a, **k: None, log=lambda m: None,
                    link_factory=DummyLink, state_path=st_path, commit_writer=blocking_writer,
                )
                ta = threading.Thread(
                    target=backend.on_event, args=("hostA", {"ev": "sessions", "sessions": sess_a, "gen": 1}),
                    daemon=True,
                )
                ta.start()
                self.assertTrue(a_in_writer.wait(5.0))
                # Verify self.lock is NOT held during commit I/O: Host B mutates self.state immediately
                tb = threading.Thread(
                    target=backend.on_event, args=("hostB", {"ev": "sessions", "sessions": sess_b, "gen": 1}),
                    daemon=True,
                )
                tb.start()
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    with backend.lock:
                        if "hostB" in backend.state:
                            break
                    time.sleep(0.01)
                with backend.lock:
                    self.assertIn("hostB", backend.state, "self.lock must not be held during disk commit")
                release_a.set()
                ta.join(timeout=5.0)
                tb.join(timeout=5.0)
                self.assertFalse(ta.is_alive())
                self.assertFalse(tb.is_alive())

                on_disk = json.loads(st_path.read_text(encoding="utf-8"))
                self.assertEqual(sorted(on_disk.keys()), ["hostA", "hostB"])
                self.assertEqual(commits, [["hostA"], ["hostA", "hostB"]])

        # 3. A failed commit must NOT advance _saved_state_seq, allowing a subsequent save to persist both
        with self.subTest(case="failed_commit_does_not_advance_saved_seq"):
            with tempfile.TemporaryDirectory() as tmp:
                st_path = Path(tmp) / "remote_state.json"
                fail_first = [True]

                def flaky_writer(path, snap):
                    if fail_first[0]:
                        fail_first[0] = False
                        raise OSError(errno.EIO, "transient write failure")
                    common.write_json(path, snap)

                backend = rb.RemoteBackend(
                    {"hostA": "hostA", "hostB": "hostB"},
                    owner="ou_owner", send=lambda *a, **k: None, log=lambda m: None,
                    link_factory=DummyLink, state_path=st_path, commit_writer=flaky_writer,
                )
                with self.assertRaises(OSError):
                    backend.on_event("hostA", {"ev": "sessions", "sessions": sess_a, "gen": 1})
                self.assertEqual(backend._saved_state_seq, 0)
                backend.on_event("hostB", {"ev": "sessions", "sessions": sess_b, "gen": 1})
                on_disk = json.loads(st_path.read_text(encoding="utf-8"))
                self.assertEqual(sorted(on_disk.keys()), ["hostA", "hostB"])

    def test_remember_batches_match_hostlink_wire_encoding_for_cjk_paths_end_to_end(self):
        """Remember-batch sizing (including single-record cap) and HostLink._send() must share the
        exact same wire serializer so non-ASCII/CJK records never exceed the 65,536-byte watch
        frame limit across server_relay and remote_agent."""
        # 50 individually valid CJK records (~1300+ bytes each if ASCII-escaped -> >67 KiB under default json.dumps)
        cjk_dir = "/用户/项目目录/" + ("测试路径开发工作区" * 20)
        recs_50 = [
            {
                "pid": 1000 + i,
                "sid": f"sid-cjk-{i:03d}",
                "name": f"中文会话-{i:03d}-任务名称",
                "cwd": f"{cjk_dir}/子项目_{i:03d}",
                "kind": "interactive",
                "entrypoint": "claude",
                "version": "1.0.0",
                "tmux": f"s{i}:0.0",
                "procStart": f"{10000 + i}",
                "seen": 1700000000 + i,
            }
            for i in range(50)
        ]
        # Confirm that default ASCII-escaped json.dumps would have blown past 65,536 bytes!
        legacy_wire = (json.dumps({"op": "remember", "records": recs_50}) + "\n").encode("utf-8")
        self.assertGreater(len(legacy_wire), ra.WATCH_FRAME_MAX, "fixture must reproduce legacy ASCII-escape overflow")

        # Longer CJK records forcing multiple batches under compact UTF-8, plus 1 individually oversized record
        long_cjk_dir = "/用户/超长中文工作目录/" + ("深度学习实验记录目录" * 45)
        recs_multi = [
            dict(recs_50[0], pid=2000 + i, sid=f"sid-long-{i:03d}", cwd=f"{long_cjk_dir}/run_{i:03d}")
            for i in range(60)
        ]
        oversized_rec = dict(recs_50[0], pid=9999, sid="sid-huge", cwd="/" + ("汉" * 25000))

        for label_case, records, expected_sids in (
            ("cjk_50_records", recs_50, {r["sid"] for r in recs_50}),
            ("cjk_60_multi_batch_plus_oversized", recs_multi + [oversized_rec], {r["sid"] for r in recs_multi}),
        ):
            with self.subTest(case=label_case):
                batches = list(rb.iter_remember_batches(records))
                self.assertGreaterEqual(len(batches), 1)
                if label_case == "cjk_60_multi_batch_plus_oversized":
                    self.assertGreater(len(batches), 1, "60 long CJK records must split across multiple batches")

                # Transmit through real HostLink._send() driven by RemoteBackend.on_event("hello")
                wire_buf = io.BytesIO()

                class FakeProc:
                    def __init__(self, buf):
                        self.stdin = buf

                def make_link(lb, tgt, on_ev, log):
                    lk = remote.HostLink(lb, tgt, on_ev, log)
                    lk.proc = FakeProc(wire_buf)
                    return lk

                initial = {"n1": {"remember": {r["sid"]: r for r in records}}}
                with tempfile.TemporaryDirectory() as tmp:
                    backend = rb.RemoteBackend(
                        {"n1": "n1"}, owner="ou_owner", send=lambda *a, **k: None, log=lambda m: None,
                        link_factory=make_link, state_path=Path(tmp) / "remote_state.json",
                        initial_state=initial,
                    )
                    backend.on_event("n1", {"ev": "hello"})

                raw_wire = wire_buf.getvalue()
                raw_lines = raw_wire.splitlines(keepends=True)
                self.assertEqual(len(raw_lines), len(batches))
                for raw_line, batch in zip(raw_lines, batches):
                    expected_bytes = remote.encode_frame({"op": "remember", "records": batch})
                    self.assertEqual(raw_line, expected_bytes, "HostLink._send bytes must equal sizing bytes")
                    self.assertLessEqual(len(raw_line), rb.REMEMBER_BATCH_MAX_BYTES)
                    self.assertLessEqual(len(raw_line), ra.WATCH_FRAME_MAX)
                    # Validate through server_relay's exact watch-frame validator
                    parsed = sfx.strict_loads(raw_line[:-1], max_depth=sfx.JSON_MAX_DEPTH, require_object=True)
                    ok_v, why_v = sr.validate_watch_frame(parsed)
                    self.assertTrue(ok_v, f"server_relay rejected frame: {why_v}")

                # Feed exact raw wire bytes into real remote_agent.Agent.read_stdin()
                emitted = []
                agent = ra.Agent(out=type("Out", (), {
                    "write": lambda _s, s: emitted.append(json.loads(s)),
                    "flush": lambda _s: None,
                })())
                agent.read_stdin(io.BytesIO(raw_wire))
                errors = [e for e in emitted if e.get("ev") == "error"]
                self.assertEqual(errors, [], f"remote_agent emitted errors on CJK remember frames: {errors}")
                self.assertEqual(set(agent.remembered.keys()), expected_sids)
                self.assertNotIn("sid-huge", agent.remembered)
                for r in records:
                    if r["sid"] in expected_sids:
                        self.assertEqual(agent.remembered[r["sid"]]["cwd"], r["cwd"])
                        self.assertEqual(agent.remembered[r["sid"]]["name"], r["name"])


class FrontdeskExecutorLifecycleTests(unittest.TestCase):
    """Subprocess and end-to-end lifecycle regressions for server_frontdesk_exec.py."""

    @staticmethod
    def _make_isolated_exec(tmp_p: Path, claude_bin: Path, agy_bin: Path, home: Path):
        iso_dir = tmp_p / "iso_exec"
        iso_dir.mkdir(mode=0o700, exist_ok=True)
        shutil.copy2(ROUTER / "server_frontdesk_exec.py", iso_dir / "server_frontdesk_exec.py")
        _, manifest = sb.render_config(
            "cli_a1b2c3d4e5f6", {"n1": "n1"}, frontdesk_node="n1",
            tools={"CLAUDE": str(claude_bin), "AGY": str(agy_bin)}, with_manifest=True,
        )
        _write_private(iso_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest))
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": "",
        }
        return iso_dir, env

    @staticmethod
    def _write_python_exe(path: Path, body: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
        os.chmod(path, 0o755)
        return path

    @staticmethod
    def _wait_proc_dead(pid: int, timeout: float = 3.0) -> bool:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            if not _proc_alive(pid):
                return True
            time.sleep(0.02)
        return not _proc_alive(pid)

    def test_executor_detects_direct_engine_exit_while_descendant_streams_stdout_and_unblocks_frontdesk(self):
        """When the direct engine exits while a descendant continues writing to inherited stdout,
        server_frontdesk_exec.py must detect proc.poll(), bound post-exit draining, deliver the final
        result, and exit so outer FrontDesk cleans up the PGID and processes subsequent turns."""
        claude_req = {
            "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
            "prompt": "run noisy child",
            "options": {
                "model": "sonnet", "effort": "medium",
                "resume": None, "parent_session": None, "fresh_next": True,
                "system": "", "permission_mode": "bypass", "timeout_s": 0,
            },
        }

        # 1 & 2: Isolated python3 -I executor under tight-loop flood AND steady 15ms descendant writes
        for mode_name, sleep_expr in (("tight_flood", "0.0"), ("steady_15ms", "0.015")):
            with self.subTest(descendant_mode=mode_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    home = tmp_p / "home"
                    home.mkdir(mode=0o700)
                    desc_pid_file = tmp_p / "desc.pid"
                    fake_claude = self._write_python_exe(
                        tmp_p / "bin" / "claude",
                        f"""import json, os, signal, subprocess, sys, time
desc_code = '''import os, signal, sys, time
signal.signal(signal.SIGPIPE, signal.SIG_IGN)
open(sys.argv[1], "w").write(str(os.getpid()))
delay = float(sys.argv[2])
nl = chr(10)
while True:
    try:
        sys.stdout.write("descendant-noise-line" + nl)
        sys.stdout.flush()
    except OSError:
        time.sleep(0.05)
    if delay > 0:
        time.sleep(delay)
'''
subprocess.Popen([sys.executable, "-c", desc_code, {str(desc_pid_file)!r}, {sleep_expr!r}])
dl = time.monotonic() + 3.0
while not os.path.exists({str(desc_pid_file)!r}) and time.monotonic() < dl:
    time.sleep(0.01)
time.sleep(0.03)
print(json.dumps({{
    "type": "result", "subtype": "success",
    "session_id": "aaaa1111-1111-1111-1111-111111111111",
    "result": "claude finished ok",
}}), flush=True)
sys.exit(0)
""",
                    )
                    fake_agy = self._write_python_exe(tmp_p / "bin" / "agy", "import sys; sys.exit(0)\n")
                    iso_dir, env = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)

                    t0 = time.monotonic()
                    proc = subprocess.Popen(
                        [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        cwd=str(iso_dir), env=env, start_new_session=True,
                    )
                    out_chunks = []

                    def _drain():
                        while True:
                            chunk = proc.stdout.read(65536)
                            if not chunk:
                                break
                            out_chunks.append(chunk)

                    rth = threading.Thread(target=_drain, daemon=True)
                    rth.start()
                    try:
                        proc.stdin.write((json.dumps(claude_req) + "\n").encode("utf-8"))
                        proc.stdin.close()
                        rc = proc.wait(timeout=4.0)
                        elapsed = time.monotonic() - t0
                        rth.join(timeout=3.0)
                        self.assertFalse(rth.is_alive(), "executor stdout must reach EOF promptly")
                        self.assertEqual(rc, 0)
                        self.assertLess(elapsed, 3.0, f"{mode_name}: executor hung ({elapsed:.2f}s)")
                        self.assertTrue(desc_pid_file.exists(), f"{mode_name}: descendant must have started")
                        out_text = b"".join(out_chunks).decode("utf-8", errors="replace")
                        self.assertIn("descendant-noise-line", out_text)
                        self.assertIn("claude finished ok", out_text)
                        self.assertFalse((iso_dir / "frontdesk.process.json").exists())
                    finally:
                        sr._kill_group(proc, pgid=proc.pid, grace_s=0.1)
                        rth.join(timeout=2.0)
                        for s in (proc.stdin, proc.stdout):
                            try:
                                if s and not s.closed:
                                    s.close()
                            except OSError:
                                pass
                        if desc_pid_file.exists():
                            dpid = int(desc_pid_file.read_text().strip())
                            self.assertTrue(self._wait_proc_dead(dpid, timeout=3.0))

        # 3: End-to-end FrontDesk delivers Turn 1 reply, kills descendant PGID, and completes Turn 2
        with self.subTest(case="end_to_end_frontdesk_cleans_descendant_and_runs_next_turn"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                home = tmp_p / "home"
                home.mkdir(mode=0o700)
                root = tmp_p / "shared"
                _make_active_leader(root, node="n1", epoch="ep-cr4")
                desc_pid_file = tmp_p / "fd_desc.pid"
                turn_file = tmp_p / "turn_count.txt"
                fake_claude = self._write_python_exe(
                    tmp_p / "bin" / "claude",
                    f"""import json, os, signal, subprocess, sys, time
turn_f = {str(turn_file)!r}
n = int(open(turn_f).read().strip()) + 1 if os.path.exists(turn_f) else 1
open(turn_f, "w").write(str(n))
if n == 1:
    desc_code = '''import os, signal, sys, time
signal.signal(signal.SIGPIPE, signal.SIG_IGN)
open(sys.argv[1], "w").write(str(os.getpid()))
nl = chr(10)
while True:
    try:
        sys.stdout.write("noisy-turn1-descendant" + nl)
        sys.stdout.flush()
    except OSError:
        time.sleep(0.05)
    time.sleep(0.005)
'''
    subprocess.Popen([sys.executable, "-c", desc_code, {str(desc_pid_file)!r}])
    dl = time.monotonic() + 3.0
    while not os.path.exists({str(desc_pid_file)!r}) and time.monotonic() < dl:
        time.sleep(0.01)
    time.sleep(0.03)
    print(json.dumps({{
        "type": "result", "subtype": "success",
        "session_id": "bbbb1111-1111-1111-1111-111111111111",
        "result": "turn 1 reply ok",
    }}), flush=True)
else:
    print(json.dumps({{
        "type": "result", "subtype": "success",
        "session_id": "bbbb1111-1111-1111-1111-111111111111",
        "result": "turn 2 reply ok",
    }}), flush=True)
sys.exit(0)
""",
                )
                fake_agy = self._write_python_exe(tmp_p / "bin" / "agy", "import sys; sys.exit(0)\n")
                iso_dir, _ = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)
                tr_local = sr.Transport(
                    root, "n1", ["n1"], owned_hosts={"n1": "n1"},
                    frontdesk_node="n1", epoch="ep-cr4",
                )
                try:
                    with patch.dict(os.environ, {"HOME": str(home)}), \
                         patch.object(sfd, "HERE", iso_dir), \
                         patch.object(sr, "HERE", iso_dir), \
                         patch.object(config, "FRONTDESK_NODE", "n1", create=True), \
                         patch.object(config, "CLAUDE_WORKDIR", "~/lark-bridge-frontdesk", create=True), \
                         patch.object(config, "CLAUDE_MODEL", "sonnet", create=True), \
                         patch.object(config, "FRONTDESK_ENGINE", "claude", create=True), \
                         patch.object(config, "FRONTDESK_PERMISSION", "bypassPermissions", create=True):
                        fd_state = {}
                        desk = sfd.FrontDesk(
                            fd_state, lambda: None,
                            sfd.spawner(tr_local, "n1", root=root, exec_path=iso_dir / "server_frontdesk_exec.py"),
                            node="n1",
                        )
                        t0 = time.monotonic()
                        r1 = desk.run("first turn")
                        self.assertEqual(r1, "turn 1 reply ok")
                        self.assertLess(time.monotonic() - t0, 4.0)
                        self.assertTrue(desc_pid_file.exists())
                        dpid = int(desc_pid_file.read_text().strip())
                        self.assertTrue(self._wait_proc_dead(dpid, timeout=3.0),
                                        "outer FrontDesk must reap descendant PGID after executor exits")
                        r2 = desk.run("second turn")
                        self.assertEqual(r2, "turn 2 reply ok")
                        self.assertFalse((iso_dir / "frontdesk.process.json").exists())
                finally:
                    if desc_pid_file.exists():
                        dpid = int(desc_pid_file.read_text().strip())
                        if _proc_alive(dpid):
                            try:
                                os.kill(dpid, signal.SIGKILL)
                            except OSError:
                                pass

        # 4: Oversized >1 MiB single event emitted right before exit is still rejected
        with self.subTest(case="oversized_event_before_exit_still_rejected"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                home = tmp_p / "home"
                home.mkdir(mode=0o700)
                fake_claude = self._write_python_exe(
                    tmp_p / "bin" / "claude",
                    "import sys\nsys.stdout.write('x' * (1024 * 1024 + 64) + '\\n')\nsys.stdout.flush()\n",
                )
                fake_agy = self._write_python_exe(tmp_p / "bin" / "agy", "import sys; sys.exit(0)\n")
                iso_dir, env = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)
                res = subprocess.run(
                    [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                    input=(json.dumps(claude_req) + "\n").encode("utf-8"),
                    cwd=str(iso_dir), env=env, capture_output=True, timeout=10,
                )
                self.assertEqual(res.returncode, 2)
                self.assertIn(b"event_too_large", res.stdout)

    def test_executor_preserves_wrapper_deadline_and_cancellation_after_stdout_eof(self):
        """If an engine closes fd 1 (stdout EOF) while remaining alive, server_frontdesk_exec.py
        must keep supervising the child under both the agy wrapper deadline and SIGTERM cancellation,
        while still returning normal exit codes cleanly."""

        def make_agy_req(timeout_s: int = 1) -> dict:
            return {
                "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "agy",
                "prompt": "close stdout and sleep",
                "options": {
                    "model": "gemini-3-flash", "effort": "",
                    "resume": None, "fresh_next": True,
                    "rules_text": "# test rules\n",
                    "permission_mode": "bypass",
                    "timeout_s": timeout_s,
                },
            }

        claude_req = {
            "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
            "prompt": "close stdout and sleep",
            "options": {
                "model": "sonnet", "effort": "medium",
                "resume": None, "parent_session": None, "fresh_next": True,
                "system": "", "permission_mode": "bypass", "timeout_s": 0,
            },
        }

        # 1: Real untouched standalone python3 -I CLI enforces the exact 11s wrapper deadline (timeout_s=1)
        with self.subTest(case="standalone_agy_stdout_eof_real_11s_wrapper_deadline"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                home = tmp_p / "home"
                home.mkdir(mode=0o700)
                child_pid_file = tmp_p / "agy.pid"
                fake_claude = self._write_python_exe(tmp_p / "bin" / "claude", "import sys; sys.exit(0)\n")
                fake_agy = self._write_python_exe(
                    tmp_p / "bin" / "agy",
                    f"""import os, time
open({str(child_pid_file)!r}, "w").write(str(os.getpid()))
os.close(1)
time.sleep(60)
""",
                )
                iso_dir, env = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)
                t0 = time.monotonic()
                proc = subprocess.Popen(
                    [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=str(iso_dir), env=env, start_new_session=True,
                )
                try:
                    out_bytes, err_bytes = proc.communicate(
                        input=(json.dumps(make_agy_req(1)) + "\n").encode("utf-8"),
                        timeout=16.0,
                    )
                    elapsed = time.monotonic() - t0
                    self.assertEqual(proc.returncode, 124, f"stdout={out_bytes!r} stderr={err_bytes!r}")
                    self.assertGreaterEqual(elapsed, 10.5)
                    self.assertLess(elapsed, 15.0, f"wrapper deadline missed ({elapsed:.2f}s)")
                    lines = [json.loads(ln) for ln in out_bytes.decode("utf-8").splitlines() if ln.strip()]
                    self.assertIn({"type": "bridge_error", "code": "turn_timeout"}, lines)
                    self.assertTrue(child_pid_file.exists())
                    cpid = int(child_pid_file.read_text().strip())
                    self.assertTrue(self._wait_proc_dead(cpid, timeout=2.0))
                    self.assertFalse((iso_dir / "frontdesk.process.json").exists())
                finally:
                    sr._kill_group(proc, pgid=proc.pid, grace_s=0.1)

        # 2: Fast in-process SIGTERM-ignoring agy + partial JSON tail (no newline) -> SIGKILL + clean JSONL
        with self.subTest(case="agy_stdout_eof_sigkill_escalation_and_partial_tail_newline"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                home = tmp_p / "home"
                home.mkdir(mode=0o700)
                child_pid_file = tmp_p / "agy_ign.pid"
                fake_claude = self._write_python_exe(tmp_p / "bin" / "claude", "import sys; sys.exit(0)\n")
                fake_agy = self._write_python_exe(
                    tmp_p / "bin" / "agy",
                    f"""import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open({str(child_pid_file)!r}, "w").write(str(os.getpid()))
sys.stdout.write('{{"event":"init","conversation_id":"33333333-3333-3333-3333-333333333333"}}')
sys.stdout.flush()
os.close(1)
time.sleep(60)
""",
                )
                iso_dir, _ = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)
                out_buf = io.BytesIO()
                t0 = time.monotonic()
                orig_term = sfx._terminate_child
                with patch.object(sfx, "_terminate_child", side_effect=lambda p, grace_s=0.2: orig_term(p, grace_s=0.2)):
                    rc = sfx.main(
                        io.BytesIO((json.dumps(make_agy_req(1)) + "\n").encode("utf-8")),
                        script_dir=iso_dir, home=home, out_stream=out_buf, wrapper_grace_s=0.2,
                    )
                elapsed = time.monotonic() - t0
                self.assertEqual(rc, 124)
                self.assertLess(elapsed, 4.0)
                raw_lines = [ln for ln in out_buf.getvalue().decode("utf-8").splitlines() if ln.strip()]
                parsed = [json.loads(ln) for ln in raw_lines]
                self.assertEqual(len(parsed), 2, parsed)
                self.assertEqual(parsed[0]["event"], "init")
                self.assertEqual(parsed[1], {"type": "bridge_error", "code": "turn_timeout"})
                self.assertTrue(child_pid_file.exists())
                cpid = int(child_pid_file.read_text().strip())
                self.assertTrue(self._wait_proc_dead(cpid, timeout=2.0))
                self.assertFalse((iso_dir / "frontdesk.process.json").exists())

        # 3: Standalone python3 -I SIGTERM cancels sleeping claude/agy promptly after stdout EOF
        for kind, req in (("claude", claude_req), ("agy", make_agy_req(60))):
            with self.subTest(case=f"standalone_{kind}_stdout_eof_sigterm_cancel"):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = Path(tmp)
                    home = tmp_p / "home"
                    home.mkdir(mode=0o700)
                    child_pid_file = tmp_p / f"{kind}_eof.pid"
                    closed_marker = tmp_p / f"{kind}_closed.flag"
                    script_body = f"""import os, time
open({str(child_pid_file)!r}, "w").write(str(os.getpid()))
os.close(1)
open({str(closed_marker)!r}, "w").write("closed")
time.sleep(60)
"""
                    fake_claude = self._write_python_exe(tmp_p / "bin" / "claude", script_body)
                    fake_agy = self._write_python_exe(tmp_p / "bin" / "agy", script_body)
                    iso_dir, env = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)
                    proc = subprocess.Popen(
                        [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        cwd=str(iso_dir), env=env, start_new_session=True,
                    )
                    try:
                        proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
                        proc.stdin.close()
                        dl = time.monotonic() + 5.0
                        while not (closed_marker.exists() and (iso_dir / "frontdesk.process.json").exists()) and time.monotonic() < dl:
                            time.sleep(0.02)
                        self.assertTrue(closed_marker.exists(), "engine must have closed fd 1")
                        time.sleep(0.05)  # allow executor to hit EOF and enter supervised wait
                        t_sig = time.monotonic()
                        proc.send_signal(signal.SIGTERM)
                        rc = proc.wait(timeout=4.0)
                        self.assertEqual(rc, 143)
                        self.assertLess(time.monotonic() - t_sig, 3.0)
                        cpid = int(child_pid_file.read_text().strip())
                        self.assertTrue(self._wait_proc_dead(cpid, timeout=2.0))
                        self.assertFalse((iso_dir / "frontdesk.process.json").exists())
                    finally:
                        sr._kill_group(proc, pgid=proc.pid, grace_s=0.1)
                        for s in (proc.stdin, proc.stdout, proc.stderr):
                            try:
                                if s and not s.closed:
                                    s.close()
                            except OSError:
                                pass

        # 4: Early stdout EOF followed by clean non-zero exit returns the real child exit code
        with self.subTest(case="standalone_stdout_eof_returns_real_nonzero_exit_code"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                home = tmp_p / "home"
                home.mkdir(mode=0o700)
                fake_claude = self._write_python_exe(
                    tmp_p / "bin" / "claude",
                    """import json, os, sys, time
print(json.dumps({"type": "result", "subtype": "error", "result": "early eof"}), flush=True)
os.close(1)
time.sleep(0.15)
sys.exit(7)
""",
                )
                fake_agy = self._write_python_exe(tmp_p / "bin" / "agy", "import sys; sys.exit(0)\n")
                iso_dir, env = self._make_isolated_exec(tmp_p, fake_claude, fake_agy, home)
                res = subprocess.run(
                    [sys.executable, "-I", str(iso_dir / "server_frontdesk_exec.py")],
                    input=(json.dumps(claude_req) + "\n").encode("utf-8"),
                    cwd=str(iso_dir), env=env, capture_output=True, timeout=10,
                )
                self.assertEqual(res.returncode, 7)
                self.assertIn(b"early eof", res.stdout)
                self.assertNotIn(b"turn_timeout", res.stdout)
                self.assertFalse((iso_dir / "frontdesk.process.json").exists())


if __name__ == "__main__":
    unittest.main()
