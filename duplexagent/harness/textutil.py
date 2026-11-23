"""Small text helpers shared by modules (protected; not an edit surface)."""

from __future__ import annotations

import ast
import json
import re
import unicodedata
from typing import Any

_ASCII_MAP = {
    "\u2014": "-",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2026": "...",
    "\u00b0": " degrees",
    "\u00d7": "x",
    "\u2192": "->",
    "\u2022": "-",
}


def to_ascii(text: str) -> str:
    for k, v in _ASCII_MAP.items():
        text = text.replace(k, v)
    text = unicodedata.normalize("NFKD", text)
    return text.encode("ascii", "ignore").decode("ascii")


def parse_arguments(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Best-effort parse of tool arguments. Returns (dict, repairs)."""
    repairs: list[str] = []
    if raw is None or raw == "":
        return {}, ["empty_arguments"]
    if isinstance(raw, dict):
        return dict(raw), []
    text = str(raw).strip()
    if not text:
        return {}, ["empty_arguments"]
    for loader, tag in ((json.loads, "json"), (ast.literal_eval, "literal_eval")):
        try:
            obj = loader(text)
        except Exception:
            continue
        if isinstance(obj, dict):
            if tag != "json":
                repairs.append(tag)
            return obj, repairs
    # try to close a truncated JSON object
    if text.startswith("{") and not text.endswith("}"):
        for suffix in ('"}', "}", '"]}', "]}"):
            try:
                obj = json.loads(text + suffix)
                if isinstance(obj, dict):
                    repairs.append("closed_truncated_json")
                    return obj, repairs
            except Exception:
                continue
    return {"objective": text}, ["unparsed_as_objective"]


_MARKER_RE_CACHE: dict[tuple[str, str], re.Pattern[str]] = {}


def extract_markers(text: str, open_tag: str, close_tag: str) -> list[str]:
    key = (open_tag, close_tag)
    pat = _MARKER_RE_CACHE.get(key)
    if pat is None:
        pat = re.compile(re.escape(open_tag) + r"(.*?)" + re.escape(close_tag), re.S)
        _MARKER_RE_CACHE[key] = pat
    return [m.strip() for m in pat.findall(text)]


def strip_markers(text: str, open_tag: str, close_tag: str) -> str:
    key = (open_tag, close_tag)
    pat = _MARKER_RE_CACHE.get(key) or re.compile(re.escape(open_tag) + r"(.*?)" + re.escape(close_tag), re.S)
    return pat.sub("", text).strip()


def truncate_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text
    return " ".join(words[:max_words]).rstrip(",;:") + "."


_WS = re.compile(r"\s+")


def norm_space(text: str) -> str:
    return _WS.sub(" ", text).strip()
