#!/usr/bin/env python3
"""Run on the server: print {"app": [module names]} for every app inside a bench image.

Usage: image_modules.py <docker image>. Nothing is started or changed; the container is removed at once.
"""

import re
import subprocess
import sys

PROGRAM = r"""
import glob, json, os
ROOT = "/home/frappe/frappe-bench/apps"
result = {}
for modules_txt in sorted(glob.glob(os.path.join(ROOT, "*", "*", "modules.txt"))):
    package_dir = os.path.dirname(modules_txt)
    if not os.path.exists(os.path.join(package_dir, "hooks.py")):
        continue
    with open(modules_txt, encoding="utf-8", errors="replace") as fh:
        result[os.path.basename(package_dir)] = [l.strip() for l in fh if l.strip()]
print("THINKNXG_MODULES " + json.dumps(result))
"""


def main() -> int:
	image = sys.argv[1] if len(sys.argv) > 1 else ""
	if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,300}", image):
		print("THINKNXG_MODULES {}")
		return 0
	run = subprocess.run(
		["docker", "run", "--rm", "--pull", "never", "--entrypoint", "python3", image, "-c", PROGRAM],
		capture_output=True,
		text=True,
		timeout=240,
	)
	lines = [x for x in run.stdout.splitlines() if x.startswith("THINKNXG_MODULES ")]
	print(lines[-1] if run.returncode == 0 and lines else "THINKNXG_MODULES {}")
	return 0


if __name__ == "__main__":
	sys.exit(main())
