"""Body actions the speech model starts itself.

JEV still picks a face and a small gesture from what she is saying. This list is
only for an action the user asked for. One tool, a closed set, each name played
as a clip the avatar already has.
"""

from __future__ import annotations

PERFORM_TOOL = "perform"

# Spoken action id -> clip in the motion pack.
ACTIONS: dict[str, str] = {
    "dance": "dance",
    "wave": "wave",
    "bow": "bow",
    "clap": "clap",
    "shrug": "shrug",
    "think": "think",
    "cheer": "excited_bounce",
    "pose": "fidget_hips",
    "laugh": "laugh",
}

_ALIASES = {
    "dancing": "dance",
    "跳舞": "dance",
    "跳个舞": "dance",
    "舞蹈": "dance",
    "挥手": "wave",
    "招手": "wave",
    "鞠躬": "bow",
    "鞠躬一下": "bow",
    "鼓掌": "clap",
    "拍手": "clap",
    "耸肩": "shrug",
    "思考": "think",
    "想一想": "think",
    "欢呼": "cheer",
    "摆pose": "pose",
    "摆个pose": "pose",
    "摆姿势": "pose",
    "姿势": "pose",
    "笑一个": "laugh",
    "大笑": "laugh",
}


def resolve_action(raw: str) -> str | None:
    """The closed action id, or None when nothing in the set matches."""
    text = (raw or "").strip()
    key = text.lower().replace(" ", "")
    if key in ACTIONS:
        return key
    alias = _ALIASES.get(key) or _ALIASES.get(text)
    if alias in ACTIONS:
        return alias
    return None


def clip_for(action: str) -> str | None:
    name = resolve_action(action)
    return ACTIONS.get(name) if name else None
