"""Face, clip, and reaction for the floating companion.

The talking model stays on the audio path. JEV picks from a closed list, and
only when a pacer allows it. The session drops an answer that lost a barge-in
or belongs to an older line. Mouth shape, idle fidgets, and the interrupt
flinch are not asked here.

The list matches open-annie's expressive choices. A dance or a pose the user
asked for is not chosen here; the speech model starts those with the perform tool.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from duplexagent.decision import ask, failure_reason

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")

FACE_MIN = 0.60
CLIP_PARTIAL_MIN = 0.80
CLIP_FINAL_MIN = 0.60
REACTION_MIN = 0.75
REACTION_GAP_S = 20.0
SPEAK_GAP_S = 0.45
SPEAK_MAX = 4
LISTEN_GAP_S = 0.90
MIN_WEIGHT = 16
MIN_NEW = 8
LISTEN_MIN_WEIGHT = 8

FACES = {
    "neutral": "no particular feeling; calm attention",
    "happy": "warm pleasure, friendly greeting, liking what was said",
    "joyful": "big delight, celebration, great news",
    "amused": "finding something funny or cheeky; laughing at a joke",
    "relieved": "a worry just went away; things turned out fine",
    "proud": "pleased with an achievement, confident self-presentation",
    "tender": "affection, gentle care, comforting someone",
    "playful": "teasing, mischief, light banter, joking refusal",
    "sad": "own sadness, loss, disappointment",
    "concerned": "worry for the other person; hearing about their trouble",
    "hurt": "feelings hurt by something said to her",
    "angry": "real anger at an insult or injustice",
    "annoyed": "mild irritation, exasperation, sulking",
    "skeptical": "doubt, suspicion that a claim is wrong",
    "surprised": "sudden unexpected news or being interrupted",
    "shocked": "stunned by alarming news",
    "afraid": "fear, feeling threatened or scared",
    "curious": "interest in a question, wanting to know more",
    "thinking": "working something out, explaining how something works",
    "embarrassed": "bashful, flattered, caught out, or apologizing for being unable to help",
    "sleepy": "tired, drowsy, winding down",
    "bored": "uninterested, waiting",
}
CLIPS = {
    "none": "no clip fits, or she isn't acting",
    "wave": "greeting hello or goodbye with a raised hand",
    "excited_bounce": "hyped, can't contain excitement, 'yes!'",
    "clap": "applause, great news, celebrating what someone said",
    "sad_slump": "deflated by bad news, grief, feeling low",
    "shrug": "not knowing, 'who knows', playful 'oh well'",
    "think": "pondering, working out an answer, explaining how something works",
    "laugh": "laughing out loud at something funny",
    "surprised_recoil": "startled, taken aback, interrupted",
    "bow": "polite bow, thank you, apology",
    "point_self": "talking about herself, 'me?'",
}
REACTIONS = {
    "agree": "nodding along, she agrees with or accepts what the other person said",
    "disagree": "shaking her head because she rejects the user's claim. An apology or being unable to help is not this",
    "empathize": "softening toward the other person because they are hurting",
    "celebrate": "sharing the other person's good news or joy",
    "recoil": "taken aback, startled, or cut off mid-sentence",
    "ponder": "considering a question before answering",
    "bashful": "flattered or embarrassed about herself",
    "scoff": "dismissing something as silly or unlikely",
    "none": "no distinct body-language reaction",
}
ENERGY = {
    "gentle": "soft, subdued, sad or tender",
    "moderate": "normal conversation",
    "high": "big, physical, excited",
}


def weight(text: str) -> int:
    """A CJK character counts 3, matching the open-annie pacer. Other characters count 1."""
    return sum(3 if _CJK.match(ch) else 1 for ch in text)


def _choice_question(instructions: str, criteria: dict[str, str]) -> dict[str, Any]:
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


def _builtin_questions(listen: bool) -> dict[str, Any]:
    """Listen and speak ask different things. The lines may be Chinese, English, or both."""
    if listen:
        return {
            "face": _choice_question(
                "Which face would she show while listening, reacting to the user's feeling right now? "
                "A greeting is happy. A question is curious, even if it starts with hello. "
                "Feeling better after being upset is relieved. "
                "Bad news about the user is concerned, not her own sadness. Not a mouth shape.",
                FACES,
            )
        }
    return {
        "face": _choice_question(
            "Which face fits the feeling of the words she is saying? "
            "A greeting is happy, even when the same sentence also asks what to talk about. "
            "Curious is for puzzling over the user's question, not for a friendly opener. "
            "An apology or being unable to help is tender or embarrassed, not thinking. "
            "Correcting a false claim can be skeptical.",
            FACES,
        ),
        "what": _choice_question(
            "Which one body clip is a gesture she is making as she says this? "
            "Prefer none for an ordinary sentence. "
            "Use wave when she greets, even if she then asks a question. "
            "Use think only when she is explaining how something works, "
            "not when she is apologizing or saying she cannot do something. "
            "Use bow for thanks or an apology. Do not pick a clip merely because she is refusing.",
            CLIPS,
        ),
        "reaction": _choice_question(
            "What reaction is she showing toward the user? Prefer none. "
            "disagree or scoff only when she rejects the user's claim. An apology or 'I cannot' is not disagree. "
            "empathize when the user is hurting. celebrate when sharing their good news.",
            REACTIONS,
        ),
        "energy": _choice_question(
            "How energetic is this sentence? gentle if she is apologizing, comforting, or being careful. "
            "high only if she is delighted or excited.",
            ENERGY,
        ),
    }


_CLOSED = {"face": FACES, "what": CLIPS, "reaction": REACTIONS, "energy": ENERGY}
_STAGE_FILE = Path(__file__).resolve().parents[1] / "genomes" / "qwen_realtime" / "stage" / "questions.json"


def _stage_file() -> Path:
    root = os.environ.get("DUPLEXAGENT_QDEMO_GENOME", "").strip()
    if root:
        return Path(root) / "stage" / "questions.json"
    return _STAGE_FILE


def questions(listen: bool) -> dict[str, Any]:
    """State questions JEV answers. The file is the editable surface; the closed sets stay in code."""
    try:
        loaded = json.loads(_stage_file().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _builtin_questions(listen)
    block = loaded.get("listen" if listen else "speak") if isinstance(loaded, dict) else None
    if not isinstance(block, dict):
        return _builtin_questions(listen)
    expected = ("face",) if listen else ("face", "what", "reaction", "energy")
    out: dict[str, Any] = {}
    for name in expected:
        spec = block.get(name)
        closed = _CLOSED[name]
        if not isinstance(spec, dict):
            return _builtin_questions(listen)
        instructions = str(spec.get("instructions") or "").strip()
        criteria = spec.get("criteria")
        if not instructions or not isinstance(criteria, dict):
            return _builtin_questions(listen)
        kept = {key: str(criteria[key]) for key in closed if str(criteria.get(key) or "").strip()}
        if set(kept) != set(closed):
            return _builtin_questions(listen)
        out[name] = _choice_question(instructions, kept)
    return out


def _read(ans: Any) -> tuple[str, float]:
    if not isinstance(ans, dict):
        return "", 0.0
    try:
        confidence = float(ans.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    return str(ans.get("choice") or ""), confidence


def cue_from(
    raw: dict | None,
    listen: bool,
    *,
    final: bool = False,
    partial_acted: bool = False,
    reaction_ok: bool = True,
    used_clips: set[str] | None = None,
) -> dict[str, Any]:
    """Fields that cleared their gate. Energy has no confidence gate."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    face, confidence = _read(raw.get("face"))
    if face in FACES and confidence >= FACE_MIN:
        out["face"] = face
        out["intensity"] = 0.8 if listen else 1.0
    if listen:
        return out
    energy, _confidence = _read(raw.get("energy"))
    if energy in ENERGY:
        out["energy"] = energy
    clip, confidence = _read(raw.get("what"))
    clip_min = CLIP_FINAL_MIN if final else CLIP_PARTIAL_MIN
    used = used_clips or set()
    if clip in CLIPS and clip != "none" and clip not in used and confidence >= clip_min and (final or not partial_acted):
        out["clip"] = clip
    reaction, confidence = _read(raw.get("reaction"))
    if final and reaction_ok and reaction in REACTIONS and reaction != "none" and confidence >= REACTION_MIN:
        out["reaction"] = reaction
    return out


def _ans(field: str, choice: str, confidence: float, kept: bool, reason: str) -> dict[str, Any]:
    return {"field": field, "choice": choice, "confidence": round(confidence, 3), "kept": kept, "reason": reason}


def _why_face(face: str, confidence: float) -> str:
    if not face:
        return "empty"
    if face not in FACES:
        return "unknown"
    if confidence < FACE_MIN:
        return "below_gate"
    return "dropped"


def _why_clip(clip: str, confidence: float, *, final: bool, partial_acted: bool, used: set[str]) -> str:
    if not clip or clip == "none":
        return "none"
    if clip not in CLIPS:
        return "unknown"
    clip_min = CLIP_FINAL_MIN if final else CLIP_PARTIAL_MIN
    if confidence < clip_min:
        return "below_gate"
    if clip in used:
        return "already_used"
    if not final and partial_acted:
        return "partial_already_acted"
    return "dropped"


def _why_reaction(reaction: str, confidence: float, *, final: bool, reaction_ok: bool) -> str:
    if not reaction or reaction == "none":
        return "none"
    if reaction not in REACTIONS:
        return "unknown"
    if not final:
        return "not_final"
    if not reaction_ok:
        return "reaction_gap"
    if confidence < REACTION_MIN:
        return "below_gate"
    return "dropped"


def explain(
    raw: dict | None,
    listen: bool,
    *,
    final: bool = False,
    partial_acted: bool = False,
    reaction_ok: bool = True,
    used_clips: set[str] | None = None,
    failure: str = "",
) -> dict[str, Any]:
    """What JEV answered, and which fields cleared the same gates as ``cue_from``.

    A field JEV named but the gate rejected is still listed, with the reason.
    """
    if not isinstance(raw, dict):
        return {"answers": [_ans("*", "", 0.0, False, failure or "no_answer")], "kept": {}}
    used = used_clips or set()
    kept = cue_from(raw, listen, final=final, partial_acted=partial_acted, reaction_ok=reaction_ok, used_clips=used)
    face, face_conf = _read(raw.get("face"))
    rows = [_ans("face", face, face_conf, "face" in kept, "kept" if "face" in kept else _why_face(face, face_conf))]
    if listen:
        return {"answers": rows, "kept": kept}
    energy, energy_conf = _read(raw.get("energy"))
    rows.append(_ans("energy", energy, energy_conf, "energy" in kept, "kept" if energy in ENERGY else ("empty" if not energy else "unknown")))
    clip, clip_conf = _read(raw.get("what"))
    rows.append(_ans("what", clip, clip_conf, "clip" in kept, "kept" if "clip" in kept else _why_clip(clip, clip_conf, final=final, partial_acted=partial_acted, used=used)))
    reaction, reaction_conf = _read(raw.get("reaction"))
    rows.append(_ans("reaction", reaction, reaction_conf, "reaction" in kept, "kept" if "reaction" in kept else _why_reaction(reaction, reaction_conf, final=final, reaction_ok=reaction_ok)))
    return {"answers": rows, "kept": kept}


def stage_summary(rows: list[dict[str, Any]], *, drop: str, sent: bool) -> str:
    """One line for the trace panel. Quiet 'none' answers are left out."""
    bits: list[str] = []
    for row in rows:
        choice = str(row.get("choice") or "")
        reason = str(row.get("reason") or "")
        if row.get("kept"):
            bits.append(f"{row.get('field')}={choice}")
        elif reason in {"none", "empty"}:
            continue
        else:
            bits.append(f"{row.get('field')}:{choice or '-'} {reason} {row.get('confidence')}")
    head = drop or ("sent" if sent else "gated")
    return (head + " " + " ".join(bits)).strip()[:300]


def ask_jev(state: str, listen: bool) -> tuple[dict | None, str]:
    """Jev's raw answers, and why there are none. The failure is read on this thread."""
    raw = ask(state, questions(listen))
    if isinstance(raw, dict):
        return raw, ""
    return None, failure_reason() or "no_answer"


class StagePacer:
    """Decides when a cue is worth asking. It does not call the network."""

    def __init__(self) -> None:
        self.speak_turn = 0
        self.speaking = False
        self.asks = 0
        self.last_ask = 0.0
        self.asked_weight = 0
        self.agent = ""
        self.user = ""
        self.turns: list[str] = []
        self.listen_for = ""
        self.seq = 0
        self.in_flight = False
        self.partial_acted = False
        self.used_clips: set[str] = set()
        self.last_reaction = -1e9

    def observe(self, ev: dict[str, Any], now: float) -> dict[str, Any] | None:
        if ev.get("type") != "trace" or ev.get("stream") != "frontend":
            return None
        kind = ev.get("kind")
        text = str(ev.get("text") or "").strip()
        if kind == "agent_speech_started":
            self.speak_turn += 1
            self.speaking = True
            self.asks = 0
            self.asked_weight = 0
            self.agent = ""
            self.partial_acted = False
            self.used_clips = set()
            return None
        if kind == "agent_speech_stopped":
            self.speaking = False
            return None
        if kind == "agent_transcript" and text:
            self.agent = text
            spec = self._speak(now, bool(ev.get("final"))) if self.speaking else None
            if ev.get("final"):
                self._remember("Assistant", text)
            return spec
        if kind == "user_transcript" and text:
            self.user = text
            spec = self._listen(now, True) if ev.get("final") and not self.speaking else None
            if ev.get("final"):
                self._remember("User", text)
            return spec
        if kind == "user_speech_stopped" and self.user and not self.speaking:
            spec = self._listen(now, True)
            self._remember("User", self.user)
            return spec
        return None

    def _line(self, role: str, text: str) -> str:
        return f"{role}: {text.strip()[:120]}"

    def _remember(self, role: str, text: str) -> None:
        line = self._line(role, text)
        if not text.strip() or (self.turns and self.turns[-1] == line):
            return
        self.turns.append(line)
        del self.turns[:-4]

    def note_applied(self, cue: dict[str, Any], final: bool, now: float) -> None:
        clip = cue.get("clip")
        if isinstance(clip, str) and clip:
            self.used_clips.add(clip)
            if not final:
                self.partial_acted = True
        if cue.get("reaction"):
            self.last_reaction = now

    def _emit(self, kind: str, listen: bool, now: float, final: bool) -> dict[str, Any]:
        self.seq += 1
        self.in_flight = True
        self.last_ask = now
        user = self.user[-400:]
        agent = self.agent[-600:]
        prior = list(self.turns)
        # The current user line is already stored once she starts answering. Quote it once.
        if not listen and prior and prior[-1] == self._line("User", self.user):
            prior = prior[:-1]
        state = ""
        if prior:
            state += "Recent turns:\n" + "\n".join(prior) + "\n"
        if listen:
            state += f'She is listening. The user is saying right now: "{user}"'
        else:
            state += f'She is speaking.\nThe user said: "{user}"\nShe has said so far: "{agent}"'
        return {"kind": kind, "listen": listen, "turn": self.speak_turn, "seq": self.seq, "final": final, "state": state}

    def _speak(self, now: float, final: bool) -> dict[str, Any] | None:
        if self.in_flight or self.asks >= SPEAK_MAX:
            return None
        if self.last_ask and now - self.last_ask < SPEAK_GAP_S:
            return None
        have = weight(self.agent)
        if have < MIN_WEIGHT or have - self.asked_weight < MIN_NEW:
            return None
        self.asks += 1
        self.asked_weight = have
        return self._emit("speak", False, now, final)

    def _listen(self, now: float, final: bool) -> dict[str, Any] | None:
        if self.in_flight:
            return None
        if self.last_ask and now - self.last_ask < LISTEN_GAP_S:
            return None
        if not self.user or self.user == self.listen_for or weight(self.user) < LISTEN_MIN_WEIGHT:
            return None
        self.listen_for = self.user
        return self._emit("listen", True, now, final)
