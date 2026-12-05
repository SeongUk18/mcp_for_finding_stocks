"""
국장 픽 규칙 파일 읽기. 파일은 stock-reports 저장소(rules/kr-active.json)에 있고 주간 리뷰가 고친다.
파일을 못 읽으면 기본값(dip·buyback 켜짐, 발견 규칙 없음)으로 돌고 그 사실을 load_error로 남긴다.
"""
from __future__ import annotations

import json
import os
from typing import Any

RULES_PATH = os.environ.get("PICKBOT_RULES") or os.path.join(
    os.path.expanduser("~"), "Desktop", "stock-reports", "rules", "kr-active.json")
RESEARCH_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                           ".research-venv", "Scripts", "python.exe")
DAILY_SIGNALS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                             "research", "daily_signals.py")

DEFAULT: dict[str, Any] = {
    "builtin": {"dip": {"enabled": True}, "buyback": {"enabled": True, "max_c_ma20": -2.6, "max_hold_days": 3}},
    "rules": [],
}


def load() -> dict[str, Any]:
    try:
        with open(RULES_PATH, encoding="utf-8") as fp:
            data = json.load(fp)
        data.setdefault("builtin", {})
        data.setdefault("rules", [])
        return data
    except (OSError, ValueError) as e:
        return {**DEFAULT, "load_error": f"{type(e).__name__}: {e}"}


def builtin(name: str) -> dict[str, Any]:
    spec = load()["builtin"].get(name) or {}
    return {**DEFAULT["builtin"].get(name, {}), **spec}
