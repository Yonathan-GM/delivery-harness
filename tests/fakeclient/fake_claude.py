"""A stand-in for `claude -p` in tests: copies the reference Brindle Bowl product
into the working directory (or a broken one with FAKE_CLAUDE_MODE=broken) and
prints a result in claude's JSON shape."""
import json
import os
import shutil
import sys
from pathlib import Path

SRC = Path(__file__).parent / "product"
mode = os.environ.get("FAKE_CLAUDE_MODE", "good")
cwd = Path.cwd()
if mode == "nothing":   # like the rehearsal: denied, wrote nothing
    print(json.dumps({"type": "result", "is_error": False, "num_turns": 3,
                      "result": "I couldn't read BUILD.md.", "total_cost_usd": 0.01,
                      "permission_denials": [{"tool_name": "Read"}], "modelUsage": {}}))
    sys.exit(0)
shutil.copytree(SRC / "product", cwd / "product", dirs_exist_ok=True)
if mode == "broken":   # refunds everything in full, whatever the day
    p = cwd / "product" / "policy.py"
    p.write_text(p.read_text().replace('day <= cfg["full_refund_days"]', "True"))
(cwd / "tests").mkdir(exist_ok=True)
(cwd / "tests" / "test_policy.py").write_text("def test_ok():\n    assert True\n")
print(json.dumps({"type": "result", "is_error": False, "num_turns": 7, "result": "built",
                  "total_cost_usd": 0.42, "argv_has_prompt": "-p" in sys.argv,
                  "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 1000, "outputTokens": 500,
                                                       "cacheReadInputTokens": 0,
                                                       "cacheCreationInputTokens": 0,
                                                       "costBasis": "list"}}}))
