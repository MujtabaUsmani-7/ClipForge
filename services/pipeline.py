"""The processing pipeline (Phase 3): info -> audio -> speech -> signals -> ranking.
Phase 4 will add clip rendering after the ranking step."""
import hashlib
import json

import numpy as np

import config
from services import ai_clips, jobs
from services.attribution import build_description
from services.audio_analyzer import analyze_audio
from services.clip_generator import plan_geometry, resolve_camera
from services.framing import plan_framing
from services.highlight_detector import detect_highlights
from services.transcription import build_sentences, save_transcript, transcribe
from services.video_processor import extract_audio, probe_video


def work_dir(upload_id):
    d = config.WORK_DIR / upload_id
    d.mkdir(exist_ok=True)
    return d


def _json_safe(obj):
    return json.loads(json.dumps(obj, default=lambda o: float(o) if isinstance(o, (np.floating, np.integer)) else str(o)))


def load_analysis(upload_id):
    """Load the saved analysis (so we can re-rank instantly without re-transcribing)."""
    d = config.WORK_DIR / upload_id
    meta_file, sig_file = d / "analysis.json", d / "signals.npz"
    if not meta_file.exists() or not sig_file.exists():
        return None
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    with np.load(sig_file) as z:
        audio = {k[2:]: z[k] for k in z.files if k.startswith("a_")}
        visual = {"activity": z["v_activity"], "cuts": z["v_cuts"]} if "v_activity" in z.files else None
    return meta, audio, visual


def rank(upload_id, settings, attribution=None, exclude=None, use_ai=True, hooks=None):
    """Run local highlight detection, then optionally let the AI pick viral moments.

    hooks is an optional dict of callables used by the job dashboard:
      on_heuristic_done()         local scores are ready
      on_ai_start(cfg)            the optional AI review is starting
      on_ai_progress(fraction, detail)
    """
    loaded = load_analysis(upload_id)
    if loaded is None:
        raise FileNotFoundError("No analysis found for this video. Please run 'Find Best Clips' first.")
    meta, audio, visual = loaded
    builder = None
    if attribution:
        def builder(start, hook=""):
            return build_description(attribution, start, hook=hook)
    count = int(settings["count"])
    pool_size = min(ai_clips.MAX_POOL, max(60, count * 10))

    # Local scores only depend on the saved signals and these settings, so cache
    # them. Re-ranking then costs almost nothing; the optional AI review still
    # runs fresh each time. Descriptions are rebuilt for the current credit text.
    cache_file = config.WORK_DIR / upload_id / "scores_cache.json"
    key = hashlib.sha1(json.dumps(_json_safe({
        "min": settings.get("min"), "max": settings.get("max"), "count": count,
        "exclude": exclude or [], "language": meta.get("language"),
        "sentences": (config.WORK_DIR / upload_id / "analysis.json").stat().st_mtime,
    }), sort_keys=True).encode("utf-8")).hexdigest()
    result = None
    try:
        saved = json.loads(cache_file.read_text(encoding="utf-8"))
        if saved.get("key") == key:
            result = saved.get("result")
    except (OSError, ValueError):
        pass
    if result is None:
        result = detect_highlights(meta["sentences"], audio, visual, meta["duration"], settings,
                                   language=meta.get("language"), exclude=exclude,
                                   attribution_builder=builder, pool_size=pool_size)
        try:
            cache_file.write_text(json.dumps({"key": key, "result": _json_safe(result)}), encoding="utf-8")
        except OSError:
            pass
    elif builder:
        for clip in (result.get("candidates") or []) + (result.get("pool") or []):
            clip["description"] = builder(clip["start"], clip.get("title", ""))
    pool = result.pop("pool", [])
    if hooks and hooks.get("on_heuristic_done"):
        hooks["on_heuristic_done"]()

    ai_info = {"used": False, "provider": ai_clips.get_config()["provider"],
               "model": ai_clips.get_config()["model"], "reviewed": 0}
    if not use_ai:
        result["notes"].append("Viral AI was turned off for this run, so clips use local speech and audio scoring.")
    else:
        cfg = ai_clips.get_config()
        if not ai_clips.is_ready(cfg):
            result["notes"].append("Viral AI is not configured, so clips use local speech and audio scoring. "
                                   "Add a free local Ollama model or your own key under 'Viral clip AI'.")
        else:
            if hooks and hooks.get("on_ai_start"):
                hooks["on_ai_start"](cfg)
            try:
                enhanced = ai_clips.enhance(
                    pool, settings, cfg,
                    on_progress=(hooks or {}).get("on_ai_progress"))
                result["candidates"] = enhanced["candidates"]
                result["notes"].extend(enhanced["notes"])
                ai_info = {"used": True, "provider": cfg["provider"], "model": cfg["model"],
                           "reviewed": enhanced["reviewed"], "errors": enhanced["errors"]}
            except Exception as exc:
                result["notes"].append(
                    f"Viral AI could not be used ({exc}). Local ranking is shown instead.")
                ai_info = {"used": False, "provider": cfg["provider"], "model": cfg["model"],
                           "reviewed": 0, "error": str(exc)}
    result["ai"] = ai_info
    return _json_safe(result)


def run_pipeline(job_id: str):
    job = jobs.get_job(job_id)
    from app import find_upload  # local import avoids a circular import at startup
    opts = job["options"]
    upload_id = opts["upload_id"]
    video_path = find_upload(upload_id)
    if video_path is None:
        raise FileNotFoundError("The uploaded video no longer exists. Please upload it again.")
    work = work_dir(upload_id)
    warnings = []

    # ---- Stage 1: read video info
    jobs.update(job_id, status="running", message="Reading video information...")
    jobs.update_stage(job_id, "info", status="running", progress=0.1)
    meta = probe_video(video_path)
    jobs.update_stage(job_id, "info", status="done", progress=1.0,
                      detail=f"{meta['width']}×{meta['height']} · {meta['duration']:.0f}s")
    jobs.update(job_id, result={"video": meta})

    # ---- Stage 2: extract audio
    if not meta["has_audio"]:
        jobs.update_stage(job_id, "audio", status="failed", detail="No audio track")
        raise RuntimeError("This video has no audio track. Speech analysis needs audio to find highlights.")
    jobs.update(job_id, message="Extracting audio...")
    jobs.update_stage(job_id, "audio", status="running", progress=0.0)
    wav = extract_audio(video_path, work / "audio.wav", meta["duration"],
                        on_progress=lambda f: jobs.update_stage(job_id, "audio", progress=f))
    jobs.update_stage(job_id, "audio", status="done", progress=1.0,
                      detail=f"{wav.stat().st_size / 1024 / 1024:.1f} MB WAV")

    # ---- Stage 3: transcribe speech (reuse a saved transcript or YouTube captions)
    model_name = opts.get("whisper_model") or config.WHISPER_MODEL
    language = opts.get("language") or ""
    cached = None
    try:
        cached = json.loads((work / "transcript.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    tr, reused = None, False
    if cached is not None and cached.get("segments") is not None:
        if cached.get("source") == "youtube_captions":
            tr, reused = cached, True
        elif (cached.get("model") == model_name
              and (cached.get("language_requested") or "") == (language or "")):
            tr, reused = cached, True
    model_label = "YouTube captions" if reused and tr.get("source") == "youtube_captions" else model_name
    if reused:
        jobs.update(job_id, message="Using the saved transcript...")
        jobs.update_stage(job_id, "transcribe", status="running", progress=0.0,
                          detail=f"reusing {model_label}")
    else:
        jobs.update(job_id, message=f"Transcribing speech (model: {model_name}). "
                                    "The very first run with a model downloads it, which can take a few minutes...")
        jobs.update_stage(job_id, "transcribe", status="running", progress=0.0, detail="loading model")
        try:
            tr = transcribe(wav, meta["duration"], on_progress=lambda f: jobs.update_stage(
                job_id, "transcribe", progress=f, detail=f"{int(f * 100)}%"), model_name=model_name,
                language=language)
        except jobs.JobCancelled:
            jobs.update_stage(job_id, "transcribe", status="cancelled", detail="cancelled")
            raise
        except Exception:
            jobs.update_stage(job_id, "transcribe", status="failed")
            raise
    sentences = build_sentences(tr["segments"])
    save_transcript(work / "transcript.json", tr)
    n_words = sum(s["words"] for s in sentences)
    language_note = tr["language"] + (" (uncertain)" if tr.get("language_low_confidence") else "")
    jobs.update_stage(job_id, "transcribe", status="done", progress=1.0,
                      detail=f"{n_words} words · {language_note} · {model_label}")

    # ---- Stage 4: audio signals
    # Frame-difference "visual activity" is intentionally not used: camera movement
    # made it unreliable, so scoring stays audio + speech only.
    jobs.update(job_id, message="Detecting interesting moments (audio and speech analysis)...")
    jobs.update_stage(job_id, "detect", status="running", progress=0.0, detail="audio")
    try:
        audio = analyze_audio(wav, on_progress=lambda f: jobs.update_stage(job_id, "detect", progress=f))
    except jobs.JobCancelled:
        jobs.update_stage(job_id, "detect", status="cancelled", detail="cancelled")
        raise
    except Exception:
        jobs.update_stage(job_id, "detect", status="failed")
        raise
    jobs.update_stage(job_id, "detect", status="done", progress=1.0, detail="audio and speech signals")

    arrays = {"a_" + k: v for k, v in audio.items()}
    np.savez_compressed(work / "signals.npz", **arrays)
    (work / "analysis.json").write_text(json.dumps({
        "duration": meta["duration"], "language": tr["language"], "sentences": sentences,
        "model": model_label, "transcript_source": tr.get("source") or "whisper"}, ensure_ascii=False),
        encoding="utf-8")

    # ---- Stage 5: rank (local scores, then the optional AI review)
    jobs.update(job_id, message="Ranking potential clips...")
    jobs.update_stage(job_id, "rank", status="running", progress=0.2)
    settings = {"min": opts["min"], "max": opts["max"], "count": opts["count"]}

    def heuristic_done():
        jobs.update_stage(job_id, "rank", status="done", progress=1.0, detail="local scores ready")

    def ai_start(cfg):
        jobs.update(job_id, message=f"Asking {cfg['model']} to pick the most viral moments...")
        jobs.update_stage(job_id, "ai", status="running", progress=0.0,
                          detail=f"{cfg['provider']} · {cfg['model']}")

    def ai_progress(frac, detail=""):
        jobs.update_stage(job_id, "ai", progress=frac, detail=detail)

    ranked = rank(upload_id, settings, attribution=opts["attribution"],
                  use_ai=opts.get("ai_pick", True),
                  hooks={"on_heuristic_done": heuristic_done, "on_ai_start": ai_start,
                         "on_ai_progress": ai_progress})
    jobs.update_stage(job_id, "rank", status="done", progress=1.0,
                      detail=f"{len(ranked['candidates'])} clips")
    ai = ranked.get("ai") or {}
    if ai.get("used"):
        jobs.update_stage(job_id, "ai", status="done", progress=1.0,
                          detail=f"{ai.get('reviewed', 0)} AI-reviewed · {ai.get('model', '')}")
    else:
        jobs.update_stage(job_id, "ai", status="done", progress=1.0,
                          detail="AI failed – local signals used" if ai.get("error") else "off – local signals used")

    # ---- Stage 6: prepare segments (work out how each clip will be framed)
    jobs.update(job_id, message="Preparing video segments (finding the best framing)...")
    jobs.update_stage(job_id, "prepare", status="running", progress=0.0)
    cands = ranked["candidates"]
    cam0 = resolve_camera(None, opts)
    analysis_file = work / "analysis.json"
    try:
        analysis_mtime = int(analysis_file.stat().st_mtime)
    except OSError:
        analysis_mtime = 0

    # Speaker detection is the slowest part of preparing clips. Keep the full
    # camera plan on disk so rendering can reuse it instead of scanning again.
    framing_file = work / "framing.json"
    plan_cache = {}
    try:
        saved = json.loads(framing_file.read_text(encoding="utf-8"))
        if saved.get("version") == 1 and saved.get("analysis_mtime") == analysis_mtime:
            plan_cache = saved.get("plans") or {}
    except (OSError, ValueError):
        pass

    def plan_key(clip):
        return f"{round(float(clip['start']), 2)}-{round(float(clip['end']), 2)}"

    for n, c in enumerate(cands):
        if opts["format"] == "vertical" and opts["reframe"]:
            try:
                key = plan_key(c)
                entry = plan_cache.get(key)
                if (entry and entry.get("format") == "vertical"
                        and entry.get("pan_style") == opts.get("pan_style", "natural")
                        and abs(float(entry.get("zoom", 1.0)) - cam0["zoom"]) < 1e-3):
                    fr = entry["plan"]
                else:
                    fr = plan_framing(video_path, c["start"], c["end"], meta["width"], meta["height"], "vertical",
                                      zoom=cam0["zoom"],
                                      pan_style=opts.get("pan_style", "natural"), sentences=sentences,
                                      stack_mode=(cam0["mode"] == "stack"),
                                      sample_fps=min(2.0, 120.0 / max(1.0, c["end"] - c["start"])), path_fps=15.0)
                    plan_cache[key] = {"format": "vertical", "zoom": cam0["zoom"],
                                       "pan_style": opts.get("pan_style", "natural"),
                                       "path_fps": 15.0, "plan": _json_safe(fr)}
                c["framing"] = {"cx": fr["cx"], "cy": fr["cy"], "note": fr["note"], "people": fr["people"],
                                "track_useful": fr["track_useful"], "path_preview": fr["path_preview"],
                                "zoom": fr.get("zoom"), "stack": fr.get("stack")}
            except Exception as exc:
                c["framing"] = {"cx": 0.5, "cy": 0.5, "people": 0, "track_useful": False, "path_preview": [],
                                "note": f"Automatic framing failed ({exc}); centred."}
                warnings.append(f"Clip {c['rank']}: automatic framing failed: {exc}")
        else:
            c["framing"] = {"cx": 0.5, "cy": 0.5, "people": 0, "track_useful": False, "path_preview": [],
                            "note": plan_geometry(meta["width"], meta["height"], opts["format"], opts["reframe"],
                                                  cam0, None, pad=opts.get("pad_style", "blur"))["note"]}
        jobs.update_stage(job_id, "prepare", progress=(n + 1) / max(1, len(cands)))
    if plan_cache:
        try:
            framing_file.write_text(json.dumps({"version": 1, "analysis_mtime": analysis_mtime,
                                                "plans": plan_cache}), encoding="utf-8")
        except OSError:
            pass
    jobs.update_stage(job_id, "prepare", status="done", progress=1.0, detail=f"{len(cands)} clips ready")

    if tr.get("language_low_confidence"):
        warnings.append(
            f"Speech language was guessed as {tr['language']} but the guess was uncertain. "
            "If the subtitles are in the wrong language, set Spoken language to the video's "
            "real language and analyse again.")
    jobs.update(job_id, status="completed", result={
        "candidates": cands, "notes": ranked["notes"], "warnings": warnings,
        "analysis": {"language": tr["language"], "language_forced": tr.get("language_forced", False),
                     "language_probability": tr.get("language_probability"),
                     "sentences": len(sentences), "words": n_words,
                     "has_speech": ranked["has_speech"],
                     "weights": ranked["weights"], "whisper_model": model_label,
                     "transcript_reused": reused, "device": tr.get("device") or "cpu",
                     "ai": ranked.get("ai") or {}}},
        message=f"Found {len(cands)} suggested clips. Render them below, then preview and download.")
