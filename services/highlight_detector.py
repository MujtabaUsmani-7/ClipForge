"""The highlight detection engine.

HOW IT WORKS (transparent scoring):
  1. Build candidate clips that START and END on sentence boundaries (never mid-sentence).
  2. Score every candidate 0-100 from five parts:
        speech        30%  interesting content: strong words, numbers, speech density
        opening       14%  how strong the first sentence is
        moment        16%  recognised moment type (reaction, conflict, hot take,
                           stakes, instant karma, the unexpected, skill, fail,
                           wholesome, storytime, chat, collab)
        audio         22%  loudness peaks relative to the surrounding audio + laughter/applause
        completeness  18%  ends a thought, has context, little silence
     (If a signal is unavailable its weight is shared among the others.)
  3. Pick the best candidates, rejecting overlaps, repeated text and clips that sit
     too close to a stronger pick (the spread rule below).

Frame-difference "visual activity" is deliberately NOT scored: camera movement made it
unreliable. A reaction tag is only shown when the audio signals agree (energy peak,
laughter or applause). Scores are "AI Estimated Highlight" values and are NOT real
viewer statistics.
"""
import re

import numpy as np

import config
from services.hooks import classify as classify_hook

GRID = config.ANALYSIS_GRID_SECONDS
LABEL = "AI Estimated Highlight"

WEIGHTS_SPEECH = {"speech": 0.30, "opening": 0.14, "moment": 0.16, "audio": 0.22,
                  "completeness": 0.18}
WEIGHTS_NO_SPEECH = {"audio": 0.55, "completeness": 0.45}
LEAD_IN = 0.30          # seconds of air before the first full sentence
TAIL = 0.30             # seconds after the last word, kept clean
MIN_CLIP_GAP = 60.0     # prefer picks at least this far apart, when alternatives exist

# Word lists only help for English transcripts; other languages rely on structural signals.
HOOK_WORDS = re.compile(r"\b(never|secret|mistake|nobody|truth|biggest|worst|best|imagine|stop|wrong|"
                        r"actually|here's|here is|why|how to|you won't|what if|the problem|the reason)\b", re.I)
EMOTION_WORDS = re.compile(r"\b(wow|crazy|insane|incredible|amazing|love|hate|scared|funny|unbelievable|"
                           r"shocking|oh my god|terrible|awesome|hilarious|impossible|beautiful|afraid)\b", re.I)
CONCLUSION_WORDS = re.compile(r"\b(that's why|in the end|remember|takeaway|so basically|the point is|"
                              r"bottom line|in conclusion|that's it)\b", re.I)
CONTINUATION_START = re.compile(r"^\s*(and|but|so|because|which|or|then|also|that's|it's|they|he|she)\b", re.I)
STOPWORDS = set("the a an and or but of to in on at for with is are was were be it this that i you he she we they".split())


def _clip(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def _prefix(arr):
    return np.concatenate(([0.0], np.cumsum(arr, dtype=np.float64)))


def _mean(prefix, t0, t1):
    i0 = int(t0 / GRID)
    i1 = max(i0 + 1, int(np.ceil(t1 / GRID)))
    i1 = min(i1, len(prefix) - 1)
    i0 = min(i0, i1 - 1)
    return float((prefix[i1] - prefix[i0]) / max(1, i1 - i0))


def _slice(arr, t0, t1):
    i0 = max(0, int(t0 / GRID))
    i1 = max(i0 + 1, int(np.ceil(t1 / GRID)))
    return arr[i0:i1]


def _tokens(text):
    return {w for w in re.findall(r"\w+", text.lower()) if w not in STOPWORDS and len(w) > 2}


def _suggest_title(text, limit=70):
    """A short, honest title taken from the clip's opening line (its strongest hook)."""
    text = " ".join(str(text or "").split())
    if not text:
        return ""
    match = re.search(r"[.!?…。？！؟]", text)
    if match and match.start() + 1 <= limit:
        text = text[:match.start() + 1]
    elif len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
        text = (cut or text[:limit].rstrip()) + "…"
    text = text.strip().strip('"“”')
    return text


def format_time(sec):
    sec = int(round(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ------------------------------------------------------------------ sentence-level scores
def _sentence_interest(s, english):
    t = s["text"]
    v = 0.0
    if s["question"]:
        v += 0.45
    if "!" in t:
        v += 0.3
    if re.search(r"\d", t):
        v += 0.15
    if english:
        if EMOTION_WORDS.search(t):
            v += 0.45
        if HOOK_WORDS.search(t):
            v += 0.3
    return _clip(v)


def _sentence_hook(s, english, early_exc):
    t, n = s["text"], s["words"]
    v = 0.15
    if s["question"]:
        v += 0.40
    if english and HOOK_WORDS.search(t):
        v += 0.30
    if 4 <= n <= 16:
        v += 0.20
    elif n < 3:
        v -= 0.10
    if re.search(r"\d", t):
        v += 0.08
    if "!" in t:
        v += 0.08
    v += 0.20 * early_exc
    if english and CONTINUATION_START.search(t):
        v *= 0.4
    return _clip(v)


# ------------------------------------------------------------------ main entry
def detect_highlights(sentences, audio, visual, duration, settings, language="en",
                      exclude=None, attribution_builder=None, pool_size=0):
    """Return a ranked list of non-overlapping candidate clips.

    sentences : list from transcription.build_sentences (may be empty)
    audio     : dict of arrays from audio_analyzer (required)
    visual    : kept for compatibility; frame-difference activity is no longer scored
    settings  : {'count','min','max'}
    exclude   : list of [start, end] already shown (used by "Regenerate suggestions")
    pool_size : also return up to this many non-overlapping candidates in "pool"
                (used by the optional AI picker; 0 means do not return a pool)
    """
    mn, mx, count = float(settings["min"]), float(settings["max"]), int(settings["count"])
    english = (language or "en").startswith("en")
    exclude = exclude or []
    has_speech = len(sentences) >= 2 and sum(s["words"] for s in sentences) >= 10
    notes = []

    if not has_speech:
        sentences = _pseudo_sentences(duration)
        notes.append("No clear speech was found, so clips are ranked by audio energy only. "
                     "Visual activity is not scored.")

    n = len(sentences)
    exc, react, sil = audio["excitement"], audio["reaction"], audio["silence"]
    P_exc, P_react, P_sil = _prefix(exc), _prefix(react), _prefix(sil)

    # padded boundaries: about 0.3 s of lead-in and a clean tail, never into the next sentence
    pad_start, pad_end = [], []
    for i, s in enumerate(sentences):
        ps = s["start"] - LEAD_IN
        if i > 0:
            ps = max(ps, (sentences[i - 1]["end"] + s["start"]) / 2)
        pad_start.append(max(0.0, min(ps, s["start"])))
        pe = s["end"] + TAIL
        if i + 1 < n:
            pe = min(pe, (s["end"] + sentences[i + 1]["start"]) / 2)
        pad_end.append(min(duration, max(pe, s["end"])))
    gap_after = [(sentences[i + 1]["start"] - sentences[i]["end"]) if i + 1 < n else 5.0 for i in range(n)]
    gap_before = [(sentences[i]["start"] - sentences[i - 1]["end"]) if i > 0 else 5.0 for i in range(n)]

    interest = [_sentence_interest(s, english) for s in sentences] if has_speech else [0.0] * n
    opening = [(_sentence_hook(s, english, _mean(P_exc, s["start"], s["start"] + 3)) if has_speech else 0.0)
               for s in sentences]
    words_pref = _prefix([s["words"] for s in sentences])
    speech_pref = _prefix([s["end"] - s["start"] for s in sentences])
    qa_flag = [1.0 if (sentences[k]["question"] and k + 1 < n and not sentences[k + 1]["question"]) else 0.0
               for k in range(n)]
    qa_pref = _prefix(qa_flag)
    conclusion = [1.0 if (english and CONCLUSION_WORDS.search(s["text"])) else 0.0 for s in sentences]

    weights = dict(WEIGHTS_SPEECH if has_speech else WEIGHTS_NO_SPEECH)
    total_w = sum(weights.values())
    weights = {k: v / total_w for k, v in weights.items()}

    candidates = []
    for i in range(n):
        start = pad_start[i]
        ends = []
        for j in range(i, n):
            dur = pad_end[j] - start
            if dur > mx:
                break
            if dur >= mn:
                ends.append(j)
        if not ends:
            continue
        good = [j for j in ends if sentences[j]["terminal"] or gap_after[j] >= 0.5]
        use = good or ends
        if len(use) > 6:
            use = [use[k] for k in np.linspace(0, len(use) - 1, 6).astype(int)]
        for j in use:
            end = pad_end[j]
            dur = end - start
            if any(min(end, ex[1]) - max(start, ex[0]) > 1.0 for ex in exclude):
                continue
            cand = _score_candidate(i, j, start, end, dur, sentences, has_speech, english, weights, locals_dict=dict(
                P_exc=P_exc, P_react=P_react, P_sil=P_sil, exc=exc, react=react,
                applause=audio.get("applause"), laughter=audio.get("laughter"),
                interest=interest, opening=opening, words_pref=words_pref, speech_pref=speech_pref,
                qa_pref=qa_pref, conclusion=conclusion, gap_after=gap_after, gap_before=gap_before))
            candidates.append(cand)

    chosen = _select(candidates, count)
    # The AI pool may contain overlapping options: the AI can prefer a different
    # window, and the final selection removes overlaps afterwards.
    pool = _candidate_pool(candidates, max(count, pool_size)) if pool_size else []
    for c in chosen:
        c["start_label"], c["end_label"] = format_time(c["start"]), format_time(c["end"])
        c["label"] = LABEL
        c["description"] = attribution_builder(c["start"], c.get("title", "")) if attribution_builder else ""
    for c in pool:
        c.setdefault("label", LABEL)
        if not c.get("description"):
            c["description"] = attribution_builder(c["start"], c.get("title", "")) if attribution_builder else ""
    for rank, c in enumerate(chosen, 1):
        c["rank"] = rank
    if not chosen:
        notes.append("No suitable clips fit your duration settings. Try a wider minimum/maximum.")
    result = {"candidates": [_public(c) for c in chosen], "notes": notes,
              "has_speech": has_speech, "weights": weights,
              "range": {"min": mn, "max": mx, "count": count}}
    if pool_size:
        result["pool"] = [_public(c) for c in pool]
    return result


def _pseudo_sentences(duration):
    """For videos without speech: 3-second blocks act as 'sentences'."""
    step, out, t = 3.0, [], 0.0
    while t < duration:
        out.append({"start": t, "end": min(duration, t + step), "text": "", "words": 0,
                    "terminal": True, "question": False})
        t += step
    return out


def _score_candidate(i, j, start, end, dur, sentences, has_speech, english, weights, locals_dict):
    L = locals_dict
    first, last = sentences[i], sentences[j]
    n_sent = j - i + 1

    # --- speech ---
    speech = None
    if has_speech:
        words = L["words_pref"][j + 1] - L["words_pref"][i]
        wps = words / dur
        density = _clip(wps / 2.2)
        ints = L["interest"][i:j + 1]
        interest = 0.6 * float(np.mean(ints)) + 0.4 * float(np.max(ints))
        coverage = _clip(((L["speech_pref"][j + 1] - L["speech_pref"][i]) / dur - 0.3) / 0.5)
        # "Opens with a question" and "question followed by its answer" are the same
        # moment: count the Q&A bonus only when the clip does not already open with it.
        qa = 1.0 if (not first["question"] and (L["qa_pref"][j] - L["qa_pref"][i]) > 0) else 0.0
        speech = 0.35 * density + 0.35 * interest + 0.15 * coverage + 0.15 * qa
    # --- opening line ---
    opening = L["opening"][i] if has_speech else None
    # --- audio ---
    exc_slice = _slice(L["exc"], start, end)
    top = float(np.mean(np.sort(exc_slice)[-max(1, len(exc_slice) // 5):])) if len(exc_slice) else 0.0
    mean_exc = _mean(L["P_exc"], start, end)
    react_max = float(np.max(_slice(L["react"], start, end))) if len(exc_slice) else 0.0
    applause_max = float(np.max(_slice(L["applause"], start, end))) if L.get("applause") is not None and len(exc_slice) else 0.0
    laughter_max = float(np.max(_slice(L["laughter"], start, end))) if L.get("laughter") is not None and len(exc_slice) else 0.0
    audio = _clip(0.45 * top + 0.20 * mean_exc + 0.35 * react_max)
    # --- completeness ---
    sil_ratio = _mean(L["P_sil"], start, end)
    comp = 0.30
    comp += 0.25 if last["terminal"] else 0.0
    comp += 0.10 if L["gap_after"][j] >= 0.35 else 0.0
    comp += 0.05 if L["gap_before"][i] >= 0.35 else 0.0
    comp += 0.15 if n_sent >= 2 else 0.0
    comp += 0.05 if n_sent >= 3 else 0.0
    comp += 0.15 * (1 - _clip(sil_ratio / 0.3))
    comp += 0.05 * L["conclusion"][j]
    comp = _clip(comp)

    text = " ".join(s["text"] for s in sentences[i:j + 1]).strip()
    hook_info = classify_hook(text, first["text"], signals={
        "reaction": react_max, "energy": top, "applause": applause_max,
        "laughter": laughter_max, "silence": sil_ratio,
    }, english=english and has_speech)
    moment = (0.15 + 0.85 * hook_info["hook_score"]) if has_speech else None

    parts = {"speech": speech, "opening": opening, "moment": moment, "audio": audio,
             "completeness": comp}
    score = sum(weights[k] * parts[k] for k in weights if parts.get(k) is not None)
    if sil_ratio > 0.35:
        score *= max(0.5, 1 - (sil_ratio - 0.35))
    if has_speech and CONTINUATION_START.search(first["text"]) and n_sent < 3:
        score *= 0.92

    reasons = _reasons(parts, first, last, n_sent, sil_ratio, has_speech, L, i, j, start, end,
                       hook_info)
    return {"start": round(start, 2), "end": round(end, 2), "duration": round(dur, 1),
            "score": int(round(_clip(score) * 100)),
            "breakdown": {k: (None if v is None else int(round(v * 100))) for k, v in parts.items()},
            "reasons": reasons, "text": text, "sentences": n_sent,
            "title": _suggest_title(first["text"]) if has_speech else "",
            "hook_type": hook_info["hook_type"], "hook_code": hook_info["hook_code"],
            "hook_tags": hook_info["hook_tags"], "hook_why": hook_info["hook_why"],
            "context_before": sentences[i - 1]["text"] if i > 0 else "",
            "context_after": sentences[j + 1]["text"] if j + 1 < len(sentences) else "",
            "_i": i, "_j": j, "_tokens": _tokens(text)}


def _reasons(parts, first, last, n_sent, sil_ratio, has_speech, L, i, j, start, end,
             hook_info=None):
    r = []
    if hook_info and hook_info.get("hook_type"):
        why = hook_info.get("hook_why")
        r.append(f"Moment type: {hook_info['hook_type']}" + (f" - {why}" if why else ""))
    if has_speech:
        qa = (L["qa_pref"][j] - L["qa_pref"][i]) > 0
        if first["question"]:
            # One reason only: the question opener already implies the Q&A payoff.
            r.append("Opens with a question and answers it inside the clip" if qa
                     else "Opens with a question, which pulls viewers in")
        elif qa:
            r.append("Contains a question followed by its answer")
        elif parts["opening"] is not None and parts["opening"] >= 0.55:
            r.append("Strong opening line (a punchy statement, not a continuation)")
        if parts["speech"] is not None and parts["speech"] >= 0.5:
            r.append("Interesting, dense speech (emotion, numbers or strong statements)")
    if parts["audio"] >= 0.55:
        r.append("Audio energy peaks well above the surrounding audio")
    elif parts["audio"] >= 0.35:
        r.append("Noticeable rise in speaking energy")
    if float(np.max(_slice(L["react"], start, end))) >= 0.6:
        r.append("Possible laughter or crowd reaction (heuristic, may be wrong)")
    if last["terminal"] and n_sent >= 2:
        r.append(f"Complete thought: {n_sent} full sentences, ends on a finished sentence")
    elif last["terminal"]:
        r.append("Starts and ends on sentence boundaries")
    if sil_ratio < 0.1:
        r.append("Almost no silence")
    return r[:5] or ["Best available moment by combined audio and speech signals"]


def _within_duration(c, min_dur=None, max_dur=None, tolerance=0.75):
    if min_dur is None and max_dur is None:
        return True
    try:
        dur = float(c.get("duration", float(c["end"]) - float(c["start"])))
    except (KeyError, TypeError, ValueError):
        return False
    return (min_dur is None or dur >= min_dur - tolerance) and \
           (max_dur is None or dur <= max_dur + tolerance)


def _accept(c, chosen, gap):
    """True when c does not overlap, repeat, or sit too close to a chosen clip."""
    c_tokens = c.get("_tokens") or _tokens(str(c.get("text", "")))
    for k in chosen:
        separation = min(float(c["end"]), float(k["end"])) - max(float(c["start"]), float(k["start"]))
        if separation > -float(gap):          # overlap, or less than `gap` seconds between clips
            return False
        k_tokens = k.get("_tokens") or _tokens(str(k.get("text", "")))
        if c_tokens and k_tokens and len(c_tokens & k_tokens) / len(c_tokens | k_tokens) > 0.6:
            return False                      # repeated content
    return True


def select_best(candidates, count, min_gap=MIN_CLIP_GAP, min_dur=None, max_dur=None):
    """Greedy pick by score; skip overlaps, repeats, out-of-range clips and near neighbours.

    The first pass keeps picks about 60 seconds apart so the result is spread across
    the video. If that leaves too few clips, the gap is relaxed step by step; overlap
    is always rejected. Usable by the optional AI picker after it has changed scores.
    """
    ranked = sorted((c for c in candidates if _within_duration(c, min_dur, max_dur)),
                    key=lambda c: (-float(c.get("score", 0)), float(c.get("start", 0))))
    chosen = []
    for gap in (min_gap, min_gap / 3.0, 3.0):
        for c in ranked:
            if len(chosen) >= count:
                break
            if any(c is x for x in chosen):
                continue
            if _accept(c, chosen, gap):
                chosen.append(c)
        if len(chosen) >= count:
            break
    return chosen


def _select(candidates, count):
    return select_best(candidates, count)


def _candidate_pool(candidates, limit):
    """A diverse set of scored options for the AI (overlaps allowed, max 2 per start)."""
    ranked = sorted(candidates, key=lambda c: (-float(c.get("score", 0)), float(c.get("start", 0))))
    pool, per_start = [], {}
    for c in ranked:
        if len(pool) >= limit:
            break
        key = round(float(c.get("start", 0)), 1)
        if per_start.get(key, 0) >= 2:
            continue
        if any(abs(float(c["start"]) - float(p["start"])) < 0.3 and
               abs(float(c["end"]) - float(p["end"])) < 0.3 for p in pool):
            continue
        pool.append(c)
        per_start[key] = per_start.get(key, 0) + 1
    return pool


def _public(c):
    """Copy without private helper keys (they are only for overlap checks)."""
    return {k: v for k, v in c.items() if not str(k).startswith("_")}
