"""Recognise the kinds of moments that make short clips stop the scroll.

This is a transparent, word-pattern layer on top of the transcript. It names
the strongest hook a candidate contains and gives it a 0-1 strength. The local
highlight scorer uses that as one part of its score; the optional AI picker
receives the same labels as context.

Primary hooks (rewarded most):
  reaction    screaming, uncontrollable laughing, stunned silence
  conflict    an argument, callout, roast or pushback
  hot_take    a bold claim or hot take viewers want tested
  stakes      a clear bet with a consequence ("if I lose, I delete the save")
  karma       a brag followed by an immediate fail
  unexpected  a sudden twist, glitch, interruption or someone entering

Also strong:
  skill       a clutch play or near-impossible win
  fail        a quick, obvious fail
  wholesome   a big donation, genuine thank-you or honest story
  story       a storytime opener ("So I almost got kicked off the plane...")
  chat        chat calls something, baits the streamer, or turns out right
  collab      two personalities with chemistry or tension

Honesty: these are guesses from words and audio signals, not real viewer data.
English word lists only; other languages rely on the audio signals.
"""
import re

REACTION = re.compile(
    r"\b(?:screaming|screamed|screams|laughing|laughed|laughs|crying|cried|"
    r"oh my god|oh my gosh|no way|what the|holy (?:shit|crap|moly)|"
    r"are you serious|shut up|unbelievable|insane|crazy|"
    r"i can'?t believe|what (?:just )?happened)\b", re.I)

CONFLICT = re.compile(
    r"\b(?:shut up|you'?re wrong|you are wrong|don'?t talk|stop talking|"
    r"fight me|roast(?:ed|ing)?|call(?:ed|ing)? (?:him|her|them|you) out|"
    r"beef|drama|argu(?:e|ed|ing|ment)|disrespect(?:ed|ing)?|"
    r"say it to my face|you suck|trash|washed|carried|"
    r"that'?s not true|liar|you lied)\b", re.I)

HOT_TAKE = re.compile(
    r"\b(?:(?:worst|best) .{0,40}(?:ever|of all time|this year)|"
    r"hot take|unpopular opinion|overrated|underrated|"
    r"nobody (?:talks about|does|knows|cares)|everyone is wrong|"
    r"change my mind|the truth is|here'?s why|here is why|"
    r"this is the (?:worst|best)|never (?:do|trust|buy|play|use))\b", re.I)

STAKES = re.compile(
    r"\b(?:if (?:i|we|you) .{0,70}?\b(?:lose|lost|fail|die|quit|delete|"
    r"give away|ban|end the stream|shave|eat|pay|donate|uninstall|break)\b|"
    r"last chance|all or nothing|one shot|for everything|"
    r"double or nothing|high stakes|bet (?:you|it all))\b", re.I)

BRAG = re.compile(
    r"\b(?:easy|too easy|i'?m the best|i am the best|watch this|"
    r"i got this|no way i (?:lose|miss)|i never lose|i'?m him|"
    r"guaranteed|this is free|free win|can'?t lose|skill issue)\b", re.I)

FAIL = re.compile(
    r"\b(?:fail(?:ed|ing)?|messed up|i died|i lost|oops|my bad|"
    r"dropped it|fell|ruined|broke it|rip|that'?s a fail)\b", re.I)

UNEXPECTED = re.compile(
    r"\b(?:wait|hold on|what was that|who'?s there|where did|how did|"
    r"suddenly|all of a sudden|did you see that|what happened|"
    r"what the|oh no|huh|excuse me)\b", re.I)

SKILL = re.compile(
    r"\b(?:clutch|let'?s go|no way|insane|1v\d|ace|perfect|record|"
    r"won|win|carry|outplayed|nice shot|goated|cracked|nailed it|"
    r"impossible|unreal)\b", re.I)

WHOLESOME = re.compile(
    r"\b(?:thank you|thanks|donation|donated|donating|love you|"
    r"appreciate|proud of you|congratulations|happy for you|"
    r"you'?re the best|means a lot|genuine|vulnerable)\b", re.I)

STORY_START = re.compile(
    r"^\s*(?:so|okay|ok|alright|well)?[, ]*(?:"
    r"one time|story time|true story|long story short|this one time|"
    r"i almost|i once|back when|so i (?:was|had|went|met|tried)|"
    r"so basically)\b", re.I)

CHAT = re.compile(
    r"\b(?:chat|in the chat|you guys|comments?|someone in chat|"
    r"donation message|mods?|the chat said|chat is saying|typing)\b", re.I)

COLLAB = re.compile(
    r"\b(?:my friend|my brother|my sister|my teammate|with my|duo|"
    r"squad|co-?host|collab|he'?s (?:so|such)|she'?s (?:so|such))\b", re.I)

LABELS = {
    "reaction": "Big reaction",
    "conflict": "Conflict",
    "hot_take": "Bold claim / hot take",
    "stakes": "High stakes",
    "karma": "Instant karma",
    "unexpected": "The unexpected",
    "skill": "Skill moment",
    "fail": "Fail",
    "wholesome": "Vulnerable / wholesome",
    "story": "Storytime opener",
    "chat": "Chat interaction",
    "collab": "Collab chemistry",
}

WHY = {
    "reaction": "a big live reaction",
    "conflict": "an argument or callout",
    "hot_take": "a bold claim viewers want tested",
    "stakes": "a clear bet with a consequence",
    "karma": "a brag followed by an immediate fail",
    "unexpected": "a sudden twist or interruption",
    "skill": "a clutch or near-impossible play",
    "fail": "a quick, understandable fail",
    "wholesome": "a genuine, vulnerable moment",
    "story": "a storytime opener",
    "chat": "chat baiting or calling it",
    "collab": "two personalities playing off each other",
}

PRIMARY = {"reaction", "conflict", "hot_take", "stakes", "karma", "unexpected"}


def _empty():
    return {"hook_type": "", "hook_code": "", "hook_score": 0.0, "hook_tags": [], "hook_why": ""}


def _why(kind, found):
    base = WHY.get(kind, "a strong hook")
    words = ", ".join(sorted(found)[:3])
    return f"{base} ({words})" if words else base


def _signals_only(reaction, energy):
    """Fallback for non-English speech: use audio signals only."""
    if reaction >= 0.6:
        return {"hook_type": LABELS["reaction"], "hook_code": "reaction",
                "hook_score": round(min(1.0, 0.45 + 0.4 * reaction), 3),
                "hook_tags": [LABELS["reaction"]],
                "hook_why": "loud reaction or laughter in the audio"}
    if energy >= 0.65:
        return {"hook_type": LABELS["unexpected"], "hook_code": "unexpected",
                "hook_score": round(min(1.0, 0.35 + 0.3 * energy), 3),
                "hook_tags": [LABELS["unexpected"]],
                "hook_why": "a sudden rise in audio energy"}
    return _empty()


def classify(text, first_sentence="", signals=None, english=True):
    """Return the strongest hook type, a 0-1 strength, tags and a short reason.

    ``signals`` may contain reaction, energy, applause, laughter and silence
    values from the audio analyser (0-1).
    """
    text = " ".join(str(text or "").split())
    first_sentence = " ".join(str(first_sentence or "").split())
    signals = signals or {}
    reaction = float(signals.get("reaction") or 0.0)
    energy = float(signals.get("energy") or 0.0)
    applause = float(signals.get("applause") or 0.0)
    laughter = float(signals.get("laughter") or 0.0)
    audio_support = max(reaction, applause, laughter * 0.9, energy)

    if not english:
        return _signals_only(reaction, energy)

    scores, terms = {}, {}

    def hit(kind, pattern, base, bonus=0.0):
        found = sorted({m.group(0).lower() for m in pattern.finditer(text)})
        if not found:
            return
        value = min(1.0, base + 0.08 * (len(found) - 1) + bonus)
        scores[kind] = max(scores.get(kind, 0.0), value)
        terms.setdefault(kind, set()).update(found)

    # A reaction word alone is not enough: the audio must agree (energy peak,
    # laughter or applause). Otherwise the moment gets no reaction tag at all.
    if audio_support >= 0.45:
        hit("reaction", REACTION, 0.55, 0.25 * reaction + (0.08 if "!" in text else 0.0))
    hit("conflict", CONFLICT, 0.60, 0.10 if text.lower().count("you") >= 2 else 0.0)
    hit("hot_take", HOT_TAKE, 0.55, 0.12 if HOT_TAKE.search(first_sentence) else 0.0)
    hit("stakes", STAKES, 0.62)
    hit("unexpected", UNEXPECTED, 0.42, 0.22 if reaction >= 0.6 else 0.0)
    hit("skill", SKILL, 0.48, 0.20 if reaction >= 0.5 else 0.0)
    hit("fail", FAIL, 0.48, 0.18 if (reaction >= 0.45 or energy >= 0.6) else 0.0)
    hit("wholesome", WHOLESOME, 0.50)
    hit("chat", CHAT, 0.45)
    hit("collab", COLLAB, 0.40)

    if STORY_START.search(first_sentence):
        scores["story"] = max(scores.get("story", 0.0), 0.52)
        terms.setdefault("story", set()).add("story opener")

    # Instant karma needs a brag and then a fail/reaction later in the clip.
    brag = [m.group(0).lower() for m in BRAG.finditer(text)]
    fail = [m.group(0).lower() for m in FAIL.finditer(text)]
    if brag and (fail or reaction >= 0.6 or energy >= 0.72):
        value = 0.72 + (0.12 if fail else 0.0) + (0.08 if reaction >= 0.6 else 0.0)
        scores["karma"] = min(1.0, value)
        terms.setdefault("karma", set()).update(brag[:3] + fail[:2])

    if not scores:
        return _empty()

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    top_type, top_score = ranked[0]
    strong = [k for k, v in ranked if v >= 0.45]
    combined = min(1.0, top_score + 0.07 * (len(strong) - 1))
    return {
        "hook_type": LABELS[top_type],
        "hook_code": top_type,
        "hook_score": round(combined, 3),
        "hook_tags": [LABELS[k] for k in strong],
        "hook_why": _why(top_type, terms.get(top_type, set())),
    }
