"""Install the 1129 guide contact rule in each isolated evaluator before loading its entry point."""

import json
import runpy
import sys
from pathlib import Path


def main() -> None:
    from . import feedback, guide

    sys.argv = sys.argv[1:]
    output = Path(sys.argv[sys.argv.index("--out_json") + 1])
    guide.install()
    feedback.install()
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
    data = json.loads(output.read_text(encoding="utf-8"))
    data.update(guide_rule=guide.RULE, guide_summary=guide.summary())
    output.write_text(json.dumps(data, allow_nan=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
