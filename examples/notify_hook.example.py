#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""notify_hook.example.py -- stub for --notify-cmd / -NotifyCommand.

Both merge_worktree_back.py (``--notify-cmd`` / ``CC_OPS_NOTIFY_CMD``) and
session_resume_watch.ps1 (``-NotifyCommand``) invoke an external command,
best-effort, shaped like:

    <your-command> "<message>"

This stub just prints whatever message it receives. Copy it and replace the
body with whatever you actually want to happen -- post to a chat webhook,
send an email through your provider's API, hit a push-notification service,
write to a monitoring/alerting system, and so on. It makes no network calls
on its own, so it works out of the box with zero configuration and zero
external dependencies.

Usage:
    python notify_hook.example.py "merge conflict on claude/my-session"
"""
import sys


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: notify_hook.example.py <message>", file=sys.stderr)
        return 1
    message = sys.argv[1]
    print(f"[notify] {message}")

    # --- Replace the block below with your real notification logic ---
    #
    # Example (commented out): POST to a generic webhook.
    #
    # import json
    # import urllib.request
    # payload = json.dumps({"text": message}).encode("utf-8")
    # req = urllib.request.Request(
    #     "https://example.com/your-webhook-url",
    #     data=payload,
    #     headers={"Content-Type": "application/json"},
    # )
    # urllib.request.urlopen(req, timeout=10)
    #
    # Example (commented out): send an email through your provider's SDK.
    #
    # from your_email_sdk import send_email
    # send_email(to="you@example.com", subject="cc-worktree-ops alert", body=message)

    return 0


if __name__ == "__main__":
    sys.exit(main())
