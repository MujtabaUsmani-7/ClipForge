"""Subtitle generation: timestamped words -> an ASS subtitle file that FFmpeg burns into the video.

Three styles:  clean (white), bold (big, current word highlighted), minimal (small, subtle).
"""
import json
from pathlib import Path

STYLES = {
    #          font size vertical/landscape, bold, primary, secondary, outline, shadow, uppercase, karaoke, max words v/l
    "clean":   dict(size=(64, 46), bold=-1, primary="&H00FFFFFF", secondary="&H00FFFFFF", outline=4, shadow=1,
                    upper=False, karaoke=False, words=(4, 8), chars=(22, 44)),
    "bold":    dict(size=(84, 56), bold=-1, primary="&H0000E5FF", secondary="&H00FFFFFF", outline=8, shadow=2,
                    upper=True, karaoke=True, words=(3, 6), chars=(16, 34)),
    "minimal": dict(size=(46, 34), bold=0, primary="&H00FFFFFF", secondary="&H00FFFFFF", outline=2, shadow=0,
                    upper=False, karaoke=False, words=(5, 9), chars=(28, 52)),
}
TERMINALS = ".?!…。？！؟"


def load_words(transcript_path) -> list:
    """All words with timestamps from the saved transcript (falls back to evenly-split segments)."""
    path = Path(transcript_path)
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    words = []
    for seg in data.get("segments", []):
        if seg.get("words"):
            words.extend(seg["words"])
        elif seg.get("text"):
            parts = seg["text"].split()
            if parts:
                step = (seg["end"] - seg["start"]) / len(parts)
                for k, w in enumerate(parts):
                    words.append({"start": seg["start"] + k * step, "end": seg["start"] + (k + 1) * step,
                                  "word": " " + w})
    return words


def _ts(sec: float) -> str:
    sec = max(0.0, sec)
    cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _clean(text: str) -> str:
    return text.replace("{", "").replace("}", "").replace("\\", "").replace("\n", " ")


def build_ass(words: list, clip_start: float, clip_end: float, style_name: str, vertical: bool,
              out_w: int, out_h: int) -> tuple:
    """Return (ass_text, number_of_subtitle_lines). Lines = 0 means no speech in this clip."""
    st = STYLES.get(style_name, STYLES["clean"])
    idx = 0 if vertical else 1
    scale = out_w / (1080 if vertical else 1920)          # keeps text proportional for 720p
    size = int(st["size"][idx] * scale)
    margin_v = int((420 if vertical else 70) * scale)
    max_words, max_chars = st["words"][idx], st["chars"][idx]
    dur = clip_end - clip_start

    inside = [w for w in words if w["end"] > clip_start - 0.05 and w["start"] < clip_end + 0.05]
    lines, cur = [], []
    for w in inside:
        text = w["word"]
        if cur:
            joined = "".join(x["word"] for x in cur + [w]).strip()
            gap = w["start"] - cur[-1]["end"]
            prev = cur[-1]["word"].strip()
            if len(cur) >= max_words or len(joined) > max_chars or gap > 0.8 or (prev and prev[-1] in TERMINALS):
                lines.append(cur)
                cur = []
        cur.append(w)
    if cur:
        lines.append(cur)

    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {out_w}\nPlayResY: {out_h}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Arial,{size},{st['primary']},{st['secondary']},&H00000000,&H80000000,{st['bold']},0,0,0,"
        f"100,100,0,0,1,{max(1, int(st['outline'] * scale))},{st['shadow']},2,{int(60 * scale)},{int(60 * scale)},"
        f"{margin_v},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")

    events = []
    for n, line in enumerate(lines):
        t0 = max(0.0, line[0]["start"] - clip_start)
        t1 = min(dur, line[-1]["end"] - clip_start + 0.12)
        if n + 1 < len(lines):                       # never overlap the next line
            t1 = min(t1, max(t0 + 0.2, lines[n + 1][0]["start"] - clip_start))
        if t1 <= t0:
            continue
        if st["karaoke"]:
            parts = []
            for k, w in enumerate(line):
                nxt = line[k + 1]["start"] if k + 1 < len(line) else line[-1]["end"] + 0.12
                cs = max(1, int(round((nxt - w["start"]) * 100)))
                word = _clean(w["word"]).strip()
                word = word.upper() if st["upper"] else word
                parts.append(f"{{\\k{cs}}}{word}")
            text = " ".join(parts)
        else:
            text = _clean("".join(w["word"] for w in line)).strip()
            text = text.upper() if st["upper"] else text
        events.append(f"Dialogue: 0,{_ts(t0)},{_ts(t1)},Default,,0,0,0,,{text}")
    return header + "\n".join(events) + "\n", len(events)
