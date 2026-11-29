# FAKE PreToolUse hook (tests/test_stack.py): a push to main is refused (exit 2) in enforce mode; in log mode
# (CSTACK_MODE=log, the Stack's one-week trial) it is allowed and a would-block line goes to the state dir.
import json
import os
import sys

event = json.load(sys.stdin)
cmd = (event.get("tool_input") or {}).get("command") or ""
if event.get("tool_name") == "Bash" and "git push" in cmd and ":main" in cmd:
    if os.environ.get("CSTACK_MODE") == "log":
        with open(os.path.join(os.environ["CSTACK_STATE_DIR"], "would-block.jsonl"), "a") as f:
            f.write(json.dumps({"hook": "deny-push", "command": cmd}) + "\n")
        sys.exit(0)
    print("[cstack] BLOCKED: push to main (fake)", file=sys.stderr)
    sys.exit(2)
sys.exit(0)
