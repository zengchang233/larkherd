"""Security tests for single-source redaction, bounded exact secrets, all display exits, and dual-digest attribution."""
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: F401,E402

import bridge  # noqa: E402
import cards  # noqa: E402
import common  # noqa: E402
import groups  # noqa: E402
import levels  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_macdesk  # noqa: E402
import transcript  # noqa: E402
import voice  # noqa: E402
import workdoc  # noqa: E402


_PB = "-----" + "BEGIN "

SYNTHETIC_GENERIC_CASES = [
    ("env_app_secret", "APP_SECRET=synthetic-opaque-123456", "synthetic-opaque-123456"),
    ("env_lark_app_secret", "LARK_APP_SECRET=cli_sec_9876543210", "cli_sec_9876543210"),
    ("env_openai_api_key", "export OPENAI_API_KEY=openai_synth_key_998877", "openai_synth_key_998877"),
    ("env_hf_token", "HF_TOKEN=hfsynthvalue12345678", "hfsynthvalue12345678"),
    ("env_db_password", "DB_PASSWORD=p@ssw0rd!synth99", "p@ssw0rd!synth99"),
    ("json_quoted", '{"app_secret": ' + '"json-secret-abc123", "api_key": ' + '"json-key-xyz789", "chat_id": "oc_1234567890"}',
     "json-secret-abc123"),
    ("json_quoted_2", '{"app_secret": ' + '"json-secret-abc123", "api_key": ' + '"json-key-xyz789"}', "json-key-xyz789"),
    ("auth_bearer", "Authorization: Bearer syn_bearer_tok_abcdef123456", "syn_bearer_tok_abcdef123456"),
    ("auth_basic", "Authorization: Basic dXNlcjpzeW50aGV0aWM=", "dXNlcjpzeW50aGV0aWM="),
    ("cookie_header", "Cookie: session_id=synthcookie998877; csrf=synthcsrf1122", "synthcookie998877"),
    ("set_cookie_header", "Set-Cookie: sid=synthsetcookie4455; HttpOnly; Path=/", "synthsetcookie4455"),
    ("json_cookie", '{"Cookie": "sid=jsoncookie778899"}', "jsoncookie778899"),
    ("hf_prefix", "token is hf_AbCdEfGhIjKlMnOpQrStUvWxYz123456 done", "hf_AbCdEfGhIjKlMnOpQrStUvWxYz123456"),
    ("aiza_prefix", "google AIzaSySyntheticTestKeyValue1234567890 ok", "AIzaSySyntheticTestKeyValue1234567890"),
    ("github_pat", "pat github_pat_11SYNTHETICTEST0123456789_abcdef ok",
     "github_pat_11SYNTHETICTEST0123456789_abcdef"),
    ("asia_prefix", "aws " + "ASIA" + "0123456789ABCDEF end", "ASIA" + "0123456789ABCDEF"),
    ("url_creds", "postgres://dbuser:synthdbpass99@db.example.internal:5432/app", "synthdbpass99"),
    ("url_https_creds", "https://alice:s3cr3tPass@git.example.com/org/repo.git", "s3cr3tPass"),
    ("truncated_pem", "-----" "BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\nAAAAB3NzaC1yc2E=\n\n后面正常中文",
     "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU="),
    ("ansi_unicode", "请检查 \x1b[31mAPP_SECRET=ansi_synth_secret_7788\x1b[0m，已完成！", "ansi_synth_secret_7788"),
]


class GenericRedactionParityTests(unittest.TestCase):
    def test_common_and_isolated_remote_agent_match_byte_for_byte_and_preserve_safe_text(self):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(HERE.parent / "router" / "remote_agent.py", Path(d) / "remote_agent.py")
            corpus = [text for _, text, _ in SYNTHETIC_GENERIC_CASES]
            safe_samples = [
                "普通中文回复与 English summary，消息 om_1234567890abcdef，群 oc_abcdef1234567890，用户 ou_9988776655。",
                "会话 550e8400-e29b-41d4-a716-446655440000 路径 /var/log/lark/app.log 链接 https://example.com/docs/v1",
                "# 标题\n| 列1 | 列2 |\n|---|---|\n| 1 | 2 |\nmax_tokens: 100000",
            ]
            payload = json.dumps(corpus + safe_samples)
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import json, sys; sys.path.insert(0, sys.argv[1]); import remote_agent as r; "
                 "items = json.loads(sys.stdin.read()); "
                 "print(json.dumps([r.redact_text(x) for x in items], ensure_ascii=False))", d],
                input=payload, cwd=d, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            isolated_outs = json.loads(res.stdout)

        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            for idx, (label, raw, secret) in enumerate(SYNTHETIC_GENERIC_CASES):
                local_out = common.redact(raw)
                iso_out = isolated_outs[idx]
                self.assertEqual(local_out, iso_out, f"parity mismatch on {label}")
                self.assertNotIn(secret, local_out, f"leaked secret in {label}: {local_out}")
                self.assertIn("[已隐藏]", local_out, f"missing mask in {label}: {local_out}")
                # Idempotent
                self.assertEqual(common.redact(local_out), local_out, f"not idempotent on {label}")
            # Surrounding Chinese text preserved cleanly
            self.assertIn("后面正常中文", common.redact(SYNTHETIC_GENERIC_CASES[-2][1]))
            self.assertIn("，已完成！", common.redact(SYNTHETIC_GENERIC_CASES[-1][1]))
            self.assertIn("oc_1234567890", common.redact(SYNTHETIC_GENERIC_CASES[5][1]))

            # Safe non-secret text preserved identically
            for offset, safe in enumerate(safe_samples):
                local_out = common.redact(safe)
                iso_out = isolated_outs[len(corpus) + offset]
                self.assertEqual(local_out, safe)
                self.assertEqual(iso_out, safe)
        common._exact_cache["mtime"] = None

    def test_redaction_stays_linear_on_large_repetitive_input(self):
        import time
        big = "a" * 100000
        t0 = time.monotonic()
        self.assertEqual(ra.redact_text(big), big)
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_escaped_quotes_and_backslashes_in_json_and_headers_across_exits(self):
        json_cases = [
            ("short_prefix_escaped_quote",
             json.dumps({"api_key": 'abc"tail-password-789', "chat_id": "oc_keep1"}),
             ("abc", "tail-password-789"), "oc_keep1"),
            ("long_prefix_escaped_quote",
             json.dumps({"api_key": 'longprefix"tail-secret-789', "other": "keep_me"}),
             ("longprefix", "tail-secret-789"), "keep_me"),
            ("trailing_escaped_backslash",
             json.dumps({"app_secret": r"secretval\\", "next_field": "stay_intact"}),
             ("secretval",), "stay_intact"),
            ("backslash_plus_escaped_quote",
             json.dumps({"app_secret": r'abc\\"tail-secret-999', "next_field": "stay_intact"}),
             ("tail-secret-999",), "stay_intact"),
            ("unicode_with_escaped_quote",
             json.dumps({"db_password": '中文前缀"tail-uni-777', "ok": "保留字段"}, ensure_ascii=False),
             ("tail-uni-777",), "保留字段"),
            ("auth_quoted_escaped",
             json.dumps({"Authorization": 'Bearer tok"esc-bearer-888', "id": "om_999"}),
             ("esc-bearer-888",), "om_999"),
            ("cookie_quoted_escaped",
             json.dumps({"Cookie": 'sid=abc"esc-cookie-555', "id": "om_888"}),
             ("esc-cookie-555",), "om_888"),
            ("double_encoded_json_nested",
             json.dumps({"msg": json.dumps({"api_key": 'nest"esc\\secret-777',
                                            "Authorization": 'Bearer nest"tok-888',
                                            "Cookie": 'sid=nest"ck-999', "ok": "keep_nested"}),
                         "outer": "keep_outer"}),
             ("secret-777", "tok-888", "ck-999"), "keep_nested"),
        ]
        sq_cases = [
            ("single_quote_backslash", "{'api_key': 'abc\\'tail-sq-111', 'keep': 'ok1'}", "tail-sq-111", "ok1"),
            ("single_quote_doubled", "{'api_key': 'abc''tail-sq-222', 'keep': 'ok2'}", "tail-sq-222", "ok2"),
            ("unclosed_trunc_double", '{"api_key": ' + '"trunc_unclosed_secret_333', "trunc_unclosed_secret_333", '"api_key"'),
            ("unclosed_trunc_single", "api_key=" + "'trunc_sq_secret_444", "trunc_sq_secret_444", "api_key="),
        ]

        with tempfile.TemporaryDirectory() as d:
            shutil.copy(HERE.parent / "router" / "remote_agent.py", Path(d) / "remote_agent.py")
            all_inputs = [raw for _, raw, _, _ in json_cases] + [raw for _, raw, _, _ in sq_cases]
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import json, sys; sys.path.insert(0, sys.argv[1]); import remote_agent as r; "
                 "items = json.loads(sys.stdin.read()); "
                 "print(json.dumps([r.redact_text(x) for x in items], ensure_ascii=False))", d],
                input=json.dumps(all_inputs, ensure_ascii=False), cwd=d, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            iso_outs = json.loads(res.stdout)

        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            for idx, (lbl, raw, leaks, keep) in enumerate(json_cases):
                out = common.redact(raw)
                self.assertEqual(out, iso_outs[idx], lbl)
                self.assertEqual(common.redact(out), out, f"idempotence:{lbl}")
                for lk in leaks:
                    self.assertNotIn(lk, out, f"leaked {lk} in {lbl}: {out}")
                self.assertIn(keep, out, lbl)
                # Must remain valid JSON with intact adjacent fields
                parsed = json.loads(out)
                self.assertIn(keep, json.dumps(parsed, ensure_ascii=False))
                # Also verify through Poster, send_card, and _short_error JSON exit
                sent_cards = []
                with tempfile.TemporaryDirectory() as td:
                    poster = levels.Poster(lambda *a, **kw: ["om_t"], lambda c, **kw: (sent_cards.append(c), ("om_c", ""))[1],
                                           root=Path(td))
                    poster.post("oc_1", levels.RESULT, raw, session="s1")
                card_s = json.dumps(sent_cards[-1], ensure_ascii=False)
                for lk in leaks:
                    self.assertNotIn(lk, card_s, f"poster:{lbl}")
                bodies = []
                common.send_card({"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": raw}]}},
                                 chat_id="oc_1", sender=lambda item: (bodies.append(item["body"]) or True, "om_1", ""))
                for lk in leaks:
                    self.assertNotIn(lk, bodies[0], f"send_card:{lbl}")
                proc = type("P", (), {"returncode": 1, "stderr": "",
                                      "stdout": json.dumps({"error": {"type": "api", "code": 400, "message": raw}})})()
                short = common._short_error(proc)
                for lk in leaks:
                    self.assertNotIn(lk, short, f"short_error:{lbl}")

            for off, (lbl, raw, leak, keep) in enumerate(sq_cases):
                out = common.redact(raw)
                self.assertEqual(out, iso_outs[len(json_cases) + off], lbl)
                self.assertNotIn(leak, out, lbl)
                self.assertIn(keep, out, lbl)
                self.assertEqual(common.redact(out), out, f"idempotence:{lbl}")
        common._exact_cache["mtime"] = None

    def test_pem_redaction_is_linear_on_repeated_unterminated_headers_and_handles_valid_blocks(self):
        import time
        # Positive: full, encrypted, inline, truncated with trailing prose
        encrypted = (
            "-----" "BEGIN RSA PRIVATE KEY-----\n"
            "Proc-Type: 4,ENCRYPTED\n"
            "DEK-Info: AES-128-CBC,0123456789ABCDEF\n"
            "\n"
            "MIIEowIBAAKCAQEA0123456789abcdef\n"
            "-----END RSA PRIVATE KEY-----\n"
            "保留后续中文说明"
        )
        out_enc = ra.redact_text(encrypted)
        self.assertNotIn("MIIEowIBAAKCAQEA", out_enc)
        self.assertNotIn("DEK-Info", out_enc)
        self.assertIn("保留后续中文说明", out_enc)
        self.assertEqual(ra.redact_text(out_enc), out_enc)

        inline = "prefix -----" "BEGIN PRIVATE KEY-----AAAA1111BBBB2222-----END PRIVATE KEY----- suffix"
        self.assertEqual(ra.redact_text(inline), "prefix [已隐藏] suffix")

        # Repeated unterminated BEGIN headers + fake END lines must scale linearly (NOT O(N^2))
        times = []
        for count in (600, 1200, 2400, 4800):
            blob = "-----" "BEGIN PRIVATE KEY-----\n" * count
            t0 = time.monotonic()
            out = ra.redact_text(blob)
            elapsed = time.monotonic() - t0
            times.append(elapsed)
            self.assertNotIn("BEGIN PRIVATE KEY", out)
            self.assertLess(elapsed, 0.5, f"PEM scan too slow for count={count}: {elapsed:.3f}s")
        # 8x input must stay far below quadratic 64x (allow generous scheduling headroom: < 20x + 0.05s)
        self.assertLess(times[-1], max(0.05, times[0] * 20), f"non-linear PEM scaling: {times}")

        fake_end_blob = ("-----" "BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n-----END NOT A KEY-----\n") * 1000
        t0 = time.monotonic()
        out_fake = ra.redact_text(fake_end_blob)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertNotIn("A" * 64, out_fake)

        # Single-line repeated unterminated BEGIN headers (zero newlines) must ALSO scale linearly
        one_line_times = []
        for count in (600, 1200, 2400, 4800):
            blob = "-----" "BEGIN PRIVATE KEY----- " * count
            t0 = time.monotonic()
            out = ra.redact_text(blob)
            elapsed = time.monotonic() - t0
            one_line_times.append(elapsed)
            self.assertNotIn("BEGIN PRIVATE KEY", out)
            self.assertLess(elapsed, 0.5, f"single-line PEM scan too slow for count={count}: {elapsed:.3f}s")
        self.assertLess(one_line_times[-1], max(0.05, one_line_times[0] * 20), f"non-linear single-line PEM: {one_line_times}")

        # Prose line after unterminated BEGIN must NOT be swallowed, while truncated JSON-escaped PEM body IS masked
        prose = "-----" "BEGIN PRIVATE KEY-----\nhello world prose\nstill readable"
        out_prose = ra.redact_text(prose)
        self.assertNotIn("BEGIN PRIVATE KEY", out_prose)
        self.assertIn("hello world prose", out_prose)
        self.assertIn("still readable", out_prose)

        json_trunc_pem = json.dumps({"pem": f"{_PB}PRIVATE KEY-----\nMIIEowIBAAKCAQEA0123456789abcdef"})
        out_jpem = ra.redact_text(json_trunc_pem)
        self.assertNotIn("MIIEowIBAAKCAQEA", out_jpem)
        self.assertEqual(json.loads(out_jpem)["pem"], "[已隐藏]")

        # Long PEM body lines (511/512/513/600/4096 chars) and short truncated base64 (e.g. QUJDRA) must all be masked
        # consistently across remote_agent, common.redact, and isolated remote_agent without swallowing trailing prose
        long_pem_cases = []
        for length in (511, 512, 513, 600, 4096):
            body = ("A" * (length - 8)) + "Zx9Q+/=="
            full_pem = f"{_PB}PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nnormal text"
            trunc_pem = f"{_PB}PRIVATE KEY-----\n{body}\nnormal text"
            long_pem_cases.append((f"full_{length}", full_pem, body[:24], "normal text"))
            long_pem_cases.append((f"trunc_{length}", trunc_pem, body[:24], "normal text"))
        long_pem_cases.extend([
            ("short_trunc_6", "-----" "BEGIN PRIVATE KEY-----\nQUJDRA", "QUJDRA", None),
            ("short_trunc_6_with_prose", "-----" "BEGIN PRIVATE KEY-----\nQUJDRA\nnormal text", "QUJDRA", "normal text"),
            ("tiny_tail_before_end", "-----" "BEGIN PRIVATE KEY-----\nAAAA1111\nAB\n-----END PRIVATE KEY-----\nnormal text", "AAAA1111", "normal text"),
            ("encrypted_long_600",
             "-----" "BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF\n\n"
             + ("B" * 600) + "\n-----END RSA PRIVATE KEY-----\n保留说明",
             "B" * 24, "保留说明"),
            ("json_escaped_long_600",
             json.dumps({"pem": "-----" "BEGIN PRIVATE KEY-----\n" + ("C" * 600)}),
             "C" * 24, None),
        ])
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(HERE.parent / "router" / "remote_agent.py", Path(d) / "remote_agent.py")
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import json, sys; sys.path.insert(0, sys.argv[1]); import remote_agent as r; "
                 "items = json.loads(sys.stdin.read()); "
                 "print(json.dumps([r.redact_text(x) for x in items], ensure_ascii=False))", d],
                input=json.dumps([raw for _, raw, _, _ in long_pem_cases], ensure_ascii=False),
                cwd=d, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            iso_pems = json.loads(res.stdout)
        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            for idx, (lbl, raw, leak, keep) in enumerate(long_pem_cases):
                out_ra = ra.redact_text(raw)
                out_cm = common.redact(raw)
                self.assertEqual(out_ra, iso_pems[idx], lbl)
                self.assertEqual(out_cm, out_ra, lbl)
                self.assertNotIn(leak, out_cm, lbl)
                self.assertNotIn("BEGIN PRIVATE KEY", out_cm, lbl)
                self.assertNotIn("END PRIVATE KEY", out_cm, lbl)
                if keep is not None:
                    self.assertIn(keep, out_cm, lbl)
                self.assertEqual(common.redact(out_cm), out_cm, f"idem:{lbl}")


class LocalExactSecretsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        common._exact_cache["mtime"] = None

    def tearDown(self):
        common._exact_cache["mtime"] = None

    def test_exact_secrets_supports_env_json_and_restricted_yaml_locally_only(self):
        root = Path(self.tmp.name)
        env_f = root / "creds.env"
        env_f.write_text("# comment\nexport MY_OPAQUE='opaque-env-val-111' # inline\nRAW_KEY=opaque-env-val-222\n")
        json_f = root / "creds.json"
        json_f.write_text(json.dumps({"nested": {"opaque": "opaque-json-val-333"}, "items": ["opaque-json-val-444"]}))
        yaml_f = root / "creds.yaml"
        yaml_f.write_text(
            "---\n"
            "# yaml credentials\n"
            "service:\n"
            '  primary: "opaque-yaml-val-555" # comment\n'
            "  secondary: 'opaque-yaml-val-666'\n"
            "  plain: opaque-yaml-val-777 # trailing\n"
            "  enabled: true\n"
        )
        raw_asr = root / "asr.key"
        raw_asr.write_text("opaque-asr-raw-888\n")

        secrets = (
            "opaque-env-val-111", "opaque-env-val-222", "opaque-json-val-333", "opaque-json-val-444",
            "opaque-yaml-val-555", "opaque-yaml-val-666", "opaque-yaml-val-777", "opaque-asr-raw-888",
        )
        with patch.object(common.config, "REDACT_FILES", [str(env_f), str(json_f), str(yaml_f)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", str(raw_asr), create=True):
            common._exact_cache["mtime"] = None
            for sec in secrets:
                self.assertEqual(common.redact(f"prefix {sec} suffix"), "prefix [已隐藏] suffix", sec)
                # ANSI wrapped exact secret is also masked
                self.assertEqual(common.redact(f"\x1b[32m{sec}\x1b[0m"), "[已隐藏]", sec)
                # Standalone remote_agent never reads local credential files
                self.assertEqual(ra.redact_text(f"prefix {sec} suffix"), f"prefix {sec} suffix", sec)

    def test_exact_secrets_rejects_symlinks_oversize_and_malformed_json_or_complex_yaml_safely(self):
        root = Path(self.tmp.name)
        valid = root / "good.env"
        valid.write_text("OK=opaque-valid-secret-999\n")

        target = root / "real.env"
        target.write_text("S=opaque-symlink-secret-111\n")
        sym = root / "link.env"
        sym.symlink_to(target)

        big = root / "big.env"
        big.write_text("BIG=" + ("Z" * (common.EXACT_SECRET_MAX_BYTES + 128)) + "\n")

        bad_json = root / "bad.json"
        bad_json.write_text('{"secret": ' + '"opaque-badjson-secret-222"')  # malformed

        anchor_yaml = root / "anchor.yaml"
        anchor_yaml.write_text("base: &a\n  k: opaque-anchor-secret-333\nref: *a\n")

        tag_yaml = root / "tag.yaml"
        tag_yaml.write_text("k: !!str opaque-tag-secret-444\n")

        merge_yaml = root / "merge.yaml"
        merge_yaml.write_text("<<: opaque-merge-secret-555\n")

        unterm_yaml = root / "unterm.yaml"
        unterm_yaml.write_text('k: "opaque-unterm-secret-666\n')

        files = [str(f) for f in (valid, sym, big, bad_json, anchor_yaml, tag_yaml, merge_yaml, unterm_yaml)]
        with patch.object(common.config, "REDACT_FILES", files, create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            vals = common._exact_secrets()
            self.assertIn("opaque-valid-secret-999", vals)
            for rejected in (
                "opaque-symlink-secret-111", "opaque-badjson-secret-222", "opaque-anchor-secret-333",
                "opaque-tag-secret-444", "opaque-merge-secret-555", "opaque-unterm-secret-666",
            ):
                self.assertNotIn(rejected, vals, rejected)

    def test_restricted_yaml_decodes_valid_escapes_and_rejects_invalid_escapes_without_altering_values(self):
        root = Path(self.tmp.name)
        valid_yaml = root / "valid_esc.yaml"
        valid_yaml.write_text(
            "# escaped yaml secrets\n"
            "creds:\n"
            '  unicode_u: "opaque\\u002dsynthetic-escaped-123456" # dash via \\u002d\n'
            '  hex_x: "opaque\\x2dhex-escaped-654321"\n'
            '  wide_U: "opaque\\U0000002dwide-escaped-777777"\n'
            '  quoted_bs: "opaque\\\\bs\\"qt-888888"\n'
            "  single_lit: 'opaque\\u002dsynthetic-single-999999'\n"
            "  single_sq: 'opaque''doubled-sq-111111'\n"
        )
        with patch.object(common.config, "REDACT_FILES", [str(valid_yaml)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            self.assertEqual(common.redact("v opaque-synthetic-escaped-123456 e"), "v [已隐藏] e")
            self.assertEqual(common.redact("v opaque-hex-escaped-654321 e"), "v [已隐藏] e")
            self.assertEqual(common.redact("v opaque-wide-escaped-777777 e"), "v [已隐藏] e")
            self.assertEqual(common.redact('v opaque\\bs"qt-888888 e'), "v [已隐藏] e")
            # Single-quoted YAML preserves backslashes literally and decodes only '' -> '
            self.assertEqual(common.redact(r"v opaque\u002dsynthetic-single-999999 e"), "v [已隐藏] e")
            self.assertEqual(common.redact("v opaque-synthetic-single-999999 e"), "v opaque-synthetic-single-999999 e")
            self.assertEqual(common.redact("v opaque'doubled-sq-111111 e"), "v [已隐藏] e")

        # YAML 1.2 extended double-quote escapes (\N, \_, \L, \P) decode accurately
        ext_yaml = root / "ext_esc.yaml"
        ext_yaml.write_text('k_nbsp: "opaque\\_nbsp-secret-5555"\n')
        with patch.object(common.config, "REDACT_FILES", [str(ext_yaml)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            self.assertEqual(common.redact("x opaque\xa0nbsp-secret-5555 y"), "x [已隐藏] y")

        # Invalid/unsupported escapes must reject the whole YAML file instead of silently dropping backslashes
        for idx, bad_content in enumerate((
            'k: "opaque\\qsynthetic-123456"\n',
            'k: "opaque\\u12"\n',
            'k: "opaque\\u00zz-123456"\n',
            'k: "opaque\\uD800-surrogate-123456"\n',
            'k: "opaque\\U99999999-oob-123456"\n',
        )):
            bf = root / f"bad_esc_{idx}.yaml"
            bf.write_text(bad_content)
            with patch.object(common.config, "REDACT_FILES", [str(bf)], create=True), \
                    patch.object(common.config, "ASR_KEY_FILE", "", create=True):
                common._exact_cache["mtime"] = None
                self.assertEqual(common._exact_secrets(), [], bad_content)


class AllDisplayExitsRedactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        common._exact_cache["mtime"] = None

    def tearDown(self):
        common._exact_cache["mtime"] = None

    def test_levels_poster_redacts_text_summary_full_note_patch_merge_and_notes_disk(self):
        root = Path(self.tmp.name)
        sec_text = "APP_SECRET=secret_in_text_1111"
        sec_note = "Authorization: Bearer secret_in_note_2222"
        sec_sum = "HF_TOKEN=secret_in_summary_3333"
        sec_full = "https://u:secret_in_full_4444@example.com/a"
        sec_prev = "DB_PASSWORD=secret_in_old_record_5555"

        sent_cards, patched_cards, sent_texts = [], [], []

        def fake_send(text, **kw):
            sent_texts.append(text)
            return ["om_txt"]

        def fake_send_card(card, **kw):
            sent_cards.append(card)
            return f"om_c{len(sent_cards)}", ""

        def fake_patch_card(mid, card):
            patched_cards.append((mid, card))
            return True, {}, ""

        poster = levels.Poster(fake_send, fake_send_card, fake_patch_card, owner="ou_o", root=root, clock=lambda: 1000.0)
        # 1) ACTION/RESULT card: text + note redacted
        poster.post("oc_1", levels.RESULT, sec_text, session="s1", note=sec_note)
        # 2) RECORD card with summary + collapsed full panel redacted
        poster.post("oc_1", levels.RECORD, "ignored", session="s1", summary=sec_sum, full=sec_full)
        # 3) Pre-seed grouplog with a legacy unredacted record line, then PATCH-merge a new record line
        state_file = levels._path("oc_2", root)
        state_file.write_text(json.dumps({"record": {"mid": "om_old", "lines": [sec_prev], "at": 990.0, "full": False}}))
        poster.post("oc_2", levels.RECORD, "OPENAI_API_KEY=secret_in_merge_6666", session="s1")
        # 4) note_sent persistence redacted before truncation
        levels.note_sent("oc_2", "LARK_APP_SECRET=secret_in_notes_7777", levels.RESULT, root=root, clock=lambda: 1000.0)

        blob = json.dumps({"cards": sent_cards, "patched": patched_cards, "texts": sent_texts}, ensure_ascii=False)
        disk_blob = levels._path("oc_1", root).read_text() + levels._path("oc_2", root).read_text()
        for leaked in (
            "secret_in_text_1111", "secret_in_note_2222", "secret_in_summary_3333",
            "secret_in_full_4444", "secret_in_old_record_5555", "secret_in_merge_6666", "secret_in_notes_7777",
        ):
            self.assertNotIn(leaked, blob)
            self.assertNotIn(leaked, disk_blob)

    def test_send_card_cards_workdoc_short_error_voice_macdesk_bridge_remote_agent_and_groups_exits(self):
        root = Path(self.tmp.name)
        opaque = "opaque-exit-secret-xyz987"
        keyfile = root / "exits.env"
        keyfile.write_text(f"K={opaque}\n")

        with patch.object(common.config, "REDACT_FILES", [str(keyfile)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None

            # 1) common.send_card & cards.build / cards.patch
            captured_bodies = []
            common.send_card(
                {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": f"raw {opaque} APP_SECRET=card_sec_111"}]}},
                chat_id="oc_1",
                sender=lambda item: (captured_bodies.append(item["body"]) or True, "om_1", ""),
            )
            self.assertNotIn(opaque, captured_bodies[0])
            self.assertNotIn("card_sec_111", captured_bodies[0])

            built = cards.build(session="s", title=f"t {opaque}", goal="APP_SECRET=goal_sec_222",
                                summary="Bearer bearer_sum_333444", status="进行中", done=0, total=1,
                                doc_url="https://u:doc_pass_444@example.com/doc")
            built_s = json.dumps(built, ensure_ascii=False)
            for s in (opaque, "goal_sec_222", "bearer_sum_333444", "doc_pass_444"):
                self.assertNotIn(s, built_s)

            patched_payload = []
            with patch.object(common, "api", lambda m, p, data=None: (patched_payload.append(data), (True, {}, ""))[1]):
                cards.patch("om_1", {"body": {"elements": [{"tag": "markdown", "content": f"patch {opaque}"}]}})
            self.assertNotIn(opaque, json.dumps(patched_payload))

            # 2) workdoc.esc & persisted state
            xml = workdoc.skeleton({"session": "s", "title": f"title {opaque}", "goal": "HF_TOKEN=wd_tok_555666",
                                    "summary": "s", "origin": "o", "tasks": [f"do {opaque}"]})
            self.assertNotIn(opaque, xml)
            self.assertNotIn("wd_tok_555666", xml)
            with patch.object(workdoc, "STATE_DIR", root / "wd"), \
                    patch.object(workdoc, "GROUPS", root / "g.json"), \
                    patch.object(common, "lark", return_value=(False, None, f"err {opaque}")):
                (root / "g.json").write_text(json.dumps({"groups": {}}))
                workdoc.cmd_init("s", {"title": f"title {opaque}", "goal": "DB_PASSWORD=wd_pass_777",
                                       "summary": "s", "tasks": [f"t {opaque}"]})
            wd_disk = (root / "wd" / "s.json").read_text()
            for s in (opaque, "wd_pass_777"):
                self.assertNotIn(s, wd_disk)

            # 3) common._short_error JSON branch (redacts BEFORE 300-char truncation!)
            proc = type("P", (), {
                "returncode": 1,
                "stdout": json.dumps({"error": {"type": "api", "code": 400, "message": ("A" * 280) + f" {opaque} APP_SECRET=err_sec_888"}}),
                "stderr": "",
            })()
            short = common._short_error(proc)
            self.assertNotIn(opaque, short)
            self.assertNotIn("err_sec_888", short)
            self.assertNotIn(opaque[:10], short)

            # 4) voice._lark & voice.to_wav exception redaction
            bad_proc = type("P", (), {"returncode": 1, "stderr": f"fail {opaque} APP_SECRET=voice_sec_999", "stdout": ""})()
            with patch.object(voice.subprocess, "run", return_value=bad_proc):
                with self.assertRaises(RuntimeError) as cm:
                    voice._lark(["api", "GET", "/x"])
            self.assertNotIn(opaque, str(cm.exception))
            self.assertNotIn("voice_sec_999", str(cm.exception))

            (root / "a.opus").write_bytes(b"OggSfake")
            with patch.object(voice.subprocess, "run",
                              side_effect=subprocess.CalledProcessError(1, ["ffmpeg"], stderr=f"ff {opaque}")):
                with self.assertRaises(RuntimeError) as cm2:
                    voice.to_wav(root / "a.opus")
            self.assertNotIn(opaque, str(cm2.exception))

            # 5) remote_agent: server_request stderr & clear_draft dropped & relaunch command
            srv_script = root / ra.SERVER_CODE / "server_bridge.py"
            srv_script.parent.mkdir(parents=True)
            srv_script.write_text("# stub\n")
            sr = ra.server_request(
                str(root), {"rid": "0123456789ab", "request": {"kind": "sessions"}}, io.BytesIO(b""),
                run=lambda *a, **kw: type("R", (), {"returncode": 1, "stdout": b"",
                                                    "stderr": b"err APP_SECRET=remote_stderr_123456 " + b"x" * 180})(),
            )
            self.assertNotIn("remote_stderr_123456", sr["err"])

            # clear_draft
            ag = ra.Agent(home=str(root), run=lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
            sep = "─" * 24
            draft_screen = f"{sep}\n❯ APP_SECRET=draft_sec_456789\n{sep}\n"
            captures = iter([draft_screen, f"{sep}\n❯ \n{sep}\n"])
            with patch.object(ra, "all_panes", return_value={"%0": {"pane_pid": 100, "tty": "/dev/pts/1", "copy_mode": False}}), \
                    patch.object(ra, "discover", return_value=([{"sid": "s1", "pid": 100, "pane": "%0", "agent": "claude",
                                                                 "starttime": "1", "cwd": str(root)}], [])), \
                    patch.object(ra, "_capture_escaped", side_effect=lambda *a, **kw: next(captures)), \
                    patch.object(ra, "proc_stat", return_value={"pid": 100, "starttime": "1", "tty_nr": 0, "tpgid": 100, "pgrp": 100}), \
                    patch.object(ra, "_tmux", return_value=True):
                cd_res = ra.send(ag, {"action": "clear_draft", "sid": "s1", "pid": 100, "pane": "%0", "procStart": "1"},
                                 sleep=lambda _: None)
            self.assertEqual(cd_res["stage"], "submitted")
            self.assertNotIn("draft_sec_456789", cd_res["dropped"])
            self.assertIn("[已隐藏]", cd_res["dropped"])

            # relaunch command redaction (e.g. secret in argv[0] or flag value returned in error/submitted command)
            with patch.object(ra, "proc_stat", side_effect=lambda p, *a: {"pid": p, "ppid": 50, "comm": "bash", "starttime": "1"}), \
                    patch.object(ra, "_cmdline", return_value=["/opt/APP_SECRET=cmd_sec_999/claude", "--dangerously-skip-permissions"]), \
                    patch.object(ra, "_tmux", side_effect=lambda args, *a, output=None, **kw: "" if output is not None else True), \
                    patch.object(ra, "exit_dialog", return_value=False):
                calls_still = iter([True, False])
                rel_res = ra.relaunch(
                    ag, {"pid": 100, "sid": "550e8400-e29b-41d4-a716-446655440000", "pane": "%0", "agent": "claude"},
                    {"model": "claude-opus-4-6"}, f"{sep}\n❯ \n{sep}\n", "idle", lambda: next(calls_still, False),
                    {"%0": {"pane_pid": 50, "tty": "/dev/pts/1"}}, sleep=lambda _: None, clock=lambda: 0.0,
                )
            self.assertNotIn("cmd_sec_999", rel_res.get("command", ""))
            self.assertIn("[已隐藏]", rel_res.get("command", ""))

            # 6) server_macdesk spawn error redaction (spawn runs in the request's own process)
            import spawn_session
            with patch.object(server_macdesk, "_owned", return_value=True), \
                    patch.object(spawn_session, "spawn",
                                 side_effect=RuntimeError(f"boom {opaque} HF_TOKEN=macdesk_tok_123456")):
                sp = server_macdesk.spawn({"host": "h1", "title": "t", "task": "x"}, [])
            self.assertNotIn(opaque, sp["err"])
            self.assertNotIn("macdesk_tok_123456", sp["err"])

            # 7) bridge log, send_fd, and Runner.status
            lf = root / "bridge.log"
            common.log(f"incoming {opaque} APP_SECRET=log_sec_777", logfile=lf)
            log_txt = lf.read_text()
            self.assertNotIn(opaque, log_txt)
            self.assertNotIn("log_sec_777", log_txt)

            fd_cards = []
            with patch.object(common, "send_card", lambda card, **kw: (fd_cards.append(card), ("om_fd", ""))[1]):
                bridge.send_fd(f"body {opaque}", "claude", note="Authorization: Bearer fd_note_sec_888999")
            self.assertNotIn(opaque, json.dumps(fd_cards))
            self.assertNotIn("fd_note_sec_888999", json.dumps(fd_cards))

            runner = bridge.Runner({"session_id": None})
            runner.proc = object()
            runner.started = 0.0
            runner.kind = "claude"
            runner.prompt_preview = f"p {opaque}"
            runner.turn = type("T", (), {"last_tool": "Bash", "last_text": f"out APP_SECRET=status_sec_112233 {opaque}"})()
            st_txt = runner.status(0)
            self.assertNotIn(opaque, st_txt)
            self.assertNotIn("status_sec_112233", st_txt)

            # 8) groups.py last_reply persisted redacted before truncation
            store = root / "groups.json"
            gm = groups.GroupManager(
                object(), owner="ou_o", store=store, asks_dir=root / "asks",
                registry_path=root / "reg.txt", projects_root=root / "proj",
                send=lambda *a, **kw: None, log=lambda m: None, clock=lambda: 1000.0,
            )
            g = {"chat_id": "oc_g", "name": "alpha", "status": "active", "pending": []}
            gm.groups["w/alpha"] = g
            long_reply = ("说明 " * 1300) + f" {opaque} APP_SECRET=reply_sec_999888"
            gm._post_turn("w/alpha", g, transcript.Turn("prompt", None, long_reply, prompts=["prompt"]))
            gm.save()
            saved_text = store.read_text()
            self.assertNotIn(opaque, saved_text)
            self.assertNotIn("reply_sec_999888", saved_text)

    def test_upstream_ask_frontdesk_exit_and_engine_summaries_redact_before_truncation(self):
        import frontdesk_engine as fde
        root = Path(self.tmp.name)
        opaque = "opaque-synthetic-boundary-secret-778899"
        frag = opaque[:12]
        keyfile = root / "boundary.env"
        keyfile.write_text(f"S={opaque}\n")

        with patch.object(common.config, "REDACT_FILES", [str(keyfile)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None

            # Test real _ask -> frontdesk_summary / non-frontdesk summary -> Poster (card + PATCH + grouplog + text fallback)
            for use_cards in (True, False):
                sent_cards, patched_cards, sent_texts, delivered_raw = [], [], [], []

                class _FakeAdapter:
                    def status(self, b):
                        return "idle"

                    def prompt(self, b, text, **kw):
                        delivered_raw.append(text)
                        return {"stage": "submitted", "delivered": True}

                    def send_keys(self, b, keys, **kw):
                        return None

                sub = root / ("cards" if use_cards else "text")
                sub.mkdir(exist_ok=True)
                gm = groups.GroupManager(
                    _FakeAdapter(), owner="ou_o", store=sub / "groups.json", asks_dir=sub / "asks",
                    registry_path=sub / "reg.txt", projects_root=sub / "proj",
                    send=lambda text, **kw: (sent_texts.append(text), ["om_t"])[1],
                    send_card=(lambda c, **kw: (sent_cards.append(c), (f"om_c{len(sent_cards)}", ""))[1]) if use_cards else None,
                    patch_card=(lambda mid, c: (patched_cards.append((mid, c)), (True, {}, ""))[1]) if use_cards else None,
                    log=lambda m: None, clock=lambda: 1000.0,
                )
                binding = object()
                gm.groups["w/alpha"] = {"chat_id": "oc_b", "name": "alpha", "status": "active", "kind": "claude"}
                gm.bindings["w/alpha"] = binding

                # Secret straddling 50, 60, 80, and 300 char cut boundaries!
                q80 = ("A" * 66) + opaque + " tail"
                t50 = ("B" * 38) + opaque + " tasktail"
                t60 = ("C" * 48) + opaque + " colltail"
                gm._ask({"to": "alpha", "from": "Lark 前台", "kind": "frontdesk", "info": True,
                         "text": t50, "quote": q80, "created": 1000.0})
                gm._ask({"to": "alpha", "from": "beta", "kind": "ask", "info": True,
                         "text": t60, "created": 1000.0})
                # Also test actual delivery keeps raw execution input intact while summary is redacted
                gm._ask({"to": "alpha", "from": "Lark 前台", "kind": "frontdesk", "info": False,
                         "text": t50, "quote": q80, "created": 1000.0})
                self.assertIn(opaque, delivered_raw[-1])

                # _ask_exit with secret straddling char 300 in quote
                q300 = ("D" * 290) + opaque + " end"
                with patch.object(gm, "exit", return_value=True):
                    gm._ask({"to": "alpha", "from": "Lark 前台", "kind": "frontdesk", "exit": True,
                             "quote": q300, "created": 1000.0})

                wire_blob = json.dumps({"cards": sent_cards, "patched": patched_cards, "texts": sent_texts}, ensure_ascii=False)
                gl_file = levels._path("oc_b", gm.poster.root)
                disk_blob = (gl_file.read_text() if gl_file.exists() else "") + (sub / "groups.json").read_text()
                self.assertNotIn(opaque, wire_blob, f"use_cards={use_cards}")
                self.assertNotIn(frag, wire_blob, f"fragment leaked wire use_cards={use_cards}")
                self.assertNotIn(opaque, disk_blob, f"use_cards={use_cards}")
                self.assertNotIn(frag, disk_blob, f"fragment leaked disk use_cards={use_cards}")

            # frontdesk_engine tool summary (120-char cut) and agy timeout partial (1500-char cut)
            cmd120 = ("X" * 108) + opaque + " rest"
            self.assertNotIn(frag, fde._brief({"command": cmd120}))
            eng = fde.ClaudeEngine("claude", [], [], "sys")
            t = fde.Turn()
            eng.on_event({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": cmd120}}]}}, t)
            self.assertNotIn(frag, t.last_tool)
            aeng = fde.AgyEngine("agy", "m", "e", "sys", root, root, timeout_s=60)
            at = fde.Turn()
            at.result = {"status": "FAILED", "finished_reason": "print_timeout",
                         "response": ("Y" * 20) + opaque + ("Z" * 1490)}
            reply_to, _ = aeng.outcome(at, 1)
            self.assertNotIn(frag, reply_to)

    def _install_exec(self, root: Path, claude_bin, agy_bin=None, *, node="n1"):
        import shutil
        import time as _time
        import server_frontdesk_exec as sfx
        import server_relay as relay
        exec_dst = root / "server_frontdesk_exec.py"
        if not exec_dst.exists():
            shutil.copy2(Path(__file__).resolve().parents[1] / "router" / "server_frontdesk_exec.py", exec_dst)
        manifest = {
            "version": 1,
            "claude_bin": str(claude_bin),
            "agy_bin": str(agy_bin or claude_bin),
            "workdir": str(root),
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        sfx.secure_write_atomic(root / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)
        srv_root = root / "srv_root"
        relay.private_dir(srv_root)
        epoch = f"{node}:{os.getpid()}:red1"
        sfx.secure_write_atomic(
            srv_root / "leader.json",
            (json.dumps({"version": 1, "node": node, "pid": os.getpid(), "epoch": epoch,
                         "since": _time.time(), "active": True}) + "\n").encode("utf-8"),
            mode=0o600, check_parent_private=True,
        )
        relay.write_heartbeat(srv_root, node, leader=True, bus="running")
        transport = type("T", (), {"me": node, "nodes": [node], "epoch": epoch, "poll_every": 0.05})()
        return transport, srv_root

    def test_runner_stderr_drains_concurrently_redacts_before_disk_write_and_handles_split_long_cancel(self):
        import stat
        import threading
        root = Path(self.tmp.name)
        opaque = "opaque-stderr-live-secret-556677"
        keyfile = root / "stderr.env"
        keyfile.write_text(f"E={opaque}\n")

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        # 1) Claude engine: split secret across stderr writes + >80KiB no-newline unbroken secret + opaque secret -> fail exit
        fake_claude = make_script("fake_claude", f"""
import sys, time
sys.stderr.write("line1 APP_SECRET=split_part_")
sys.stderr.flush()
time.sleep(0.02)
sys.stderr.write("second_999888\\n")
sys.stderr.write("line2 {opaque}\\n")
sys.stderr.write("APP_SECRET=" + "S" * 30000)
sys.stderr.flush()
sys.stderr.write("T" * 60000 + "\\nfinal err HF_TOKEN=final_tok_123456\\n")
sys.stderr.flush()
sys.exit(1)
""")
        # 2) Agy engine: normal exit with secret on stderr
        fake_agy = make_script("fake_agy", f"""
import json, sys
sys.stderr.write("agy warn {opaque} DB_PASSWORD=agy_stderr_pass_333\\n")
sys.stderr.flush()
print(json.dumps({{"event": "step_update", "conversation_id": "c-1", "step_update": {{"step_type": "agent_response", "state": "DONE", "text_delta": "ok"}}}}))
print(json.dumps({{"event": "result", "conversation_id": "c-1", "result": {{"status": "SUCCESS", "response": "ok"}}}}))
""")
        # 3) Cancel mid-turn after writing partial no-newline secret to stderr
        fake_slow = make_script("fake_slow", f"""
import json, sys, time
print(json.dumps({{"session_id": "sid-slow"}}), flush=True)
sys.stderr.write("cancel_partial APP_SECRET=cancel_secret_445566 {opaque}")
sys.stderr.flush()
time.sleep(30)
""")

        with patch.object(common.config, "REDACT_FILES", [str(keyfile)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []):
            common._exact_cache["mtime"] = None

            # Test Claude failing run
            self._install_exec(root, fake_claude, fake_agy)
            with patch.object(bridge, "CLAUDE", str(fake_claude)):
                r1 = bridge.Runner({"session_id": None})
                reply1 = r1.run("hi")
            cl_log = (root / "claude_stderr.log").read_text()
            for leaked in ("split_part_second_999888", opaque, "S" * 20, "T" * 20, "final_tok_123456"):
                self.assertNotIn(leaked, cl_log)
                self.assertNotIn(leaked, reply1)
            self.assertIn("[已隐藏]", cl_log)
            self.assertIn("异常退出", reply1)

            # Test Agy succeeding run
            with patch.object(bridge, "AGY", str(fake_agy)):
                r2 = bridge.Runner({"frontdesk_kind": "agy"})
                reply2 = r2.run("hello")
            self.assertEqual(reply2, "ok")
            agy_log = (root / "agy_stderr.log").read_text()
            self.assertNotIn(opaque, agy_log)
            self.assertNotIn("agy_stderr_pass_333", agy_log)
            self.assertIn("[已隐藏]", agy_log)

            # Test Cancel mid-turn reaps thread & flushes redacted partial stderr without leaking
            (root / "claude_stderr.log").unlink()
            self._install_exec(root, fake_slow, fake_agy)
            with patch.object(bridge, "CLAUDE", str(fake_slow)):
                r3 = bridge.Runner({"session_id": None})
                out = {}
                th = threading.Thread(target=lambda: out.setdefault("reply", r3.run("slow")))
                th.start()
                for _ in range(100):
                    if r3.proc and r3.turn and r3.turn.session_id == "sid-slow":
                        break
                    __import__("time").sleep(0.02)
                self.assertTrue(r3.cancel())
                th.join(timeout=10)
                self.assertFalse(th.is_alive())
            self.assertEqual(out.get("reply"), "已取消当前任务。")
            cancel_log = (root / "claude_stderr.log").read_text()
            self.assertNotIn("cancel_secret_445566", cancel_log)
            self.assertNotIn(opaque, cancel_log)
            self.assertIn("[已隐藏]", cancel_log)
            self.assertFalse((root / "fd.json").exists())
            self.assertFalse(any(t.name == "stderr-claude" and t.is_alive() for t in threading.enumerate()))

            # 4) Multi-chunk PEM split across stderr pipe reads + long single-line Cookie header over line_max
            fake_pem_cookie = make_script("fake_pem_cookie", """
import sys, time
sys.stderr.write("err: -----" "BEGIN RSA PRIVATE KEY-----\\n")
sys.stderr.flush()
time.sleep(0.02)
sys.stderr.write("Proc-Type: 4,ENCRYPTED\\nDEK-Info: AES-128-CBC,0123456789ABCDEF\\n\\n")
sys.stderr.flush()
time.sleep(0.02)
sys.stderr.write("MIIEowIBAAKCAQEAchunkTwoSecret123456\\n-----END RSA PRIVATE KEY-----\\n")
sys.stderr.write("ok " * 6000 + "Cookie: cookiePartOne999 " + "cookiePartTwo888 " * 500 + "\\n")
sys.stderr.write("after_cookie_normal_line\\n")
sys.stderr.flush()
sys.exit(1)
""")
            (root / "claude_stderr.log").unlink()
            transport, srv_root = self._install_exec(root, fake_pem_cookie, fake_pem_cookie)
            with patch.object(bridge, "CLAUDE", str(fake_pem_cookie)):
                r4 = bridge.Runner({"session_id": None})
                r4.run("pem")
            pc_log = (root / "claude_stderr.log").read_text()
            for leaked in ("MIIEowIBAAKCAQEAchunkTwoSecret123456", "DEK-Info", "cookiePartOne999", "cookiePartTwo888"):
                self.assertNotIn(leaked, pc_log)
            self.assertIn("after_cookie_normal_line", pc_log)

            # 5) Server frontdesk local spawner & status/preview redaction before truncation
            import frontdesk_engine as fde
            import server_frontdesk
            srv_log = root / "server_fd_stderr.log"
            with patch.object(server_frontdesk, "HERE", root), \
                    patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                    patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True):
                sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log)
                req = {"version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                       "prompt": "pem", "options": {"permission_mode": "default"}}
                proc = sp(req)
                try:
                    proc.stdin.write(fde.encode_request(req))
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.stdout.read()
                    proc.wait()
                finally:
                    proc.stdout.close()
                    if getattr(proc, "_stderr_thread", None) is not None:
                        proc._stderr_thread.join(timeout=5)
            s_log = srv_log.read_text()
            self.assertNotIn("MIIEowIBAAKCAQEAchunkTwoSecret123456", s_log)
            self.assertNotIn("cookiePartTwo888", s_log)
            self.assertIn("[已隐藏]", s_log)

            fd_obj = server_frontdesk.FrontDesk({}, lambda: None, lambda *a: None, node="n1", clock=lambda: 100.0)
            fd_obj.proc = object()
            fd_obj.started = 40.0
            fd_obj.kind = "claude"
            fd_obj.preview = common.redact(("p" * 70) + opaque)[:80]
            t_obj = fde.Turn()
            t_obj.last_tool = f"Bash: {opaque}"
            t_obj.last_text = ("x" * 290) + opaque + ("y" * 20)
            fd_obj.turn = t_obj
            st_txt = fd_obj.status(1)
            self.assertNotIn(opaque, st_txt)
            self.assertNotIn(opaque[:12], st_txt)
            self.assertNotIn(opaque[-12:], st_txt)

    def test_stderr_streaming_exact_secrets_across_overflow_multiline_utf8_and_long_pem(self):
        import server_frontdesk
        root = Path(self.tmp.name)
        long_secret = "opaqueSYNTHETIC" + ("a1b2c3d4e5f6g7h8" * 6)  # 111 chars
        same_pad_secret = "xxxxxSYNTHETICpadSecret987654321"
        short_prefix_sec = "opaquePREFIX1234"
        long_prefix_sec = "opaquePREFIX1234_EXTENDED_TAIL_555666"
        multiline_secret = "opaqueSYNTHETIClineONE\nopaqueSYNTHETIClineTWO"
        unicode_secret = "密opaqueSYNTHETICunicode123456"
        yaml_keys = root / "stream_keys.yaml"
        yaml_keys.write_text(
            f'long_sec: "{long_secret}"\n'
            f'pad_sec: "{same_pad_secret}"\n'
            f'short_pref: "{short_prefix_sec}"\n'
            f'long_pref: "{long_prefix_sec}"\n'
            'multi_sec: "opaqueSYNTHETIClineONE\\nopaqueSYNTHETIClineTWO"\n'
            f'uni_sec: "{unicode_secret}"\n',
            encoding="utf-8",
        )

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        # Child emits:
        # - over-limit unbroken line cutting long_secret right across 20480 (35 chars before boundary)
        # - same-padding-char secret across 4096 boundary
        # - multiline secret in LF and CRLF split across chunk boundaries
        # - binary UTF-8 split of "密" right across byte 4095/4096
        # - 600-char PEM body line + >20KiB PEM body line + END
        fake_edge = make_script("fake_edge", f"""
import json, sys, time
w = sys.stderr.buffer.write
f = sys.stderr.buffer.flush
w(("x" * (20480 - 35) + {long_secret!r} + "\\n").encode("utf-8"))
f()
w(("x" * (4096 - 8) + {same_pad_secret!r} + "\\n").encode("utf-8"))
f()
w(b"pre_multi\\nopaqueSYNTHETIClineONE\\n")
f()
time.sleep(0.02)
w(b"opaqueSYNTHETIClineTWO\\npost_multi\\n")
w(b"crlf_multi\\nopaqueSYNTHETIClineONE\\r")
f()
time.sleep(0.02)
w(b"\\nopaqueSYNTHETIClineTWO\\r\\n")
w(("x" * 4095).encode("utf-8") + {unicode_secret!r}.encode("utf-8") + b"\\n")
f()
w(("z" * (4096 - len({short_prefix_sec!r})) + {short_prefix_sec!r}).encode("utf-8"))
f()
time.sleep(0.02)
w(b"_EXTENDED_TAIL_555666\\n")
f()
w(b"-----" b"BEGIN PRIVATE KEY-----\\n" + (b"M" * 600) + b"\\n" + (b"N" * 20000) + b"\\n-----END PRIVATE KEY-----\\n")
w(b"clean_after_all_edges\\n")
f()
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-edge", "result": {{"status": "FAILED", "error": "boom"}}}}), flush=True)
sys.exit(1)
""")

        leaks = (
            long_secret[:20], long_secret[20:45], long_secret[-20:],
            "SYNTHETICpadSecret987654321",
            "opaquePREFIX1234", "EXTENDED_TAIL_555666",
            "opaqueSYNTHETIClineONE", "opaqueSYNTHETIClineTWO",
            "opaqueSYNTHETICunicode123456",
            "M" * 30, "N" * 30, "END PRIVATE KEY",
        )

        transport, srv_root = self._install_exec(root, fake_edge, fake_edge)
        with patch.object(common.config, "REDACT_FILES", [str(yaml_keys)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "HERE", root), \
                patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True):
            common._exact_cache["mtime"] = None

            # 1) Real Mac Claude Runner
            with patch.object(bridge, "CLAUDE", str(fake_edge)):
                reply_cl = bridge.Runner({"session_id": None}).run("edge-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            for lk in leaks:
                self.assertNotIn(lk, cl_log, f"claude log leaked {lk}")
                self.assertNotIn(lk, reply_cl, f"claude reply leaked {lk}")
            self.assertIn("clean_after_all_edges", cl_log)

            # 2) Real Mac Agy Runner
            with patch.object(bridge, "AGY", str(fake_edge)):
                reply_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("edge-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            for lk in leaks:
                self.assertNotIn(lk, ag_log, f"agy log leaked {lk}")
                self.assertNotIn(lk, reply_ag, f"agy reply leaked {lk}")
            self.assertIn("clean_after_all_edges", ag_log)

            # 3) Real local server_frontdesk.spawner + FrontDesk.run (binary stderr pipe!)
            srv_log = root / "srv_edge_stderr.log"
            sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log)
            with patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                    patch.object(server_frontdesk, "workdir", lambda: root), \
                    patch.object(common.config, "CLAUDE", str(fake_edge), create=True), \
                    patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
                desk = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")
                reply_srv = desk.run("edge-srv")
            s_log = srv_log.read_text(encoding="utf-8")
            for lk in leaks:
                self.assertNotIn(lk, s_log, f"server log leaked {lk}")
                self.assertNotIn(lk, reply_srv, f"server reply leaked {lk}")
            self.assertIn("clean_after_all_edges", s_log)

    def test_frontdesk_exception_term_ignore_grandchild_and_cancel_reap_process_and_reader(self):
        import frontdesk_engine as fde
        import server_frontdesk
        import time
        root = Path(self.tmp.name)

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        def pid_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        # Stubborn child ignoring SIGTERM: records its PID, prints one session event, then sleeps
        pid_file = root / "stubborn.pid"
        fake_stubborn = make_script("fake_stubborn", f"""
import json, os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open({str(pid_file)!r}, "w") as f:
    f.write(str(os.getpid()))
print(json.dumps({{"session_id": "sid-stubborn"}}), flush=True)
sys.stderr.write("APP_SECRET=stubborn_secret_778899\\n")
sys.stderr.flush()
time.sleep(60)
""")

        # Parent exits cleanly (code 0) AFTER spawning a SIGTERM-ignoring grandchild holding stderr pipe open
        gc_pid_file = root / "grandchild.pid"
        fake_grandchild_parent = make_script("fake_gc_parent", f"""
import json, os, subprocess, sys
gc = subprocess.Popen(
    [sys.executable, "-c",
     "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
     "open(" + repr({str(gc_pid_file)!r}) + ", 'w').write(str(os.getpid())); time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=sys.stderr,
)
print(json.dumps({{"type": "result", "result": "done_with_gc", "session_id": "sid-gc"}}), flush=True)
sys.exit(0)
""")

        transport, srv_root = self._install_exec(root, fake_stubborn, fake_stubborn)
        with patch.object(fde, "CANCEL_GRACE_S", 0.2), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "frontdesk.process.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "HERE", root), \
                patch.object(server_frontdesk, "RECORD", root / "frontdesk.process.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):

            # 1) Mac Runner: on_event raises RuntimeError with SIGTERM-ignoring child -> SIGKILL, reaped, reader dead, proc None
            with patch.object(bridge, "CLAUDE", str(fake_stubborn)), \
                    patch.object(fde.ClaudeEngine, "on_event", side_effect=RuntimeError("boom-event")):
                r1 = bridge.Runner({"session_id": None})
                with self.assertRaises(RuntimeError):
                    r1.run("fail-event")
            p1 = int(pid_file.read_text().strip())
            self.assertFalse(pid_alive(p1))
            self.assertIsNone(r1.proc)
            self.assertFalse((root / "frontdesk.process.json").exists())
            self.assertFalse(any(t.name == "stderr-claude" and t.is_alive() for t in threading.enumerate()))

            # 2) Mac Runner: save_state raises OSError -> same clean teardown
            pid_file.unlink()
            with patch.object(bridge, "CLAUDE", str(fake_stubborn)), \
                    patch.object(bridge, "save_state", side_effect=OSError("disk-full")):
                r2 = bridge.Runner({"session_id": None})
                with self.assertRaises(OSError):
                    r2.run("fail-save")
            self.assertFalse(pid_alive(int(pid_file.read_text().strip())))
            self.assertIsNone(r2.proc)
            self.assertFalse((root / "frontdesk.process.json").exists())

            # 3) Executor record publication failure (unsafe destination dir) -> engine child terminated & reaped
            pid_file.unlink()
            rec_blocker = root / "frontdesk.process.json"
            rec_blocker.mkdir()
            try:
                with patch.object(bridge, "CLAUDE", str(fake_stubborn)):
                    r3 = bridge.Runner({"session_id": None})
                    reply3 = r3.run("fail-pub")
                self.assertIn("record_failed", reply3)
                if pid_file.exists() and pid_file.read_text().strip():
                    self.assertFalse(pid_alive(int(pid_file.read_text().strip())))
                self.assertIsNone(r3.proc)
                self.assertFalse(any(t.name == "stderr-claude" and t.is_alive() for t in threading.enumerate()))
            finally:
                rec_blocker.rmdir()

            # 4) Mac Runner: cancel() during stdout block with SIGTERM-ignoring child escalates to SIGKILL
            pid_file.unlink(missing_ok=True)
            with patch.object(bridge, "CLAUDE", str(fake_stubborn)):
                r4 = bridge.Runner({"session_id": None})
                out4 = {}
                th4 = threading.Thread(target=lambda: out4.setdefault("reply", r4.run("cancel-stubborn")))
                th4.start()
                for _ in range(100):
                    if r4.proc and pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.02)
                self.assertTrue(r4.cancel())
                th4.join(timeout=5)
                self.assertFalse(th4.is_alive())
            self.assertEqual(out4.get("reply"), "已取消当前任务。")
            self.assertFalse(pid_alive(int(pid_file.read_text().strip())))
            self.assertIsNone(r4.proc)
            self.assertFalse((root / "frontdesk.process.json").exists())
            self.assertFalse(any(t.name == "stderr-claude" and t.is_alive() for t in threading.enumerate()))

            # 5) Mac Runner: parent exits 0 while SIGTERM-ignoring grandchild holds stderr open -> grandchild killed & reader exits
            self._install_exec(root, fake_grandchild_parent, fake_grandchild_parent)
            with patch.object(bridge, "CLAUDE", str(fake_grandchild_parent)):
                r5 = bridge.Runner({"session_id": None})
                reply5 = r5.run("gc-test")
            self.assertEqual(reply5, "done_with_gc")
            self.assertFalse(pid_alive(int(gc_pid_file.read_text().strip())))
            self.assertIsNone(r5.proc)
            self.assertFalse(any(t.name == "stderr-claude" and t.is_alive() for t in threading.enumerate()))

            # 6) Local server FrontDesk: on_event exception + cancel with SIGTERM-ignoring child + grandchild
            transport, srv_root = self._install_exec(root, fake_stubborn, fake_stubborn)
            sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=root / "srv_life_stderr.log")
            pid_file.unlink(missing_ok=True)
            with patch.object(common.config, "CLAUDE", str(fake_stubborn), create=True), \
                    patch.object(fde.ClaudeEngine, "on_event", side_effect=RuntimeError("srv-boom")):
                desk1 = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")
                with self.assertRaises(RuntimeError):
                    desk1.run("srv-fail")
            self.assertFalse(pid_alive(int(pid_file.read_text().strip())))
            self.assertIsNone(desk1.proc)
            self.assertFalse((root / "frontdesk.process.json").exists())
            self.assertFalse(any(t.name == "server-frontdesk-stderr" and t.is_alive() for t in threading.enumerate()))

            pid_file.unlink(missing_ok=True)
            with patch.object(common.config, "CLAUDE", str(fake_stubborn), create=True):
                desk2 = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")
                out_s = {}
                th_s = threading.Thread(target=lambda: out_s.setdefault("reply", desk2.run("srv-cancel")))
                th_s.start()
                for _ in range(100):
                    if desk2.proc and pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.02)
                self.assertTrue(desk2.cancel())
                th_s.join(timeout=5)
                self.assertFalse(th_s.is_alive())
            self.assertEqual(out_s.get("reply"), "已取消当前任务。")
            self.assertFalse(pid_alive(int(pid_file.read_text().strip())))
            self.assertIsNone(desk2.proc)
            self.assertFalse((root / "frontdesk.process.json").exists())
            self.assertFalse(any(t.name == "server-frontdesk-stderr" and t.is_alive() for t in threading.enumerate()))

            gc_pid_file.unlink(missing_ok=True)
            self._install_exec(root, fake_grandchild_parent, fake_grandchild_parent)
            with patch.object(common.config, "CLAUDE", str(fake_grandchild_parent), create=True):
                desk3 = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")
                reply_s3 = desk3.run("srv-gc")
            self.assertEqual(reply_s3, "done_with_gc")
            self.assertFalse(pid_alive(int(gc_pid_file.read_text().strip())))
            self.assertIsNone(desk3.proc)
            self.assertFalse(any(t.name == "server-frontdesk-stderr" and t.is_alive() for t in threading.enumerate()))

            # 7) Same-group SIGTERM-ignoring grandchild inheriting BOTH stdout AND stderr must NOT hang run()!
            both_pid_file = root / "both_gc.pid"
            fake_both_pipes = make_script("fake_both_pipes", f"""
import json, os, subprocess, sys
gc = subprocess.Popen(
    [sys.executable, "-c",
     "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
     "open(" + repr({str(both_pid_file)!r}) + ", 'w').write(str(os.getpid())); time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr,
)
print(json.dumps({{"type": "result", "result": "done_both_pipes", "session_id": "sid-both"}}), flush=True)
sys.exit(0)
""")
            self._install_exec(root, fake_both_pipes, fake_both_pipes)
            for label, run_fn, tname, rec_p in (
                ("mac", lambda: bridge.Runner({"session_id": None}).run("both-mac"), "stderr-claude",
                 root / "frontdesk.process.json"),
                ("srv", lambda: server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("both-srv"),
                 "server-frontdesk-stderr", root / "frontdesk.process.json"),
            ):
                both_pid_file.unlink(missing_ok=True)
                t0 = time.monotonic()
                with patch.object(bridge, "CLAUDE", str(fake_both_pipes)), \
                        patch.object(common.config, "CLAUDE", str(fake_both_pipes), create=True):
                    res = run_fn()
                elapsed = time.monotonic() - t0
                self.assertEqual(res, "done_both_pipes", label)
                self.assertLess(elapsed, 4.0, f"{label} hung on both-pipes grandchild: {elapsed:.2f}s")
                gc_pid = int(both_pid_file.read_text().strip())
                try:
                    self.assertFalse(pid_alive(gc_pid), f"{label} grandchild still alive")
                finally:
                    try:
                        os.kill(gc_pid, 9)
                    except OSError:
                        pass
                self.assertFalse(rec_p.exists(), label)
                self.assertFalse(any(t.name == tname and t.is_alive() for t in threading.enumerate()), label)

            # 8) Independent-session (setsid) detached descendant holding stderr: run() returns quickly,
            #    reader thread genuinely exits, and detached background job is NOT killed!
            det_pid_file = root / "detached.pid"
            fake_detached = make_script("fake_detached", f"""
import json, os, subprocess, sys
det = subprocess.Popen(
    [sys.executable, "-c",
     "import os, time; open(" + repr({str(det_pid_file)!r}) + ", 'w').write(str(os.getpid())); time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=sys.stderr, start_new_session=True,
)
print(json.dumps({{"type": "result", "result": "done_detached", "session_id": "sid-det"}}), flush=True)
sys.exit(0)
""")
            self._install_exec(root, fake_detached, fake_detached)
            for label, make_and_run, tname, rec_p in (
                ("mac", lambda: (lambda r: (r.run("det-mac"), r))(bridge.Runner({"session_id": None})),
                 "stderr-claude", root / "frontdesk.process.json"),
                ("srv", lambda: (lambda d: (d.run("det-srv"), d))(server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")),
                 "server-frontdesk-stderr", root / "frontdesk.process.json"),
            ):
                det_pid_file.unlink(missing_ok=True)
                t0 = time.monotonic()
                with patch.object(bridge, "CLAUDE", str(fake_detached)), \
                        patch.object(common.config, "CLAUDE", str(fake_detached), create=True):
                    res, obj = make_and_run()
                elapsed = time.monotonic() - t0
                det_pid = int(det_pid_file.read_text().strip())
                try:
                    self.assertEqual(res, "done_detached", label)
                    self.assertLess(elapsed, 2.5, f"{label} waited too long on detached stderr: {elapsed:.2f}s")
                    self.assertIsNone(obj.proc, label)
                    self.assertFalse(rec_p.exists(), label)
                    self.assertFalse(any(t.name == tname and t.is_alive() for t in threading.enumerate()),
                                     f"{label} reader still alive after detached parent exit")
                    self.assertTrue(pid_alive(det_pid), f"{label} wrongly killed detached setsid job")
                finally:
                    try:
                        os.kill(det_pid, 9)
                    except OSError:
                        pass

            # 9) Reader start failure and cleanup exception still reap child/close FDs and clear self.proc
            self._install_exec(root, fake_stubborn, fake_stubborn)
            pid_file.unlink(missing_ok=True)
            with patch.object(bridge, "CLAUDE", str(fake_stubborn)), \
                    patch.object(threading.Thread, "start", side_effect=RuntimeError("thread-start-fail")):
                r_tf = bridge.Runner({"session_id": None})
                with self.assertRaises(RuntimeError):
                    r_tf.run("thread-fail-mac")
            self.assertIsNone(r_tf.proc)
            if pid_file.exists() and pid_file.read_text().strip():
                self.assertFalse(pid_alive(int(pid_file.read_text().strip())))

            pid_file.unlink(missing_ok=True)
            with patch.object(common.config, "CLAUDE", str(fake_stubborn), create=True), \
                    patch.object(threading.Thread, "start", side_effect=RuntimeError("srv-thread-fail")):
                d_tf = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")
                with self.assertRaises(RuntimeError):
                    d_tf.run("thread-fail-srv")
            self.assertIsNone(d_tf.proc)
            if pid_file.exists() and pid_file.read_text().strip():
                self.assertFalse(pid_alive(int(pid_file.read_text().strip())))

            real_cleanup = fde.cleanup_frontdesk_turn
            def boom_cleanup(*a, **kw):
                try:
                    real_cleanup(*a, **kw)
                finally:
                    raise RuntimeError("cleanup-boom")

            pid_file.unlink(missing_ok=True)
            with patch.object(bridge, "CLAUDE", str(fake_stubborn)), \
                    patch.object(fde.ClaudeEngine, "on_event", side_effect=RuntimeError("ev")), \
                    patch.object(fde, "cleanup_frontdesk_turn", side_effect=boom_cleanup):
                r_cf = bridge.Runner({"session_id": None})
                with self.assertRaises(RuntimeError):
                    r_cf.run("cleanup-fail-mac")
            self.assertIsNone(r_cf.proc)
            self.assertFalse(pid_alive(int(pid_file.read_text().strip())))

            pid_file.unlink(missing_ok=True)
            with patch.object(common.config, "CLAUDE", str(fake_stubborn), create=True), \
                    patch.object(fde.ClaudeEngine, "on_event", side_effect=RuntimeError("ev")), \
                    patch.object(fde, "cleanup_frontdesk_turn", side_effect=boom_cleanup):
                d_cf = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1")
                with self.assertRaises(RuntimeError):
                    d_cf.run("cleanup-fail-srv")
            self.assertIsNone(d_cf.proc)
            self.assertFalse(pid_alive(int(pid_file.read_text().strip())))

    def test_ansi_fsm_split_osc_st_long_osc_bounded_csi_and_exact_secret_composition(self):
        import server_frontdesk
        root = Path(self.tmp.name)
        exact_sec = "opaqueSYNTHETIC-first-half-LAST-half987654321"
        keys_json = root / "ansi_keys.json"
        keys_json.write_text(json.dumps({"tok": exact_sec}), encoding="utf-8")

        # 1) Unbounded incomplete CSI (32 * 4096 digits) stays O(1) memory in _ExactStreamFilter
        flt = common._ExactStreamFilter([exact_sec])
        flt.feed("\x1b[")
        for _ in range(32):
            out = flt.feed("9" * 4096)
            self.assertEqual(out, "")
            self.assertEqual(flt.exact_buf, "")
        self.assertEqual(flt.ansi.state, common._AnsiStreamStripper._CSI)
        self.assertEqual(flt.flush(), "")

        # 2) Real Claude/Agy Runner and local server FrontDesk with:
        #    - ST (ESC + \) split right across byte 4095/4096 between the two halves of exact_sec
        #    - 64 / 65 / 4096-char OSC titles terminated by BEL and ST between exact_sec halves
        #    - split CSI color sequence and normal log line preserved
        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        half1 = "opaqueSYNTHETIC-first-ha"
        half2 = "lf-LAST-half987654321"
        osc_st_prefix = (half1 + "\x1b]0;synthetic-title\x1b").encode("utf-8")
        pad_len = 4096 - len(osc_st_prefix)
        fake_ansi = make_script("fake_ansi", f"""
import json, sys
w = sys.stderr.buffer.write
f = sys.stderr.buffer.flush
w(b"a" * {pad_len} + {osc_st_prefix!r})
f()
w(b"\\\\" + {half2.encode('utf-8')!r} + b"\\n")
w({half1.encode('utf-8')!r} + b"\\x1b]0;" + (b"T" * 64) + b"\\x07" + {half2.encode('utf-8')!r} + b"\\n")
w({half1.encode('utf-8')!r} + b"\\x1b]0;" + (b"U" * 65) + b"\\x07" + {half2.encode('utf-8')!r} + b"\\n")
w({half1.encode('utf-8')!r} + b"\\x1b]0;" + (b"V" * 4200) + b"\\x1b\\\\" + {half2.encode('utf-8')!r} + b"\\n")
w(b"plain_ansi_ok_line\\n")
f()
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-ansi", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""")

        transport, srv_root = self._install_exec(root, fake_ansi, fake_ansi)
        leaks = (half1, half2, "synthetic-title", "T" * 20, "U" * 20, "V" * 20)
        with patch.object(common.config, "REDACT_FILES", [str(keys_json)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "HERE", root), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            with patch.object(bridge, "CLAUDE", str(fake_ansi)):
                r_cl = bridge.Runner({"session_id": None}).run("ansi-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_ansi)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("ansi-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_ansi_stderr.log"
            sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
            with patch.object(common.config, "CLAUDE", str(fake_ansi), create=True):
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("ansi-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")
            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                for lk in leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    self.assertNotIn(lk, rep_txt, f"{lbl} reply leaked {lk}")
                    self.assertNotIn(lk, common.redact(rep_txt), f"{lbl} re-redacted leaked {lk}")
                self.assertIn("plain_ansi_ok_line", log_txt, lbl)

    def test_multiline_generic_json_and_headers_in_stderr_with_exact_disabled(self):
        import server_frontdesk
        root = Path(self.tmp.name)

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        s1 = "opaqueSYNTHETIC-first-half-LAST-half987654321"
        s2 = "opaqueSYNTHETIC-600space-value-1122334455"
        s3_json_val = json.dumps('opaqueSYNTHETIC-three"line-value-667788')[1:-1]
        s4 = "opaqueSYNTHETIC-bearer-multiline-990011"
        s5 = "opaqueSYNTHETIC-cookie-multiline-223344"
        s6 = "opaqueSYNTHETIC-nested-inner-556677"
        s7 = "opaqueSYNTHETIC-eof-unclosed-889900"
        fake_ml = make_script("fake_ml", f"""
import json, sys, time
w = sys.stderr.buffer.write
f = sys.stderr.buffer.flush
w(('{{\\n  "api_key":\\n    "{s1}",\\n  "keep": "ordinary text"\\n}}\\n').encode("utf-8"))
w(('{{\\n  "api_key":' + (' ' * 600) + '\\n' + (' ' * 600) + '"{s2}",\\n  "keep2": "after_600_ws"\\n}}\\n').encode("utf-8"))
w(('{{\\n  "app_secret"\\n  :\\n  "').encode("utf-8"))
f()
time.sleep(0.02)
w(({s3_json_val!r} + '",\\n  "Authorization":\\n    "Bearer {s4}",\\n  "Cookie":\\n    "sid={s5}"\\n}}\\n').encode("utf-8"))
w(('{{\\n  "secret":\\n    {{\\n      "api_key":\\n        "{s6}",\\n      "keep_nested": "nested_ok"\\n    }},\\n  "arr": ["api_key",\\n    "array_ordinary_value_keep"]\\n}}\\n').encode("utf-8"))
w(('"api_key":' + (' ' * 20000) + '"huge_ws_secret_123456", "after_huge": "ok_huge"\\n').encode("utf-8"))
w(('"api_key":\\n  "{s7}').encode("utf-8"))
f()
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-ml", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""")

        leaks = (
            s1, s2, "three", "667788", s4, s5, s6, "huge_ws_secret_123456", s7,
        )
        keeps = ("ordinary text", "after_600_ws", "nested_ok", "array_ordinary_value_keep", "ok_huge")

        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "HERE", root), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            transport, srv_root = self._install_exec(root, fake_ml, fake_ml)
            with patch.object(bridge, "CLAUDE", str(fake_ml)):
                r_cl = bridge.Runner({"session_id": None}).run("ml-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_ml)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("ml-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_ml_stderr.log"
            sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
            with patch.object(common.config, "CLAUDE", str(fake_ml), create=True):
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("ml-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")
            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                for lk in leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    self.assertNotIn(lk, rep_txt, f"{lbl} reply leaked {lk}")
                    self.assertNotIn(lk, common.redact(rep_txt), f"{lbl} re-redacted leaked {lk}")
                for kp in keeps:
                    self.assertIn(kp, log_txt, f"{lbl} log missing {kp}")

    def test_exact_secret_mask_inside_pem_never_exposes_remaining_key_body(self):
        import server_frontdesk
        root = Path(self.tmp.name)
        keys_json = root / "pem_exact.json"
        keys_json.write_text(json.dumps({
            "start": "ABCDEFGH",
            "mid": "MIDTOKEN",
            "end": "ENDTOKEN",
            "whole": "WHOLELINEBASE64SECRET",
            "multi": "SPANLINE1\nSPANLINE2",
        }), encoding="utf-8")

        cases = [
            ("start_overlap",
             "-----" "BEGIN PRIVATE KEY-----\nABCDEFGHijklMNOPQRSTUVWX\nZYXWVUTSRQPONMLK\n-----END PRIVATE KEY-----\nnormal text",
             ("ijklMNOPQRSTUVWX", "ZYXWVUTSRQPONMLK", "END PRIVATE KEY"), "normal text"),
            ("mid_and_end_overlap",
             "-----" "BEGIN RSA PRIVATE KEY-----\nAAAA1111MIDTOKEN2222BBBB\nCCCC3333ENDTOKEN\nDDDD4444EEEE5555\n-----END RSA PRIVATE KEY-----\nkeep prose",
             ("AAAA1111", "2222BBBB", "CCCC3333", "DDDD4444EEEE5555", "END RSA PRIVATE KEY"), "keep prose"),
            ("whole_line_exact",
             "-----" "BEGIN PRIVATE KEY-----\nWHOLELINEBASE64SECRET\nNEXTLINEKEYDATA9999\n-----END PRIVATE KEY-----\nkeep whole",
             ("NEXTLINEKEYDATA9999", "END PRIVATE KEY"), "keep whole"),
            ("multiline_exact_in_pem",
             "-----" "BEGIN PRIVATE KEY-----\nHEAD1111SPANLINE1\nSPANLINE2TAIL2222\nTHIRDLINE3333\n-----END PRIVATE KEY-----\nkeep multi",
             ("HEAD1111", "TAIL2222", "THIRDLINE3333", "END PRIVATE KEY"), "keep multi"),
            ("truncated_overlap",
             "-----" "BEGIN PRIVATE KEY-----\nABCDEFGHijklMNOPQRSTUVWX\nZYXWVUTSRQPONMLK\nnormal trunc prose",
             ("ijklMNOPQRSTUVWX", "ZYXWVUTSRQPONMLK"), "normal trunc prose"),
            ("inline_and_json_escaped_overlap",
             json.dumps({"pem": "-----" "BEGIN PRIVATE KEY-----\nABCDEFGHijklMNOPQRSTUVWX\nZYXWVUTSRQPONMLK"}),
             ("ijklMNOPQRSTUVWX", "ZYXWVUTSRQPONMLK"), None),
        ]

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        stderr_payload = "\n".join(raw for _, raw, _, _ in cases) + "\nfinal_pem_ok\n"
        fake_pem = make_script("fake_pem", f"""
import json, sys
sys.stderr.write({stderr_payload!r})
sys.stderr.flush()
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-pem", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""")

        with patch.object(common.config, "REDACT_FILES", [str(keys_json)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            # 1) common.redact, Poster, and send_card
            for lbl, raw, leaks, keep in cases:
                out = common.redact(raw)
                self.assertEqual(common.redact(out), out, f"idem:{lbl}")
                for lk in leaks:
                    self.assertNotIn(lk, out, f"common.redact {lbl} leaked {lk}: {out}")
                if keep:
                    self.assertIn(keep, out, lbl)
                cards_out = []
                with tempfile.TemporaryDirectory() as td:
                    poster = levels.Poster(lambda *a, **kw: ["om_t"], lambda c, **kw: (cards_out.append(c), ("om_c", ""))[1],
                                           root=Path(td))
                    poster.post("oc_1", levels.RESULT, raw, session="s1")
                card_str = json.dumps(cards_out[-1], ensure_ascii=False)
                for lk in leaks:
                    self.assertNotIn(lk, card_str, f"Poster {lbl} leaked {lk}")
                bodies = []
                common.send_card({"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": raw}]}},
                                 chat_id="oc_1", sender=lambda item: (bodies.append(item["body"]) or True, "om_1", ""))
                for lk in leaks:
                    self.assertNotIn(lk, bodies[0], f"send_card {lbl} leaked {lk}")

            # 2) All three real engine stderr paths (Claude Runner, Agy Runner, local server FrontDesk)
            transport, srv_root = self._install_exec(root, fake_pem, fake_pem)
            with patch.object(bridge, "CLAUDE", str(fake_pem)):
                r_cl = bridge.Runner({"session_id": None}).run("pem-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_pem)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("pem-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_pem_exact_stderr.log"
            with patch.object(server_frontdesk, "HERE", root), \
                    patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                    patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                    patch.object(common.config, "CLAUDE", str(fake_pem), create=True):
                sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("pem-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")
            all_leaks = [lk for _, _, lks, _ in cases for lk in lks]
            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                for lk in all_leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    self.assertNotIn(lk, rep_txt, f"{lbl} reply leaked {lk}")
                self.assertIn("normal text", log_txt, lbl)
                self.assertIn("final_pem_ok", log_txt, lbl)

    def test_bulk_and_streaming_ansi_fsm_parity_for_colon_csi_nf_and_osc(self):
        root = Path(self.tmp.name)
        exact_sec = "opaqueSYNTHETIC-first-half-LAST-half987654321"
        half1 = "opaqueSYNTHETIC-first-ha"
        half2 = "lf-LAST-half987654321"
        keys_json = root / "ansi_parity_keys.json"
        keys_json.write_text(json.dumps({"tok": exact_sec}), encoding="utf-8")

        escapes = (
            ("colon_csi", "\x1b[38:2::255:0:0m"),
            ("nf_charset", "\x1b(B"),
            ("csi_inter", "\x1b[2 q"),
            ("osc_bel", "\x1b]0;secret_title_xyz\x07"),
            ("osc_st", "\x1b]0;secret_title_st\x1b\\"),
        )
        with patch.object(common.config, "REDACT_FILES", [str(keys_json)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            for lbl, esc in escapes:
                sample = f"prefix {half1}{esc}{half2} keep_ansi_ok"
                red = common.redact(sample)
                self.assertNotIn(half1, red, f"common.redact {lbl}: {red}")
                self.assertNotIn(half2, red, f"common.redact {lbl}: {red}")
                self.assertNotIn("38:2::255:0:0m", red, f"common.redact {lbl}: {red}")
                self.assertNotIn("\x1b", red, f"common.redact {lbl}: {red}")
                self.assertIn("[已隐藏]", red, lbl)
                self.assertIn("keep_ansi_ok", red, lbl)

                # Poster (summary + full + note) and send_card
                cards_out = []
                with tempfile.TemporaryDirectory() as td:
                    poster = levels.Poster(lambda *a, **kw: ["om_t"], lambda c, **kw: (cards_out.append(c), ("om_c", ""))[1],
                                           root=Path(td))
                    poster.post("oc_1", levels.RESULT, sample, session="s1", summary=sample, full=sample, note=sample)
                card_str = json.dumps(cards_out[-1], ensure_ascii=False)
                self.assertNotIn(half1, card_str, f"Poster {lbl}")
                self.assertNotIn(half2, card_str, f"Poster {lbl}")
                self.assertIn("keep_ansi_ok", card_str, f"Poster {lbl}")

                bodies = []
                common.send_card({"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": sample}]}},
                                 chat_id="oc_1", sender=lambda item: (bodies.append(item["body"]) or True, "om_1", ""))
                self.assertNotIn(half1, bodies[0], f"send_card {lbl}")
                self.assertNotIn(half2, bodies[0], f"send_card {lbl}")
                self.assertIn("keep_ansi_ok", bodies[0], f"send_card {lbl}")

                # _short_error
                short = common._short_error(subprocess.CompletedProcess(["lark-cli"], 1, "", sample))
                self.assertNotIn(half1, short, f"_short_error {lbl}")
                self.assertNotIn(half2, short, f"_short_error {lbl}")

                # Streaming drain_stderr_to_log with split inside the escape sequence
                err_p = root / f"ansi_parity_{lbl}.log"
                tb = []
                raw_bytes = (sample + "\n").encode("utf-8")
                for split_at in (len(f"prefix {half1}") + 1, len(f"prefix {half1}") + 2, len(f"prefix {half1}") + len(esc) - 1):
                    err_p.unlink(missing_ok=True)
                    tb.clear()
                    r_fd, w_fd = os.pipe()
                    def _writer(fd=w_fd, a=raw_bytes[:split_at], b=raw_bytes[split_at:]):
                        try:
                            os.write(fd, a)
                            os.write(fd, b)
                        finally:
                            os.close(fd)
                    th = threading.Thread(target=_writer)
                    th.start()
                    with os.fdopen(r_fd, "rb") as rf:
                        common.drain_stderr_to_log(rf, err_p, tail_box=tb)
                    th.join(timeout=5)
                    log_txt = err_p.read_text(encoding="utf-8")
                    self.assertNotIn(half1, log_txt, f"stream {lbl}@{split_at}")
                    self.assertNotIn(half2, log_txt, f"stream {lbl}@{split_at}")
                    self.assertIn("keep_ansi_ok", log_txt, f"stream {lbl}@{split_at}")

        # Isolated standalone python3 -I remote_agent.redact_text() with generic secrets split by colon CSI & nF
        with tempfile.TemporaryDirectory() as td:
            shutil.copy(HERE.parent / "router" / "remote_agent.py", Path(td) / "remote_agent.py")
            payload = (
                "api_key=sk-alpha\x1b[38:2::255:0:0m1234567890abcdef123456\n"
                "Authorization: Bearer tok\x1b(B1234567890abcdef\n"
                "keep_remote_ansi_ok\n"
            )
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import remote_agent as r; "
                 "sys.stdout.write(r.redact_text(sys.stdin.read()))", td],
                input=payload, cwd=td, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("sk-alpha", res.stdout)
            self.assertNotIn("1234567890abcdef", res.stdout)
            self.assertNotIn("38:2::255:0:0m", res.stdout)
            self.assertNotIn("\x1b", res.stdout)
            self.assertIn("keep_remote_ansi_ok", res.stdout)

    def test_overflow_suppressed_context_and_multiline_auth_scheme_across_all_engines(self):
        import server_frontdesk
        root = Path(self.tmp.name)

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        s_ov_json = "opaqueSYNTHETIC-overflow-ABCDEF123456"
        s_ov_split = "opaqueSYNTHETIC-ovsplit-FEDCBA654321"
        s_ov_colon = "opaqueSYNTHETIC-ovcolon-112233445566"
        s_ov_pem_b64 = "QUJDREVGR0hJSktMTU5PUA=="
        s_ov_pem_inline_b64 = "WFlZWjEyMzQ1Njc4OTAxMjM0NTY="
        s_auth_basic = "opaqueSYNTHETIC-basic-newline-998877"
        s_auth_bearer = "opaqueSYNTHETIC-bearer-newline-665544"
        s_auth_hdr_basic = "opaqueSYNTHETIC-hdr-basic-nl-332211"
        s_auth_standalone = "opaqueSYNTHETIC-standalone-bearer-445566"
        s_auth_hugews = "opaqueSYNTHETIC-hugews-basic-778899"
        s_auth_eof = "opaqueSYNTHETIC-eof-basic-554433"

        # Construct chunks explicitly spanning 4096-byte and 16384-byte boundaries
        fake_ov = make_script("fake_ov", f"""
import json, sys, time
w = sys.stderr.buffer.write
f = sys.stderr.buffer.flush
# 1) Over-limit JSON line (> 22 KiB) ending in "api_key": before newline
w(('{{' + '"debug":"' + 'x' * 22000 + '", "api_key":\\n"{s_ov_json}", "keep_ov1":"ordinary_ov_text"' + '}}\\n').encode("utf-8"))
# 2) Key split right across pending->suppress boundary (16384) and followed by huge trailing spaces before newline
w(('{{' + '"pad":"' + 'y' * 16375 + '", "api_').encode("utf-8"))
f()
time.sleep(0.01)
w(('key":' + ' ' * 20000 + '\\n"{s_ov_split}", "keep_ov2":"after_split_ws"' + '}}\\n').encode("utf-8"))
# 3) Over-limit line ending with quoted key awaiting colon on next line
w(('{{' + '"big":"' + 'z' * 22000 + '", "app_secret"\\n:\\n"{s_ov_colon}", "keep_ov3":"after_ov_colon"' + '}}\\n').encode("utf-8"))
# 4) Over-limit line ending with PEM BEGIN before newline (header also split across writes)
w(('p' * 22000 + ' -----BEGIN PRI').encode("utf-8"))
f()
time.sleep(0.01)
w(('VATE KEY-----\\n{s_ov_pem_b64}\\n-----END PRIVATE KEY-----\\nkeep_after_ov_pem\\n').encode("utf-8"))
# 5) Over-limit line with PEM BEGIN + inline base64 before newline
w(('q' * 22000 + ' -----' 'BEGIN RSA PRIVATE KEY----- {s_ov_pem_inline_b64}\\n{s_ov_pem_inline_b64}\\n-----END RSA PRIVATE KEY-----\\nkeep_after_ov_inline_pem\\n').encode("utf-8"))
# 6) Authorization:\\nBasic\\n + 600 spaces + secret
w(('Authorization:\\nBasic\\n' + (' ' * 600) + '{s_auth_basic} keep_after_basic\\n').encode("utf-8"))
# 7) Authorization:\\r\\nBearer\\r\\n + 600 spaces + secret
w(('Proxy-Authorization:\\r\\nBearer\\r\\n' + (' ' * 600) + '{s_auth_bearer}\\nkeep_after_bearer\\n').encode("utf-8"))
# 8) Authorization: Basic\\n + 600 spaces + secret (scheme on header line)
w(('Authorization: Basic\\n' + (' ' * 600) + '{s_auth_hdr_basic}\\nkeep_after_hdr_basic\\n').encode("utf-8"))
# 9) Standalone Bearer\\n + 600 spaces + secret
w(('Bearer\\n' + (' ' * 600) + '{s_auth_standalone}\\nkeep_after_standalone\\n').encode("utf-8"))
# 10) Authorization:\\nBasic\\n + 20000 spaces + secret
w(('Authorization:\\nBasic\\n' + (' ' * 20000) + '{s_auth_hugews}\\nkeep_after_hugews\\n').encode("utf-8"))
# 11) Authorization:\\nBasic\\n + 600 spaces + secret at EOF (hits 500-char tail_box directly!)
w(('Authorization:\\nBasic\\n' + (' ' * 600) + '{s_auth_eof}').encode("utf-8"))
f()
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-ov", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""")

        leaks = (
            s_ov_json, s_ov_split, s_ov_colon, s_ov_pem_b64, s_ov_pem_inline_b64,
            "END PRIVATE KEY", "END RSA PRIVATE KEY",
            s_auth_basic, s_auth_bearer, s_auth_hdr_basic, s_auth_standalone, s_auth_hugews, s_auth_eof,
        )
        keeps = (
            "ordinary_ov_text", "after_split_ws", "after_ov_colon",
            "keep_after_ov_pem", "keep_after_ov_inline_pem",
            "keep_after_basic", "keep_after_bearer", "keep_after_hdr_basic",
            "keep_after_standalone", "keep_after_hugews",
        )

        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            transport, srv_root = self._install_exec(root, fake_ov, fake_ov)
            with patch.object(bridge, "CLAUDE", str(fake_ov)):
                r_cl = bridge.Runner({"session_id": None}).run("ov-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_ov)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("ov-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_ov_stderr.log"
            with patch.object(server_frontdesk, "HERE", root), \
                    patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                    patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                    patch.object(common.config, "CLAUDE", str(fake_ov), create=True):
                sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("ov-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")

            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                for lk in leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    self.assertNotIn(lk, rep_txt, f"{lbl} reply leaked {lk}")
                    self.assertNotIn(lk, common.redact(rep_txt), f"{lbl} re-redacted leaked {lk}")
                for kp in keeps:
                    self.assertIn(kp, log_txt, f"{lbl} log missing {kp}")

            # Verify tail_box specifically did NOT leak Authorization:\nBasic\n + 600 spaces + secret
            auth_only_log = root / "auth_tail_only.log"
            tb = []
            r_fd, w_fd = os.pipe()
            payload = ("Authorization:\nBasic\n" + (" " * 600) + s_auth_eof + "\n").encode("utf-8")
            def _write_auth():
                try:
                    os.write(w_fd, payload)
                finally:
                    os.close(w_fd)
            th = threading.Thread(target=_write_auth)
            th.start()
            with os.fdopen(r_fd, "rb") as rf:
                common.drain_stderr_to_log(rf, auth_only_log, tail_box=tb)
            th.join(timeout=5)
            self.assertTrue(tb)
            self.assertNotIn(s_auth_eof, tb[-1])
            self.assertIn("[已隐藏]", tb[-1])
            self.assertNotIn(s_auth_eof, auth_only_log.read_text(encoding="utf-8"))

    def test_post_ansi_crlf_normalization_and_multiline_exact_secrets_across_all_escapes_and_engines(self):
        import server_frontdesk
        root = Path(self.tmp.name)
        escapes = (
            ("colon_csi", "\x1b[38:2::255:0:0m"),
            ("nf_charset", "\x1b(B"),
            ("csi_inter", "\x1b[2 q"),
            ("osc_bel", "\x1b]0;secret_title_xyz\x07"),
            ("osc_st", "\x1b]0;secret_title_st\x1b\\"),
        )

        # 1) Exhaustive streaming invariant: feed_all(AnsiStreamStripper(normalize_crlf=True)) == strip_ansi(raw).replace("\r\n", "\n")
        for lbl, esc in escapes:
            variants = (
                f"first\r{esc}\nsecond",
                f"first\r{esc}{esc}\nsecond",
                f"first\r\r{esc}\nsecond",
                f"first\r{esc}second",
                f"first\r{esc}",
                "first\r\x1b[31",
                "first\r\x1b]0;unterminated",
                f"first\r{esc}\x1b[31\nsecond",
            )
            for sample in variants:
                expected = ra.strip_ansi(sample).replace("\r\n", "\n")
                for split_at in range(len(sample) + 1):
                    st = ra.AnsiStreamStripper(normalize_crlf=True)
                    got = st.feed(sample[:split_at]) + st.feed(sample[split_at:]) + st.flush()
                    self.assertEqual(got, expected, f"{lbl} split@{split_at} {sample!r}")
                st1 = ra.AnsiStreamStripper(normalize_crlf=True)
                got1 = "".join(st1.feed(ch) for ch in sample) + st1.flush()
                self.assertEqual(got1, expected, f"{lbl} char-by-char {sample!r}")

        # Bounded O(1) state on 1 MiB incomplete CSI after CR
        st_big = ra.AnsiStreamStripper(normalize_crlf=True)
        self.assertEqual(st_big.feed("head\r\x1b[" + ("3" * (1024 * 1024))), "head")
        self.assertEqual(st_big.flush(), "\r")

        # 2) Long (>1250-char) multiline exact secret and 3-line mixed CRLF+LF secret across bulk + streaming + all 3 engines
        line1 = "opaqueSYNTHETIC-ML1-" + ("A" * 680) + "-TAIL1"
        line2 = "opaqueSYNTHETIC-ML2-" + ("B" * 680) + "-TAIL2"
        long_sec = line1 + "\n" + line2
        tri_a, tri_b, tri_c = "opaqueTRI_LINE_ONE_1111", "opaqueTRI_LINE_TWO_2222", "opaqueTRI_LINE_THREE_3333"
        tri_sec = f"{tri_a}\n{tri_b}\n{tri_c}"
        keys_json = root / "crlf_ansi_keys.json"
        keys_json.write_text(json.dumps({"long_ml": long_sec, "tri_ml": tri_sec}), encoding="utf-8")

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        stderr_lines = []
        for lbl, esc in escapes:
            stderr_lines.append(f"hdr_{lbl} {line1}\r{esc}\n{line2} keep_{lbl}\n")
        stderr_lines.append(f"mixed {tri_a}\r\x1b[38:2::255:0:0m\n{tri_b}\n{tri_c} keep_mixed\n")
        stderr_lines.append(f"tail_check {line1}\r\x1b]0;t\x1b\\\n{line2}\n")
        raw_stream = "".join(stderr_lines)

        fake_crlf = make_script("fake_crlf_ansi", f"""
import json, sys, time
data = {raw_stream!r}.encode("utf-8")
w = sys.stderr.buffer.write
f = sys.stderr.buffer.flush
# Emit across small/odd boundaries so CR, ESC, escape internals, and LF all split across writes
pos = 0
steps = (713, 1, 1, 2, 3, 1, 5, 697, 2, 1)
idx = 0
while pos < len(data):
    sz = steps[idx % len(steps)]
    idx += 1
    w(data[pos:pos + sz])
    f()
    pos += sz
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-crlf", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""")

        leaks = (line1, line2, tri_a, tri_b, tri_c, "38:2::255:0:0m", "secret_title_xyz", "secret_title_st")
        keeps = tuple(f"keep_{lbl}" for lbl, _ in escapes) + ("keep_mixed",)

        with patch.object(common.config, "REDACT_FILES", [str(keys_json)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            # Bulk common.redact + Poster + send_card (including mixed CRLF + ANSI + LF)
            red_bulk = common.redact(raw_stream)
            for lk in leaks:
                self.assertNotIn(lk, red_bulk, f"bulk leaked {lk}")
            for kp in keeps:
                self.assertIn(kp, red_bulk, f"bulk missing {kp}")
            # Non-secret CRLF is preserved in bulk common.redact
            self.assertEqual(common.redact("hello\r\nworld"), "hello\r\nworld")

            # Direct drain_stderr_to_log with split at every position inside CR + escape + LF
            for lbl, esc in escapes:
                sample = f"p {line1}\r{esc}\n{line2} keep_{lbl}\n"
                raw_b = sample.encode("utf-8")
                cr_pos = len(f"p {line1}".encode("utf-8"))
                for sp_off in (0, 1, 2, len(esc), len(esc) + 1):
                    split_at = cr_pos + sp_off
                    err_p = root / f"crlf_ansi_{lbl}_{sp_off}.log"
                    err_p.unlink(missing_ok=True)
                    tb = []
                    r_fd, w_fd = os.pipe()
                    def _w(fd=w_fd, a=raw_b[:split_at], b=raw_b[split_at:]):
                        try:
                            os.write(fd, a)
                            os.write(fd, b)
                        finally:
                            os.close(fd)
                    th = threading.Thread(target=_w)
                    th.start()
                    with os.fdopen(r_fd, "rb") as rf:
                        common.drain_stderr_to_log(rf, err_p, tail_box=tb)
                    th.join(timeout=5)
                    txt = err_p.read_text(encoding="utf-8")
                    self.assertNotIn(line1, txt, f"{lbl}@{sp_off}")
                    self.assertNotIn(line2, txt, f"{lbl}@{sp_off}")
                    self.assertIn(f"keep_{lbl}", txt, f"{lbl}@{sp_off}")
                    if tb:
                        self.assertNotIn(line1, tb[-1], f"tb {lbl}@{sp_off}")
                        self.assertNotIn(line2, tb[-1], f"tb {lbl}@{sp_off}")

            # All 3 real production engine stderr chains
            transport, srv_root = self._install_exec(root, fake_crlf, fake_crlf)
            with patch.object(bridge, "CLAUDE", str(fake_crlf)):
                r_cl = bridge.Runner({"session_id": None}).run("crlf-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_crlf)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("crlf-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_crlf_stderr.log"
            with patch.object(server_frontdesk, "HERE", root), \
                    patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                    patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                    patch.object(common.config, "CLAUDE", str(fake_crlf), create=True):
                sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("crlf-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")
            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                for lk in leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    self.assertNotIn(lk, rep_txt, f"{lbl} reply leaked {lk}")
                    self.assertNotIn(lk, common.redact(rep_txt), f"{lbl} re-redacted leaked {lk}")
                for kp in keeps:
                    self.assertIn(kp, log_txt, f"{lbl} log missing {kp}")

    def test_streaming_key_to_pem_handoff_and_unicode_whitespace_parity_across_all_engines(self):
        import server_frontdesk
        root = Path(self.tmp.name)

        def make_script(name, body):
            p = root / name
            p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
            return p

        b64_u = "QUJDREVGR0hJSktMTU5PUA=="
        b64_q = "WFlZWjEyMzQ1Njc4OTAxMjM0NTY="
        b64_ov = "T1ZFUkZMT1dQRU1CT0RZOTk4OA=="
        b64_in = "SU5MSU5FUEVNQk9EWTc3NjY="
        b64_enc = "RU5DUllQVEVEUFVCTElDS0VZNTU="
        b64_auth = "QVVUSFBFTUJPRFk0NDMzMjI="
        b64_ck = "Q09PS0lFUEVNQk9EWTEyMzQ="
        b64_qov = "UVVPVEVET1ZFUkZMT1dQRU04OA=="
        s_vtab = "opaqueSYNTHETIC_vtab_basic_991122"
        s_nbsp = "opaqueSYNTHETIC_nbsp_basic_882233"
        s_u3000 = "opaqueSYNTHETIC_u3000_basic_773344"
        s_ff_ov = "opaqueSYNTHETIC_ff_overflow_664455"
        s_after_end = "opaqueSYNTHETIC_after_pem_end_556677"
        s_ck_vtab = "opaqueSYNTHETIC_cookie_vtab_445566"

        # Table-driven chunked drain_stderr_to_log parity checks (including chunk splits inside -----BEGIN)
        cases = (
            ("unquoted_pem",
             f"private_key:\n{_PB}PRIVATE KEY-----\n{b64_u}\n-----END PRIVATE KEY-----\nkeep_unq_pem\n",
             (b64_u, "END PRIVATE KEY"), ("keep_unq_pem",)),
            ("quoted_pem",
             f'private_key:\n"{_PB}PRIVATE KEY-----\n{b64_q}\n-----END PRIVATE KEY-----"\nkeep_q_pem\n',
             (b64_q, "END PRIVATE KEY"), ("keep_q_pem",)),
            ("single_quoted_pem",
             f"private_key:\n'{_PB}PRIVATE KEY-----\n{b64_q}\n-----END PRIVATE KEY-----'\nkeep_sq_pem\n",
             (b64_q, "END PRIVATE KEY"), ("keep_sq_pem",)),
            ("edquoted_pem",
             f'\\"private_key\\":\n\\"{_PB}PRIVATE KEY-----\n{b64_q}\n-----END PRIVATE KEY-----\\"\nkeep_edq_pem\n',
             (b64_q, "END PRIVATE KEY"), ("keep_edq_pem",)),
            ("ov_quoted_pem",
             '{"debug":"' + ("x" * 22000) + '", "private_key":\n"-----' 'BEGIN PRIVATE KEY-----\n'
             + b64_ov + '\n-----END PRIVATE KEY-----", "keep":"keep_ov_qpem"}\n',
             (b64_ov, "END PRIVATE KEY"), ("keep_ov_qpem",)),
            ("inside_quoted_overflow_pem",
             'private_key:\n"' + ("z" * 22000) + ' -----' 'BEGIN PRIVATE KEY-----\n'
             + b64_qov + '\n-----END PRIVATE KEY-----"\nkeep_in_qov\n',
             (b64_qov, "END PRIVATE KEY"), ("keep_in_qov",)),
            ("inline_begin_end_unquoted",
             f"private_key:\n{_PB}RSA PRIVATE KEY----- {b64_in} -----END RSA PRIVATE KEY-----\nkeep_inline_be\n",
             (b64_in, "END RSA PRIVATE KEY"), ("keep_inline_be",)),
            ("encrypted_pem_after_key",
             f"private_key:\n{_PB}RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF\n\n{b64_enc}\n-----END RSA PRIVATE KEY-----\nkeep_enc_pem\n",
             (b64_enc, "DEK-Info", "END RSA PRIVATE KEY"), ("keep_enc_pem",)),
            ("auth_and_cookie_pem",
             f"Authorization:\n{_PB}PRIVATE KEY-----\n{b64_auth}\n-----END PRIVATE KEY-----\n"
             f"Cookie:\n{_PB}PRIVATE KEY-----\n{b64_ck}\n-----END PRIVATE KEY-----\nkeep_ac_pem\n",
             (b64_auth, b64_ck, "END PRIVATE KEY"), ("keep_ac_pem",)),
            ("pem_end_then_dangling_key",
             f'private_key:\n"{_PB}PRIVATE KEY-----\n{b64_q}\n-----END PRIVATE KEY-----", "api_key":\n"{s_after_end}"\nkeep_after_end\n',
             (b64_q, "END PRIVATE KEY", s_after_end), ("keep_after_end",)),
            ("non_pem_parity",
             'private_key:\n-----' 'BEGIN hello world\nprivate_key:\n"-----' 'BEGIN PRIVATE KEY-----"\nordinaryword\n',
             ("-----BEGIN hello",), ("hello world", "ordinaryword")),
            ("unicode_ws_auth_and_overflow",
             "Authorization:\nBasic\v" + (" " * 600) + f"{s_vtab} keep_vtab\n"
             + "Authorization:\nBasic\u00a0" + (" " * 600) + f"{s_nbsp} keep_nbsp\n"
             + "Authorization:\nBasic\u3000" + (" " * 600) + f"{s_u3000} keep_u3000\n"
             + '{"debug":"' + ("y" * 22000) + '", "api_key":\f\n"' + s_ff_ov + '", "k":"keep_ff"}\n'
             + f"Cookie:\vsid={s_ck_vtab}\nkeep_ck_vtab\n",
             (s_vtab, s_nbsp, s_u3000, s_ff_ov, s_ck_vtab),
             ("keep_vtab", "keep_nbsp", "keep_u3000", "keep_ff", "keep_ck_vtab")),
        )

        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            for lbl, text, leaks, keeps in cases:
                raw_b = text.encode("utf-8")
                err_p = root / f"pem_ws_{lbl}.log"
                tb = []
                r_fd, w_fd = os.pipe()
                def _write_chunked(fd=w_fd, data=raw_b):
                    try:
                        # Small odd chunk sizes explicitly split -----BEG + IN and UTF-8 whitespace
                        pos = 0
                        steps = (7, 5, 11, 3, 4093)
                        idx = 0
                        while pos < len(data):
                            sz = steps[idx % len(steps)]
                            idx += 1
                            os.write(fd, data[pos:pos + sz])
                            pos += sz
                    finally:
                        os.close(fd)
                th = threading.Thread(target=_write_chunked)
                th.start()
                with os.fdopen(r_fd, "rb") as rf:
                    common.drain_stderr_to_log(rf, err_p, tail_box=tb)
                th.join(timeout=5)
                log_txt = err_p.read_text(encoding="utf-8")
                for lk in leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    if tb:
                        self.assertNotIn(lk, tb[-1], f"{lbl} tail_box leaked {lk}")
                for kp in keeps:
                    self.assertIn(kp, log_txt, f"{lbl} log missing {kp}")

            # Verify all 3 real production engine stderr chains end-to-end on the combined payload
            combined = "".join(text for _, text, _, _ in cases)
            all_leaks = (
                b64_u, b64_q, b64_ov, b64_in, b64_enc, b64_auth, b64_ck, b64_qov,
                "END PRIVATE KEY", "END RSA PRIVATE KEY", "DEK-Info",
                s_vtab, s_nbsp, s_u3000, s_ff_ov, s_after_end, s_ck_vtab,
            )
            all_keeps = (
                "keep_unq_pem", "keep_q_pem", "keep_sq_pem", "keep_edq_pem",
                "keep_ov_qpem", "keep_in_qov", "keep_inline_be", "keep_enc_pem",
                "keep_ac_pem", "keep_after_end", "hello world", "ordinaryword",
                "keep_vtab", "keep_nbsp", "keep_u3000", "keep_ff", "keep_ck_vtab",
            )
            fake_pem_ws = make_script("fake_pem_ws", f"""
import json, sys
data = {combined!r}.encode("utf-8")
w = sys.stderr.buffer.write
f = sys.stderr.buffer.flush
# Split right inside -----BEG / IN as well as over 4096-byte pipe frames
pos = 0
steps = (19, 7, 13, 4091, 5)
idx = 0
while pos < len(data):
    sz = steps[idx % len(steps)]
    idx += 1
    w(data[pos:pos + sz])
    f()
    pos += sz
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-pemws", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""")
            transport, srv_root = self._install_exec(root, fake_pem_ws, fake_pem_ws)
            with patch.object(bridge, "CLAUDE", str(fake_pem_ws)):
                r_cl = bridge.Runner({"session_id": None}).run("pemws-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_pem_ws)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("pemws-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_pemws_stderr.log"
            with patch.object(server_frontdesk, "HERE", root), \
                    patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                    patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                    patch.object(common.config, "CLAUDE", str(fake_pem_ws), create=True):
                sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("pemws-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")
            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                for lk in all_leaks:
                    self.assertNotIn(lk, log_txt, f"{lbl} log leaked {lk}")
                    self.assertNotIn(lk, rep_txt, f"{lbl} reply leaked {lk}")
                    self.assertNotIn(lk, common.redact(rep_txt), f"{lbl} re-redacted leaked {lk}")
                for kp in all_keeps:
                    self.assertIn(kp, log_txt, f"{lbl} log missing {kp}")

            # Verify tail_box directly on the exact key-to-PEM / whitespace reproducers when near EOF
            for lbl, tail_payload, sec in (
                ("tail_unq_pem", f"private_key:\n{_PB}PRIVATE KEY-----\n{b64_u}\n-----END PRIVATE KEY-----\n", b64_u),
                ("tail_q_pem", f'private_key:\n"{_PB}PRIVATE KEY-----\n{b64_q}\n-----END PRIVATE KEY-----"\n', b64_q),
                ("tail_q_pem_vtab", f'private_key:\n"{_PB}PRIVATE KEY-----\v\n{b64_q}\n-----END PRIVATE KEY-----"\n', b64_q),
                ("tail_vtab", "Authorization:\nBasic\v" + (" " * 600) + f"{s_vtab}\n", s_vtab),
                ("tail_nbsp", "Authorization:\nBasic\u00a0" + (" " * 600) + f"{s_nbsp}\n", s_nbsp),
            ):
                p_log = root / f"{lbl}.log"
                tb = []
                common.drain_stderr_to_log(io.BytesIO(tail_payload.encode("utf-8")), p_log, tail_box=tb)
                self.assertTrue(tb, lbl)
                self.assertNotIn(sec, tb[-1], lbl)
                self.assertIn("[已隐藏]", tb[-1], lbl)
                self.assertNotIn(sec, p_log.read_text(encoding="utf-8"), lbl)

    def test_quoted_pem_unicode_header_whitespace_and_error_fallback_pre_redaction(self):
        import remote_backend
        import server_frontdesk
        import spawn_worker
        import server_frontdesk_exec as fdexec

        root = Path(self.tmp.name)
        b64_body = "QUJDREVGR0hJSktMTU5PUA=="
        uni_ws = ("\v", "\f", "\u00a0", "\u3000", " \v", "\v ")

        # 1) Quoted / single-quoted / edquoted / overflow / encrypted PEM with Unicode whitespace before newline
        pem_vectors = []
        for idx, ws in enumerate(uni_ws):
            pem_vectors.extend([
                (f"dq_{idx}", f'private_key:\n"{_PB}PRIVATE KEY-----{ws}\n{b64_body}\n-----END PRIVATE KEY-----"\nkeep_dq_{idx}\n', f"keep_dq_{idx}"),
                (f"sq_{idx}", f"private_key:\n'{_PB}PRIVATE KEY-----{ws}\n{b64_body}\n-----END PRIVATE KEY-----'\nkeep_sq_{idx}\n", f"keep_sq_{idx}"),
                (f"edq_{idx}", f'\\"private_key\\":\n\\"{_PB}PRIVATE KEY-----{ws}\n{b64_body}\n-----END PRIVATE KEY-----\\"\nkeep_edq_{idx}\n', f"keep_edq_{idx}"),
                (f"ov_{idx}", '{"d":"' + ("x" * 22000) + f'", "private_key":\n"{_PB}PRIVATE KEY-----{ws}\n{b64_body}\n-----END PRIVATE KEY-----", "k":"keep_ov_{idx}"}}\n', f"keep_ov_{idx}"),
                (f"enc_{idx}", f'private_key:\n"{_PB}RSA PRIVATE KEY-----{ws}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF\n\n{b64_body}\n-----END RSA PRIVATE KEY-----"\nkeep_enc_{idx}\n', f"keep_enc_{idx}"),
            ])

        with patch.object(common.config, "REDACT_FILES", [], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True), \
                patch.object(bridge, "WORKDIR", root), \
                patch.object(bridge, "HERE", root), \
                patch.object(bridge, "STATE", root / "state.json"), \
                patch.object(bridge, "FRONTDESK_RECORD", root / "fd.json"), \
                patch.object(bridge, "PERM_ARGS", []), \
                patch.object(server_frontdesk, "RECORD", root / "srv_fd.json"), \
                patch.object(server_frontdesk, "workdir", lambda: root), \
                patch.object(common.config, "CLAUDE_PERMISSION_ARGS", [], create=True):
            common._exact_cache["mtime"] = None
            for lbl, raw, keep in pem_vectors:
                bulk = common.redact(raw)
                self.assertNotIn(b64_body, bulk, f"bulk {lbl}")
                self.assertIn(keep, bulk, f"bulk {lbl}")
                log_p = root / f"upem_{lbl}.log"
                tb = []
                # Byte-split right inside the header/whitespace/newline boundary
                raw_b = raw.encode("utf-8")
                r_fd, w_fd = os.pipe()
                def _w(fd=w_fd, data=raw_b):
                    try:
                        pos = 0
                        steps = (23, 3, 2, 1, 7, 4093)
                        k = 0
                        while pos < len(data):
                            sz = steps[k % len(steps)]
                            k += 1
                            os.write(fd, data[pos:pos + sz])
                            pos += sz
                    finally:
                        os.close(fd)
                th = threading.Thread(target=_w)
                th.start()
                with os.fdopen(r_fd, "rb") as rf:
                    common.drain_stderr_to_log(rf, log_p, tail_box=tb)
                th.join(timeout=5)
                streamed = log_p.read_text(encoding="utf-8")
                self.assertNotIn(b64_body, streamed, f"stream {lbl}")
                self.assertNotIn("END PRIVATE KEY", streamed, f"stream {lbl}")
                self.assertNotIn("END RSA PRIVATE KEY", streamed, f"stream {lbl}")
                self.assertIn(keep, streamed, f"stream {lbl}")
                if tb:
                    self.assertNotIn(b64_body, tb[-1], f"tail {lbl}")

            # Non-whitespace after Unicode ws or space/tab after bare CR on inline PEM line preserves prose (bulk parity)
            for lbl_np, non_pem_sample in (
                ("uni_after_ws", 'private_key:\n"-----' 'BEGIN PRIVATE KEY----- \vQUJDRA==\nordinaryword\n'),
                ("cr_space", 'private_key:\n"-----' 'BEGIN PRIVATE KEY----- QUJDRA==\r \nordinaryword\nkeep safe!\n'),
                ("cr_tab", 'private_key:\n"-----' 'BEGIN PRIVATE KEY----- QUJDRA==\r\t\nordinaryword\nkeep safe!\n'),
            ):
                p_np = root / f"upem_non_pem_{lbl_np}.log"
                common.drain_stderr_to_log(io.BytesIO(non_pem_sample.encode("utf-8")), p_np)
                self.assertIn("ordinaryword", p_np.read_text(encoding="utf-8"), lbl_np)

            # All 3 real engines on Unicode header-whitespace quoted PEM
            eng_payload = "".join(raw for lbl, raw, _ in pem_vectors if lbl.startswith(("dq_", "enc_")))
            fake_upem = root / "fake_upem"
            fake_upem.write_text("#!/usr/bin/env python3\n" + f"""
import json, sys
sys.stderr.write({eng_payload!r})
sys.stderr.flush()
if "--agy" in sys.argv:
    print(json.dumps({{"event": "result", "conversation_id": "c-upem", "result": {{"status": "FAILED", "error": "err"}}}}), flush=True)
sys.exit(1)
""", encoding="utf-8")
            fake_upem.chmod(fake_upem.stat().st_mode | stat.S_IEXEC)
            transport, srv_root = self._install_exec(root, fake_upem, fake_upem)
            with patch.object(bridge, "CLAUDE", str(fake_upem)):
                r_cl = bridge.Runner({"session_id": None}).run("upem-cl")
            cl_log = (root / "claude_stderr.log").read_text(encoding="utf-8")
            with patch.object(bridge, "AGY", str(fake_upem)):
                r_ag = bridge.Runner({"frontdesk_kind": "agy"}).run("upem-ag")
            ag_log = (root / "agy_stderr.log").read_text(encoding="utf-8")
            srv_log_p = root / "srv_upem_stderr.log"
            with patch.object(server_frontdesk, "HERE", root), \
                    patch.object(common.config, "FRONTDESK_NODE", "n1", create=True), \
                    patch.object(common.config, "SERVER_NODES", {"n1": "h1"}, create=True), \
                    patch.object(common.config, "CLAUDE", str(fake_upem), create=True):
                sp = server_frontdesk.spawner(transport, "n1", root=srv_root, log_path=srv_log_p)
                r_sv = server_frontdesk.FrontDesk({}, lambda: None, sp, node="n1").run("upem-sv")
            sv_log = srv_log_p.read_text(encoding="utf-8")
            for lbl, log_txt, rep_txt in (("cl", cl_log, r_cl), ("ag", ag_log, r_ag), ("sv", sv_log, r_sv)):
                self.assertNotIn(b64_body, log_txt, lbl)
                self.assertNotIn(b64_body, rep_txt, lbl)
                self.assertNotIn(b64_body, common.redact(rep_txt), lbl)
                self.assertIn("keep_dq_0", log_txt, lbl)
                self.assertIn("keep_enc_0", log_txt, lbl)

        # 2) Pre-redaction error-slicing regressions: common._short_error, spawn_worker._run_worker, RemoteAdapter.read
        long_exact = "OPAQUE_LONG_WORKER_SECRET_" + ("Z" * 500) + "_END_TAIL_9988"
        ml_exact_1 = "OPAQUE_ERR_ML_ONE_1122"
        ml_exact_2 = "OPAQUE_ERR_ML_TWO_3344"
        keys_json = root / "err_slice_keys.json"
        keys_json.write_text(json.dumps({"long": long_exact, "ml": f"{ml_exact_1}\n{ml_exact_2}"}), encoding="utf-8")

        with patch.object(common.config, "REDACT_FILES", [str(keys_json)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            # common._short_error must redact BEFORE selecting the last line
            for raw_err, leak in (
                ("Authorization:\nBasic\nopaqueSYNTHETIC_auth_112233", "opaqueSYNTHETIC_auth_112233"),
                (f"{_PB}PRIVATE KEY-----\n{b64_body}", b64_body),
                (f"prefix\n{ml_exact_1}\n{ml_exact_2}", ml_exact_2),
            ):
                short = common._short_error(subprocess.CompletedProcess(["lark-cli"], 1, "", raw_err))
                self.assertNotIn(leak, short, f"_short_error leaked {leak}: {short!r}")
                self.assertIn("[已隐藏]", short)

            # spawn_worker._run_worker error fallback must redact BEFORE taking [-400:]
            reg = root / "workers_err.json"
            snap = fdexec.process_snapshot(os.getpid())
            import socket
            reg.write_text(json.dumps({
                "w-err": {
                    "status": "running", "host": socket.gethostname(), "pid": os.getpid(),
                    "process_start": snap["process_start"], "comm": snap["comm"], "kind": "worker",
                    "cwd": str(root), "run_id": "run-err", "owner": "frontdesk",
                }
            }), encoding="utf-8")
            sent_inputs = []

            class _FakeChild:
                pid = os.getpid()
                returncode = 1
                def communicate(self, input=None):
                    return ("not json", f"Authorization:\nBasic\nopaqueSYNTHETIC_wkr_7766\n{long_exact}\n")

            ns = type("Args", (), {"name": "w-err", "task": "t", "model": None, "effort": None,
                                   "run_id": "run-err", "ready_fd": None})()
            with patch.object(spawn_worker, "WORKDIR", str(root)), \
                    patch.object(spawn_worker, "PERM_ARGS", []):
                rc = spawn_worker._run_worker(
                    ns, reg_path=reg, claude_bin="/bin/false", notify_script="/bin/true",
                    popen_fn=lambda *a, **kw: _FakeChild(),
                    run_fn=lambda *a, **kw: sent_inputs.append(kw.get("input", "")),
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(sent_inputs), 1)
            self.assertNotIn("opaqueSYNTHETIC_wkr_7766", sent_inputs[0])
            self.assertNotIn("_END_TAIL_9988", sent_inputs[0])
            self.assertNotIn("ZZZZZZZZ", sent_inputs[0])
            self.assertIn("[已隐藏]", sent_inputs[0])

            # RemoteAdapter.read must redact BEFORE slicing [-lines:]
            class _FakeBackend:
                states = {}
                def link_state(self, label):
                    return {"status": "connected"}
                def screen(self, label, sid, lines):
                    return f"line0\n{ml_exact_1}\n{ml_exact_2}\n"
            adapter = remote_backend.RemoteAdapter(_FakeBackend())
            adapter._check = lambda binding: None
            b = remote_backend.Binding("s1", "w1", "w1:%0", "t1", "claude", "s1", 1234)
            out_scr = adapter.read(b, lines=1)
            self.assertNotIn(ml_exact_2, out_scr)
            self.assertIn("[已隐藏]", out_scr)


class PreRedactionDualDigestAttributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        common._exact_cache["mtime"] = None

    def tearDown(self):
        common._exact_cache["mtime"] = None

    def _make_gm(self, adapter=None):
        root = Path(self.tmp.name)
        posted = []
        logs = []

        class _Adapter:
            def prompt(self, binding, text, **kw):
                return {"stage": "submitted", "delivered": True}

        gm = groups.GroupManager(
            adapter or _Adapter(), owner="ou_owner", store=root / "groups.json", asks_dir=root / "asks",
            registry_path=root / "reg.txt", projects_root=root / "proj",
            send=lambda text, **kw: posted.append((text, kw)), log=logs.append, clock=lambda: 1000.0,
        )
        return gm, posted, logs, root

    def test_cross_module_digest_parity_including_isolated_remote_agent(self):
        raw = "  第一行\t  中文前缀🚀 " + ("a" * 55) + "\n   APP_SECRET=synth_tail_123456  "
        norm = " ".join(raw.split())
        want_full = hashlib.sha256(norm.encode("utf-8")).hexdigest()
        want_probe = hashlib.sha256(norm[:60].encode("utf-8")).hexdigest()

        # Local remote_agent module
        self.assertEqual(ra.prompt_digests(raw), (want_full, want_probe))

        # Standalone isolated remote_agent.py via python3 -I
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(HERE.parent / "router" / "remote_agent.py", Path(d) / "remote_agent.py")
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import json, sys; sys.path.insert(0, sys.argv[1]); import remote_agent as r; "
                 "raw = sys.stdin.read(); "
                 "p_cl = r.project({'type': 'user', 'message': {'content': raw}}); "
                 "p_cx = r.project_kind('codex', {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': raw}}); "
                 "p_ag = r.project_kind('agy', {'type': 'USER_INPUT', 'content': '<USER_REQUEST>' + raw + '</USER_REQUEST>'}); "
                 "print(json.dumps([p_cl, p_cx, p_ag], ensure_ascii=False))", d],
                input=raw, cwd=d, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            p_cl, p_cx, p_ag = json.loads(res.stdout)

        for proj in (p_cl, p_cx, p_ag):
            self.assertEqual(proj["prompt_full_sha256"], want_full)
            self.assertEqual(proj["probe_sha256"], want_probe)
            # Zero plaintext secret leaves remote host in projected text
            self.assertNotIn("synth_tail_123456", json.dumps(proj, ensure_ascii=False))

        # Local transcript trackers preserve projected remote digests AND compute matching local digests
        for tracker, proj_entry, raw_entry, end_entry in (
            (transcript.TurnTracker(), p_cl, {"type": "user", "message": {"content": raw}},
             {"type": "system", "subtype": "turn_duration"}),
            (transcript.CodexTracker(), p_cx, {"type": "event_msg", "payload": {"type": "user_message", "message": raw}},
             {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}}),
            (transcript.AgyTracker(), p_ag, {"type": "USER_INPUT", "content": f"<USER_REQUEST>{raw}</USER_REQUEST>"},
             {"type": "PLANNER_RESPONSE", "content": "done", "status": "DONE"}),
        ):
            tracker.feed(proj_entry)
            t_remote = tracker.feed(end_entry)
            self.assertEqual(t_remote.prompt_digests, [(want_full, want_probe)])

            tracker.feed(raw_entry)
            t_local = tracker.feed(end_entry)
            self.assertEqual(t_local.prompt_digests, [(want_full, want_probe)])

    def test_opaque_local_secret_never_persisted_in_pending_and_attributions_succeed_local_and_remote(self):
        root = Path(self.tmp.name)
        opaque = "opaque-local-only-secret-4242"
        keyfile = root / "opaque.env"
        keyfile.write_text(f"X={opaque}\n")

        with patch.object(common.config, "REDACT_FILES", [str(keyfile)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            gm, posted, _, _ = self._make_gm()
            binding = object()
            g = {"chat_id": "oc_1", "name": "alpha", "status": "active", "kind": "claude"}
            gm.groups["w/alpha"] = g
            gm.bindings["w/alpha"] = binding

            prompt = f"{opaque} 请帮我看下配置"
            gm._deliver("w/alpha", g, binding, prompt, origin="group", mention="ou_alice")
            # Disk groups.json MUST NOT contain the opaque secret anywhere
            disk = (root / "groups.json").read_text()
            self.assertNotIn(opaque, disk)
            self.assertNotIn("probe", g["pending"][0])
            self.assertEqual(len(g["pending"][0]["prompt_full_sha256"]), 64)
            self.assertEqual(len(g["pending"][0]["probe_sha256"]), 64)

            # Local turn attribution
            tr_local = transcript.TurnTracker()
            tr_local.feed({"type": "user", "message": {"content": prompt}})
            tr_local.feed({"type": "assistant", "message": {"content": [{"type": "text", "text": "已完成"}]}})
            t_local = tr_local.feed({"type": "system", "subtype": "turn_duration"})
            gm._post_turn("w/alpha", g, t_local)
            self.assertEqual(posted[-1][1].get("mention"), "ou_alice")
            self.assertEqual(g["pending"], [])

            # Remote turn attribution (through remote_agent.project())
            gm._deliver("w/alpha", g, binding, prompt, origin="group", mention="ou_bob")
            proj_u = ra.project({"type": "user", "message": {"content": prompt}})
            proj_a = ra.project({"type": "assistant", "message": {"content": [{"type": "text", "text": "远端完成"}]}})
            proj_d = ra.project({"type": "system", "subtype": "turn_duration"})
            tr_rem = transcript.TurnTracker()
            tr_rem.feed(proj_u)
            tr_rem.feed(proj_a)
            t_rem = tr_rem.feed(proj_d)
            gm._post_turn("w/alpha", g, t_rem)
            self.assertEqual(posted[-1][1].get("mention"), "ou_bob")
            self.assertEqual(g["pending"], [])

    def test_shared_60_char_prefix_with_different_tail_secrets_and_missing_first_turn(self):
        gm, posted, _, _ = self._make_gm()
        binding = object()
        g = {"chat_id": "oc_1", "name": "alpha", "status": "active", "kind": "claude"}
        gm.groups["w/alpha"] = g
        gm.bindings["w/alpha"] = binding

        prompt_a = ("x" * 60) + " api_key=synthetic-secret-A"
        prompt_b = ("x" * 60) + " api_key=synthetic-secret-B"
        gm._deliver("w/alpha", g, binding, prompt_a, origin="group", mention="ou_userA")
        gm._deliver("w/alpha", g, binding, prompt_b, origin="group", mention="ou_userB")
        self.assertEqual(g["pending"][0]["probe_sha256"], g["pending"][1]["probe_sha256"])
        self.assertNotEqual(g["pending"][0]["prompt_full_sha256"], g["pending"][1]["prompt_full_sha256"])

        # Turn A is missing; Turn B arrives through remote projection (where secret tail is already redacted in text!)
        proj_u = ra.project({"type": "user", "message": {"content": prompt_b}})
        proj_a = ra.project({"type": "assistant", "message": {"content": [{"type": "text", "text": "B好了"}]}})
        proj_d = ra.project({"type": "system", "subtype": "turn_duration"})
        tr = transcript.TurnTracker()
        tr.feed(proj_u)
        tr.feed(proj_a)
        turn_b = tr.feed(proj_d)

        gm._post_turn("w/alpha", g, turn_b)
        # MUST attribute to ou_userB and NEVER steal ou_userA!
        self.assertEqual(posted[-1][1].get("mention"), "ou_userB")
        self.assertEqual(len(g["pending"]), 1)
        self.assertEqual(g["pending"][0]["mention"], "ou_userA")

        # Now test mismatched full digest sharing probe_sha256: Turn C MUST NOT steal remaining Request A!
        prompt_c = ("x" * 60) + " api_key=synthetic-secret-C"
        tr2 = transcript.TurnTracker()
        tr2.feed(ra.project({"type": "user", "message": {"content": prompt_c}}))
        tr2.feed(ra.project({"type": "assistant", "message": {"content": [{"type": "text", "text": "C好了"}]}}))
        turn_c = tr2.feed(ra.project({"type": "system", "subtype": "turn_duration"}))
        gm._post_turn("w/alpha", g, turn_c)
        self.assertIsNone(posted[-1][1].get("mention"))
        self.assertEqual(len(g["pending"]), 1)
        self.assertEqual(g["pending"][0]["mention"], "ou_userA")

    def test_duplicate_identical_prompts_consume_fifo_and_ambiguous_probe_or_legacy_never_steals_mention(self):
        gm, posted, logs, _ = self._make_gm()
        binding = object()
        g = {"chat_id": "oc_1", "name": "alpha", "status": "active", "kind": "claude"}
        gm.groups["w/alpha"] = g
        gm.bindings["w/alpha"] = binding

        # 1) Identical full prompts -> strict FIFO
        gm._deliver("w/alpha", g, binding, "请跑一次全量检查", origin="group", mention="ou_first")
        gm._deliver("w/alpha", g, binding, "请跑一次全量检查", origin="group", mention="ou_second")
        full_h, probe_h = ra.prompt_digests("请跑一次全量检查")
        gm._post_turn("w/alpha", g, transcript.Turn("请跑一次全量检查", None, "第一次", prompts=["请跑一次全量检查"],
                                                    prompt_digests=[(full_h, probe_h)]))
        self.assertEqual(posted[-1][1].get("mention"), "ou_first")
        gm._post_turn("w/alpha", g, transcript.Turn("请跑一次全量检查", None, "第二次", prompts=["请跑一次全量检查"],
                                                    prompt_digests=[(full_h, probe_h)]))
        self.assertEqual(posted[-1][1].get("mention"), "ou_second")
        self.assertEqual(g["pending"], [])

        # 2) Missing prompt_full_sha256: unique probe_sha256 succeeds
        p_a = ("y" * 60) + " partA"
        p_b = ("y" * 60) + " partB"
        gm._deliver("w/alpha", g, binding, p_a, origin="group", mention="ou_only")
        _, shared_probe = ra.prompt_digests(p_a)
        gm._post_turn("w/alpha", g, transcript.Turn("y" * 60, None, "唯一前缀命中", prompts=["y" * 60],
                                                    prompt_digests=[(None, shared_probe)]))
        self.assertEqual(posted[-1][1].get("mention"), "ou_only")
        self.assertEqual(g["pending"], [])

        # 3) Missing prompt_full_sha256 with TWO distinct pending entries sharing probe_sha256 -> AMBIGUOUS (no steal!)
        gm._deliver("w/alpha", g, binding, p_a, origin="group", mention="ou_A")
        gm._deliver("w/alpha", g, binding, p_b, origin="group", mention="ou_B")
        gm._post_turn("w/alpha", g, transcript.Turn("y" * 60, None, "歧义回复", prompts=["y" * 60],
                                                    prompt_digests=[(None, shared_probe)]))
        self.assertIsNone(posted[-1][1].get("mention"))
        self.assertNotIn("Lark 前台派来", posted[-1][0])
        self.assertNotIn("终端输入", posted[-1][0])
        self.assertEqual(len(g["pending"]), 2)
        self.assertTrue(any("ambiguous pending attribution match" in m for m in logs))

        # 4) Legacy pre-upgrade pending entries after restart: migrated off plaintext immediately, unique succeeds,
        #    ambiguous refuses to steal
        g["pending"] = [{"probe": "legacy unique prompt", "origin": "group", "mention": "ou_legacy", "at": 900}]
        gm.save()
        gm2, posted2, logs2, _ = self._make_gm()
        g2 = gm2.groups["w/alpha"]
        self.assertNotIn("probe", g2["pending"][0])
        self.assertIn("legacy_probe_sha256", g2["pending"][0])
        self.assertNotIn("prompt_full_sha256", g2["pending"][0])
        gm2._post_turn("w/alpha", g2, transcript.Turn("legacy unique prompt details", None, "ok",
                                                      prompts=["legacy unique prompt details"]))
        self.assertEqual(posted2[-1][1].get("mention"), "ou_legacy")
        self.assertEqual(g2["pending"], [])

        g2["pending"] = [
            {"probe": "shared legacy prefix", "origin": "group", "mention": "ou_leg1", "at": 900},
            {"probe": "shared legacy prefix", "origin": "frontdesk", "mention": None, "at": 901},
        ]
        gm2._post_turn("w/alpha", g2, transcript.Turn("shared legacy prefix extra", None, "ambig",
                                                      prompts=["shared legacy prefix extra"]))
        self.assertIsNone(posted2[-1][1].get("mention"))
        self.assertNotIn("Lark 前台派来", posted2[-1][0])
        self.assertEqual(len(g2["pending"]), 2)
        self.assertTrue(any("ambiguous pending attribution match" in m for m in logs2))

    def test_legacy_plaintext_probe_migrated_on_restart_save_and_mixed_queue_ambiguity(self):
        root = Path(self.tmp.name)
        opaque = "opaque-legacy-probe-secret-9191"
        long_opaque = "opaqueSYNTHETIC" + ("a1b2c3d4e5f6g7h8" * 5)  # 95 chars: truncated in middle by old [:60]
        ws_opaque = "opaque ws synthetic   secret 7788990011223344556677889900"
        keyfile = root / "legacy.yaml"
        keyfile.write_text(
            f'short: "{opaque}"\n'
            f'long: "{long_opaque}"\n'
            f'spaced: "{ws_opaque}"\n',
            encoding="utf-8",
        )
        store = root / "groups.json"

        # Seed pre-upgrade groups.json using exact old producer rule (" ".join(text.split())[:60]) cutting long
        # secrets at start, mid-string, and inside whitespace-containing secrets, PLUS an already-migrated entry
        # carrying an untrusted leftover `preview`.
        old_probe_mid = " ".join(f"normal {long_opaque}".split())[:60]
        old_probe_start = " ".join(f"{long_opaque} tail".split())[:60]
        old_probe_ws = " ".join(f"prefix {ws_opaque}".split())[:60]
        stale_migrated_hash = hashlib.sha256(b"stale migrated probe").hexdigest()
        store.write_text(json.dumps({
            "groups": {
                "w/alpha": {
                    "chat_id": "oc_1", "name": "alpha", "status": "active", "kind": "claude",
                    "pending": [
                        {"probe": old_probe_mid, "origin": "group", "mention": "ou_old_mid", "at": 800},
                        {"probe": old_probe_start, "origin": "group", "mention": "ou_old_start", "at": 801},
                        {"probe": old_probe_ws, "origin": "group", "mention": "ou_old_ws", "at": 802},
                        {"legacy_probe_sha256": stale_migrated_hash, "legacy_probe_len": 20,
                         "preview": f"normal {long_opaque[:35]}…", "origin": "group", "mention": "ou_stale", "at": 803},
                    ],
                }
            }
        }))

        leaked_fragments = (
            "opaqueSYNTHETIC", "a1b2c3d4e5f6g7h8", "opaque ws synthetic", "778899001122",
        )
        with patch.object(common.config, "REDACT_FILES", [str(keyfile)], create=True), \
                patch.object(common.config, "ASR_KEY_FILE", "", create=True):
            common._exact_cache["mtime"] = None
            # Restart 1: loading old groups.json MUST migrate immediately and wipe plaintext AND untrusted preview!
            gm1, posted1, _, _ = self._make_gm()
            disk1 = store.read_text()
            self.assertNotIn('"probe"', disk1)
            self.assertNotIn('"preview"', disk1)
            for frag in leaked_fragments:
                self.assertNotIn(frag, disk1, f"leaked legacy fragment on reload: {frag}")
            self.assertEqual(len(gm1.groups["w/alpha"]["pending"]), 4)
            for p_entry in gm1.groups["w/alpha"]["pending"]:
                self.assertNotIn("probe", p_entry)
                self.assertNotIn("preview", p_entry)
                self.assertNotIn("prompt_full_sha256", p_entry)
                self.assertIn("legacy_probe_sha256", p_entry)

            # Additional save + adding a new modern request + second restart: zero legacy fragments rewritten
            gm1.save()
            binding = object()
            gm1.bindings["w/alpha"] = binding
            gm1._deliver("w/alpha", gm1.groups["w/alpha"], binding, "second modern prompt", origin="group", mention="ou_new")
            disk2 = store.read_text()
            self.assertNotIn('"probe"', disk2)
            for frag in leaked_fragments:
                self.assertNotIn(frag, disk2, f"leaked legacy fragment after save: {frag}")

            gm2, posted2, _, _ = self._make_gm()
            disk3 = store.read_text()
            for frag in leaked_fragments:
                self.assertNotIn(frag, disk3, f"leaked legacy fragment after 2nd restart: {frag}")

            # Original migrated legacy entry STILL attributes uniquely after two restarts!
            gm2._post_turn("w/alpha", gm2.groups["w/alpha"],
                           transcript.Turn(f"normal {long_opaque}", None, "legacy reply",
                                           prompts=[f"normal {long_opaque}"]))
            self.assertEqual(posted2[-1][1].get("mention"), "ou_old_mid")
            self.assertEqual(len(gm2.groups["w/alpha"]["pending"]), 4)

        # Mixed upgrade queue ambiguity (legacy 60-char prefix + modern entry sharing same 60-char prefix)
        prefix60 = "x" * 60
        store.write_text(json.dumps({
            "groups": {
                "w/alpha": {
                    "chat_id": "oc_1", "name": "alpha", "status": "active", "kind": "claude",
                    "pending": [{"probe": prefix60, "origin": "group", "mention": "ou_legacy_A", "at": 800}],
                }
            }
        }))
        gm3, posted3, logs3, _ = self._make_gm()
        g3 = gm3.groups["w/alpha"]
        binding3 = object()
        gm3.bindings["w/alpha"] = binding3
        prompt_b = prefix60 + " request-B"
        gm3._deliver("w/alpha", g3, binding3, prompt_b, origin="group", mention="ou_modern_B")
        self.assertNotIn('"probe"', store.read_text())

        # 1) Turn missing prompt_full_sha256 with shared probe_sha256 -> AMBIGUOUS across legacy A + modern B!
        full_b, shared_probe = ra.prompt_digests(prompt_b)
        gm3._post_turn("w/alpha", g3, transcript.Turn(prefix60, None, "mixed ambiguous", prompts=[prefix60],
                                                      prompt_digests=[(None, shared_probe)]))
        self.assertIsNone(posted3[-1][1].get("mention"))
        self.assertNotIn("终端输入", posted3[-1][0])
        self.assertNotIn("Lark 前台派来", posted3[-1][0])
        self.assertEqual(len(g3["pending"]), 2)
        self.assertTrue(any("ambiguous pending attribution match" in m for m in logs3))

        # 2) Turn WITH exact prompt_full_sha256 for B -> matches B first (full-hash priority), leaves A pending!
        gm3._post_turn("w/alpha", g3, transcript.Turn(prompt_b, None, "exact B", prompts=[prompt_b],
                                                      prompt_digests=[(full_b, shared_probe)]))
        self.assertEqual(posted3[-1][1].get("mention"), "ou_modern_B")
        self.assertEqual(len(g3["pending"]), 1)

        # 3) Remaining migrated legacy A now uniquely matches!
        gm3._post_turn("w/alpha", g3, transcript.Turn(prefix60, None, "now A", prompts=[prefix60],
                                                      prompt_digests=[(None, shared_probe)]))
        self.assertEqual(posted3[-1][1].get("mention"), "ou_legacy_A")
        self.assertEqual(g3["pending"], [])


if __name__ == "__main__":
    unittest.main()
