"""Run Python regular-expression matching outside the Tk interpreter."""

import json
import subprocess
import sys

# Input is private to the local worker's stdin. Never include values in argv or diagnostics.
_MATCH = """
import json
import re
import sys

pattern, values = json.load(sys.stdin)
matches = re.compile(pattern).search
json.dump([i for i, value in enumerate(values) if matches(value)], sys.stdout)
"""


def match_indices(pattern, values):
    """Return positions matching pattern. Discard the whole result on timeout or failure."""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", _MATCH],
            input=json.dumps([pattern, values]).encode("ascii"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("正規表現の照合を中止しました．検索する範囲または条件を絞ってください．") from exc
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise ValueError("正規表現を照合できませんでした．式を確認してください．") from exc
