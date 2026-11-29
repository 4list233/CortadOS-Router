# FAKE SessionStart hook (tests/test_stack.py): prints the bundle's brief, as the Stack's inject_brief.py does.
import json
import os

print(json.load(open(os.environ["CSTACK_BUNDLE_FILE"]))["brief"])
