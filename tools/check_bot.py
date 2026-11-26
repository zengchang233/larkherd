#!/usr/bin/env python3
"""Read the Mac bot's own app metadata. No messages, event consumer or OAuth flow.

auth scopes filters user scopes in this CLI. This reads the same application
info endpoint and keeps token_types=tenant for the bot permission comparison.
Only selected non-secret fields are retained or printed.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from preflight import configuration_gaps, literal_settings

ROOT = Path(__file__).resolve().parents[1]
MESSAGE_EVENT = "im.message.receive_v1"


class CheckError(RuntimeError):
    pass


def summarize(payload, expected_app_id, required, dm_required):
    if payload.get("ok") is not True or payload.get("identity") != "bot":
        raise CheckError("bot_application_info_request_not_successful")
    app = (payload.get("data") or {}).get("app")
    if not isinstance(app, dict) or app.get("app_id") != expected_app_id:
        raise CheckError("application_identity_mismatch")
    entries = app.get("scopes")
    if not isinstance(entries, list):
        raise CheckError("scope_metadata_unavailable")
    tenant, user, unclassified = set(), set(), set()
    for entry in entries:
        name = entry.get("scope")
        if not isinstance(name, str):
            continue
        types = entry.get("token_types") or []
        if "tenant" in types:
            tenant.add(name)
        if "user" in types:
            user.add(name)
        if not types:
            unclassified.add(name)
    callback = app.get("callback_info") or {}
    subscriptions = callback.get("subscribed_callbacks")
    known_callbacks = isinstance(subscriptions, list) and all(isinstance(x, str) for x in subscriptions)
    unmatched = [scope for scope in required if scope not in tenant]
    return {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "app_id": expected_app_id,
        "app_name": app.get("app_name"),
        "identity": "bot",
        "source": "GET /open-apis/application/v6/applications/{app_id}",
        "online_version_present": bool(app.get("online_version_id")),
        "callback_type": callback.get("callback_type"),
        "subscribed_callbacks": subscriptions if known_callbacks else None,
        # callback_info lists interactive callbacks, not the event subscriptions.
        "message_receive_event_subscribed": None,
        "event_subscription_verification": "not_checked",
        "event_subscription_source": None,
        "tenant_scopes": sorted(tenant),
        "tenant_scope_count": len(tenant),
        "unclassified_scopes": sorted(unclassified),
        "dm_required_scopes_present": all(scope in tenant for scope in dm_required),
        "dm_unmatched_scopes": [scope for scope in dm_required if scope not in tenant],
        "required_scope_count": len(required),
        "required_direct_match_count": len(required) - len(unmatched),
        "required_unmatched_scopes": unmatched,
        "required_scopes_only_enabled_for_user": [scope for scope in unmatched if scope in user],
        "comparison_note": "Exact tenant scope names only; alternative broader or split scopes need per-API review.",
        "delivery_verified": False,
        "user_open_id_ownership_verified": False,
    }


def add_version_events(report, payload, expected_app_id, online_version_id):
    """Only the current online version's event_infos can decide event presence.

    Missing metadata, request failures and localized display names remain unknown,
    not false. Callback lists never establish whether an event was subscribed.
    """
    report = dict(report)
    report["event_subscription_verification"] = "unverified"
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("identity") != "bot":
        return report
    version = (payload.get("data") or {}).get("app_version")
    if (not isinstance(version, dict) or version.get("app_id") != expected_app_id
            or version.get("version_id") != online_version_id):
        return report
    infos = version.get("event_infos")
    if not isinstance(infos, list) or not all(
            isinstance(item, dict) and isinstance(item.get("event_type"), str)
            and bool(item["event_type"].strip()) for item in infos):
        return report
    events = sorted({item["event_type"] for item in infos})
    report.update(
        online_version=version.get("version"),
        subscribed_events=events,
        message_receive_event_subscribed=MESSAGE_EVENT in events,
        event_subscription_verification="verified_current_online_version",
        event_subscription_source="GET /open-apis/application/v6/applications/{app_id}/app_versions/{online_version_id}: event_infos",
    )
    return report


def check(root=ROOT):
    config_path = root / "router/config.py"
    if configuration_gaps(config_path):
        raise CheckError("local_bridge_configuration_incomplete")
    values = literal_settings(config_path)
    cli = values.get("LARK_CLI")
    if not isinstance(cli, str) or not cli:
        raise CheckError("lark_cli_path_missing")
    env = {key: value for key, value in os.environ.items() if not key.startswith(("LARK", "FEISHU"))}
    env.update(LARKSUITE_CLI_CONFIG_DIR=values["LARK_CONFIG_DIR"],
               LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    def get(path):
        result = subprocess.run([
            cli, "--profile", values["LARK_PROFILE"], "api", "GET", path,
            "--as", "bot", "--params", '{"lang":"zh_cn"}', "--json",
        ], env=env, capture_output=True, text=True, timeout=35)
        if result.returncode:
            raise CheckError("application_info_request_failed_exit_" + str(result.returncode))
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise CheckError("application_info_response_not_json")
    app_path = "/open-apis/application/v6/applications/" + values["APP_ID"]
    payload = get(app_path)
    full = json.loads((root / "docs/lark-permissions-full.json").read_text())["scopes"]["tenant"]
    dm = json.loads((root / "docs/lark-permissions-dm.json").read_text())["scopes"]["tenant"]
    report = summarize(payload, values["APP_ID"], full, dm)
    version_id = payload["data"]["app"].get("online_version_id")
    if not isinstance(version_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", version_id):
        report["event_subscription_verification"] = "online_version_unavailable"
        return report
    try:
        version_payload = get(app_path + "/app_versions/" + version_id)
    except (CheckError, OSError, subprocess.TimeoutExpired):
        report["event_subscription_verification"] = "version_request_failed_unknown"
        return report
    return add_version_events(report, version_payload, values["APP_ID"], version_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="optional path for selected non-secret report fields")
    args = parser.parse_args()
    try:
        report = check()
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(text)
        print(text, end="")
        return 0
    except (CheckError, OSError, subprocess.TimeoutExpired) as exc:
        error = str(exc) if isinstance(exc, CheckError) else type(exc).__name__
        print(json.dumps({"ok": False, "error": error}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
