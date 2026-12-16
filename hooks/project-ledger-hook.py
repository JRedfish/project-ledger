#!/usr/bin/env python3
"""Hermes post_llm_call shell hook 的薄包装。

Hermes 通过 stdin 传 JSON；本脚本只把 session_id 交给 `ledger.cli hook --detach`，
读完立刻返回 `{}`，摘要和归类在后台子进程里跑，避免拖慢当前对话。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(
    os.environ.get("PROJECT_LEDGER_ROOT")
    or Path(__file__).resolve().parents[1]
)
sys.path.insert(0, str(ROOT))

from ledger.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(["hook", "--detach"]))
