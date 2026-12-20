"""T32d / ADR 027 decision 6: code outside the adapters and config asks the network.

A literal ``"youtube"``/``"tiktok"`` comparison misses extra accounts such as
``youtube-plitkivtsi``. The few left on purpose name Volodymyr's own account.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "postpilot"
LITERAL = re.compile(
    r"""(==|!=)\s*["'](youtube|tiktok)["']"""
    r"""|["'](youtube|tiktok)["']\s+(not\s+)?in\s"""
)
# Files that define the networks, accounts or a single adapter.
EXEMPT_FILES = {"core/networks.py", "projects.py"}
EXEMPT_DIRS = ("channels/", "tokens/", "video/")
# Comparisons that mean Volodymyr's own account, not the network (ADR 027 decision 1).
OWN_ACCOUNT = {
    ("sources/project_release.py", 'item.kind == "reel" and "tiktok" in targets'),
    ("sources/project_release.py", 'if channel == "youtube"'),
    ("notify/pending.py", 'and "tiktok" in targets'),
    ("jobs/tasks.py", 'if label == "tiktok" else'),
    ("jobs/tasks.py", 'if account.name != "youtube" and is_paused'),
    ("jobs/tasks.py", 'if provider == "tiktok" and status == "missing"'),
}


def test_no_literal_channel_check_outside_adapters_and_config():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in EXEMPT_FILES or rel.startswith(EXEMPT_DIRS):
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            # network_of(...) / account.network checks and comments are the right form.
            if "network" in line or line.lstrip().startswith("#"):
                continue
            if LITERAL.search(line) and not any(
                rel == file and snippet in line for file, snippet in OWN_ACCOUNT
            ):
                found.append(f"{rel}:{number}: {line.strip()}")
    assert found == []
