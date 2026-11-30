"""Dedicated, local-first clipping workflow for Production OS.

Transcription is optional and strictly local: faster-whisper must already be installed
and its model must exist on disk. No model download, cloud call, or publication occurs.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import resource_manager

ROOT = Path(__file__).resolve().parent
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm"}
LANGUAGES = {"fr", "en", "es", "de", "it", "pt", "ar", "auto"}
RATIOS = {"9:16", "1:1", "16:9"}
RESOLUTIONS = {540, 720, 1080}
MAX_CLIPS = 10
MAX_CLIP_SECONDS = 120
HOOK_TERMS = (
    "pourquoi", "comment", "voici", "attention", "erreur", "secret",
    "la vérité", "arrête", "jamais", "incroyable", "why", "how",
    "here is", "here's", "secret", "mistake", "attention", "never",
    "stop", "truth", "the reason",
)


def _inbox() -> Path:
    return (ROOT / "inbox").resolve()


def _source_path(source_file: str) -> Path:
    filename = str(source_file or "").strip()
    if not filename or Path(filename).name != filename or filename in {".", ".."}:
        raise ValueError("Nom de fichier source invalide.")
    if Path(filename).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ValueError("Format vidéo non autorisé.")
    inbox = _inbox()
    source = (inbox / filename).resolve()
    if inbox not in source.parents or not source.is_file():
        raise ValueError("Fichier source introuvable dans inbox.")
    if source.stat().st_size <= 0:
        raise ValueError("Le fichier vidéo est vide.")
    if source.stat().st_size > 300 * 1024 * 1024:
        raise ValueError("La vidéo dépasse la limite de 300 Mo.")
    return source


def _probe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("FFprobe est requis pour analyser la vidéo.")
    result = subprocess.run(
        [
            ffprobe, "-v", "error", "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=45, check=True,
    )
    payload = json.loads(result.stdout)
    streams = payload.get("streams", [])
    video = next((item for item in streams if item.get("codec_type") == "video"), None)
    if not video:
        raise ValueError("La source ne contient aucune piste vidéo.")
    duration = float(payload.get("format", {}).get("duration") or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Durée vidéo invalide.")
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    return {
        "duration_seconds": round(duration, 3),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name") if audio else None,
        "has_audio": audio is not None,
        "size_bytes": int(payload.get("format", {}).get("size") or path.stat().st_size),
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_key(source: Path, language: str) -> tuple[str, str]:
    source_hash = _sha256(source)
    key = hashlib.sha256((source_hash + ":" + language).encode("utf-8")).hexdigest()
    return key, source_hash


def _cache_path(key: str) -> Path:
    return _inbox() / ".clipping-cache" / (key + ".json")


def _whisper_model_path() -> Path:
    configured = os.environ.get("PRODUCTION_WHISPER_MODEL_DIR", "").strip()
    model_path = Path(configured).expanduser() if configured else Path.home() / "AI-Models" / "faster-whisper-small"
    if not model_path.is_dir() or not (model_path / "model.bin").is_file():
        raise RuntimeError(
            "Modèle faster-whisper local absent. Installe-le ou configure PRODUCTION_WHISPER_MODEL_DIR. "
            "Aucun téléchargement automatique n'est effectué."
        )
    return model_path.resolve()


def _transcribe_source(source: Path, language: str) -> list[dict]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg est requis pour extraire l'audio avant transcription.")
    if not importlib.util.find_spec("faster_whisper"):
        raise RuntimeError("Le paquet faster-whisper n'est pas installé.")
    model_path = _whisper_model_path()
    with tempfile.TemporaryDirectory(prefix="production-os-clipping-") as temp:
        audio = Path(temp) / "source.wav"
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le", str(audio),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=900, check=True,
        )
        from faster_whisper import WhisperModel

        model = WhisperModel(
            str(model_path), device="cpu", compute_type="int8",
            cpu_threads=4, local_files_only=True,
        )
        segments, _info = model.transcribe(
            str(audio), language=None if language == "auto" else language,
            vad_filter=True,
        )
        cues = []
        for item in segments:
            text = " ".join(str(item.text or "").split())
            start, end = float(item.start), float(item.end)
            if text and math.isfinite(start) and math.isfinite(end) and end > start:
                cues.append({"start": round(start, 3), "end": round(end, 3), "text": text})
        if not cues:
            raise RuntimeError("Whisper n'a détecté aucune parole exploitable.")
        return cues


def _load_cached_transcript(source: Path, language: str, analysis_id: str | None = None) -> list[dict] | None:
    key, source_hash = _cache_key(source, language)
    if analysis_id and analysis_id != key:
        return None
    cache = _cache_path(key)
    if not cache.is_file():
        return None
    try:
        payload = json.loads(cache.read_text(encoding="utf-8"))
        if payload.get("source_sha256") != source_hash or payload.get("language") != language:
            return None
        cues = payload.get("cues")
        return cues if isinstance(cues, list) else None
    except (OSError, ValueError, TypeError):
        return None


def _store_transcript(source: Path, language: str, cues: list[dict]) -> str:
    key, source_hash = _cache_key(source, language)
    cache = _cache_path(key)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {"source_sha256": source_hash, "language": language, "cues": cues},
            ensure_ascii=False, indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    return key


def _score_candidate(text: str) -> tuple[int, list[str]]:
    normalized = text.casefold()
    reasons = []
    score = 42
    if any(term in normalized for term in HOOK_TERMS):
        score += 18
        reasons.append("formulation d'accroche détectée")
    if "?" in text:
        score += 10
        reasons.append("question ou promesse de réponse")
    if re.search(r"\d", text):
        score += 8
        reasons.append("chiffre ou donnée mentionnée")
    if "!" in text:
        score += 4
        reasons.append("ponctuation expressive")
    words = re.findall(r"\w+", text, flags=re.UNICODE)
    if 35 <= len(words) <= 125:
        score += 8
        reasons.append("volume de parole adapté")
    return min(100, score), reasons or ["fenêtre de parole continue"]


def suggest_clips(cues: list[dict], source_duration: float, limit: int = 8) -> list[dict]:
    """Create heuristic candidate windows; this is not a prediction of virality."""
    if not cues or source_duration <= 0:
        return []
    minimum = min(10.0, max(4.0, source_duration * 0.45))
    maximum = min(60.0, source_duration)
    target = min(35.0, maximum)
    windows = []
    cursor = 0
    while cursor < len(cues) and len(windows) < limit * 3:
        start = max(0.0, float(cues[cursor].get("start", 0)))
        best = None
        best_rank = -1.0
        combined = []
        for end_index in range(cursor, len(cues)):
            cue = cues[end_index]
            end = min(source_duration, float(cue.get("end", 0)))
            if end - start > maximum:
                break
            combined.append(str(cue.get("text", "")).strip())
            duration = end - start
            if duration < minimum:
                continue
            text = " ".join(part for part in combined if part)
            score, reasons = _score_candidate(text)
            duration_bonus = max(0.0, 12.0 - abs(duration - target) * 0.35)
            rank = score + duration_bonus
            if rank > best_rank:
                best_rank = rank
                best = {
                    "start": round(start, 2), "end": round(end, 2),
                    "duration": round(duration, 2), "text": text[:650],
                    "score": score, "reasons": reasons,
                }
        if best:
            windows.append(best)
            next_time = start + max(8.0, best["duration"] * 0.55)
            cursor += 1
            while cursor < len(cues) and float(cues[cursor].get("start", 0)) < next_time:
                cursor += 1
        else:
            cursor += 1

    windows.sort(key=lambda item: (item["score"], item["duration"]), reverse=True)
    selected = []
    for item in windows:
        overlaps = False
        for prior in selected:
            overlap = max(0.0, min(item["end"], prior["end"]) - max(item["start"], prior["start"]))
            shorter = max(0.001, min(item["duration"], prior["duration"]))
            if overlap / shorter > 0.55:
                overlaps = True
                break
        if not overlaps:
            selected.append(item)
        if len(selected) >= limit:
            break
    selected.sort(key=lambda item: item["start"])
    for index, item in enumerate(selected, start=1):
        item["id"] = f"candidate-{index:02d}"
        item["label"] = f"Extrait {index:02d}"
    return selected


def validate_segments(segments, source_duration: float | None = None) -> list[dict]:
    if not isinstance(segments, list) or not 1 <= len(segments) <= MAX_CLIPS:
        raise ValueError(f"Sélectionne entre 1 et {MAX_CLIPS} clips.")
    normalized = []
    for index, item in enumerate(segments, start=1):
        if not isinstance(item, dict):
            raise ValueError("Chaque segment doit être un objet start/end.")
        try:
            start, end = float(item.get("start")), float(item.get("end"))
        except (TypeError, ValueError):
            raise ValueError(f"Timecodes invalides pour le clip {index}.")
        if not math.isfinite(start) or not math.isfinite(end):
            raise ValueError(f"Timecodes non finis pour le clip {index}.")
        if start < 0 or end <= start:
            raise ValueError(f"Plage temporelle invalide pour le clip {index}.")
        if end - start > MAX_CLIP_SECONDS:
            raise ValueError(f"Le clip {index} dépasse {MAX_CLIP_SECONDS} secondes.")
        if source_duration is not None and end > source_duration + 0.02:
            raise ValueError(f"Le clip {index} dépasse la durée de la vidéo source.")
        label = str(item.get("label") or f"Clip {index:02d}").strip()[:80]
        normalized.append({"start": round(start, 3), "end": round(end, 3), "label": label})
    return normalized


def _srt_time(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def _sidecar_srt(cues: list[dict], start: float, end: float) -> str:
    output = []
    for cue in cues:
        cue_start, cue_end = float(cue["start"]), float(cue["end"])
        if cue_end <= start or cue_start >= end:
            continue
        clipped_start = max(start, cue_start) - start
        clipped_end = min(end, cue_end) - start
        text = " ".join(str(cue.get("text", "")).split())
        if clipped_end > clipped_start and text:
            output.append(
                f"{len(output) + 1}\n{_srt_time(clipped_start)} --> "
                f"{_srt_time(clipped_end)}\n{text}\n"
            )
    return "\n".join(output)


def get_status() -> dict:
    ffmpeg_ready = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    whisper_installed = importlib.util.find_spec("faster_whisper") is not None
    model_ready = False
    model_note = "Paquet faster-whisper absent."
    if whisper_installed:
        try:
            model_path = _whisper_model_path()
            model_ready = True
            model_note = f"Modèle local détecté : {model_path.name}."
        except (OSError, RuntimeError) as exc:
            model_note = str(exc)
    return {
        "ffmpeg_ready": ffmpeg_ready,
        "transcription_ready": ffmpeg_ready and whisper_installed and model_ready,
        "faster_whisper_installed": whisper_installed,
        "local_model_ready": model_ready,
        "transcription_note": model_note,
        "automatic_candidates": "transcription locale + score heuristique; aucun score viral garanti",
        "publication": "disabled",
    }


def analyze_source(data: dict) -> dict:
    if data.get("rights_confirmed") is not True:
        raise ValueError("Confirme les droits d'utilisation avant d'analyser cette vidéo.")
    source = _source_path(data.get("source_file", ""))
    language = str(data.get("language") or "fr").lower()
    if language not in LANGUAGES:
        raise ValueError("Langue de transcription non prise en charge.")
    metadata = _probe(source)
    key, source_hash = _cache_key(source, language)
    result = {
        "source_file": source.name,
        "source_sha256": source_hash,
        "metadata": metadata,
        "analysis_id": None,
        "transcription_available": False,
        "transcription_note": "",
        "candidates": [],
    }
    if not metadata["has_audio"]:
        result["transcription_note"] = "Aucune piste audio : utilise le mode manuel."
        return result
    try:
        cues = _load_cached_transcript(source, language, key)
        if cues is None:
            cues = _transcribe_source(source, language)
            _store_transcript(source, language, cues)
        result["analysis_id"] = key
        result["transcription_available"] = True
        result["candidates"] = suggest_clips(cues, metadata["duration_seconds"])
        result["transcript_segments"] = len(cues)
        if not result["candidates"]:
            result["transcription_note"] = "Transcription créée, mais aucune fenêtre de clip exploitable n'a été trouvée."
    except Exception as exc:
        result["transcription_note"] = f"{type(exc).__name__}: {str(exc)[:260]}"
    return result


def process_job(ctx: dict, folder: Path) -> str:
    if not ctx.get("rights_confirmed"):
        raise ValueError("Droits d'utilisation non confirmés : export interdit.")
    source = _source_path(ctx.get("source_file", ""))
    metadata = _probe(source)
    segments = ctx.get("clip_segments")
    if not segments:
        segments = [{"start": ctx.get("start", 0), "end": ctx.get("end", 10), "label": "Extrait manuel"}]
    segments = validate_segments(segments, metadata["duration_seconds"])
    ratio = str(ctx.get("clip_ratio") or "9:16")
    if ratio not in RATIOS:
        raise ValueError("Format de sortie invalide.")
    try:
        resolution = int(ctx.get("clip_resolution", 540))
    except (TypeError, ValueError):
        raise ValueError("Résolution de sortie invalide.")
    if resolution not in RESOLUTIONS:
        raise ValueError("Résolution autorisée : 540, 720 ou 1080.")
    subtitle_mode = str(ctx.get("clip_subtitles") or "none")
    if subtitle_mode not in {"none", "sidecar"}:
        raise ValueError("Mode de sous-titres invalide.")
    language = str(ctx.get("clip_language") or "fr").lower()
    if language not in LANGUAGES:
        raise ValueError("Langue de transcription non prise en charge.")

    dimensions = {
        "9:16": (resolution, round(resolution * 16 / 9)),
        "1:1": (resolution, resolution),
        "16:9": (round(resolution * 16 / 9), resolution),
    }
    width, height = dimensions[ratio]
    cues = None
    analysis_id = str(ctx.get("analysis_id") or "")
    if subtitle_mode == "sidecar":
        cues = _load_cached_transcript(source, language, analysis_id or None)
        if cues is None:
            cues = _transcribe_source(source, language)
            _store_transcript(source, language, cues)

    clips = []
    for index, segment in enumerate(segments, start=1):
        start, end = float(segment["start"]), float(segment["end"])
        duration = end - start
        filename = (
            "short_vertical.mp4"
            if len(segments) == 1 and ratio == "9:16" and resolution == 540
            else f"clip_{index:02d}.mp4"
        )
        output = folder / filename
        video_filter = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1"
        )
        encoded = resource_manager.run_video_encode(
            [
                "-ss", f"{start:.3f}", "-i", str(source),
                "-t", f"{duration:.3f}", "-vf", video_filter,
                "-map", "0:v:0", "-map", "0:a?",
            ],
            output,
            profile="clip",
            audio_args=["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"],
            timeout=600,
        )
        output_metadata = _probe(output)
        if (output_metadata["width"], output_metadata["height"]) != (width, height):
            raise RuntimeError(f"Contrôle de résolution échoué pour {filename}.")
        if abs(output_metadata["duration_seconds"] - duration) > max(1.5, duration * 0.05):
            raise RuntimeError(f"Contrôle de durée échoué pour {filename}.")
        subtitle_file = None
        if cues is not None:
            subtitle_text = _sidecar_srt(cues, start, end)
            if subtitle_text:
                subtitle_file = f"clip_{index:02d}.srt"
                (folder / subtitle_file).write_text(subtitle_text + "\n", encoding="utf-8")
        clips.append({
            "index": index,
            "label": segment.get("label") or f"Clip {index:02d}",
            "start": start,
            "end": end,
            "duration_seconds": round(output_metadata["duration_seconds"], 3),
            "file": filename,
            "subtitles_file": subtitle_file,
            "width": width,
            "height": height,
            "encoder": encoded["encoder"],
            "encoder_fallback_used": encoded["fallback_used"],
            "has_audio": output_metadata["has_audio"],
        })

    manifest = {
        "workflow": "clipping",
        "source_file": source.name,
        "source_sha256": _sha256(source),
        "source_metadata": metadata,
        "rights_confirmed_by_user": True,
        "format": ratio,
        "resolution": f"{width}x{height}",
        "subtitle_mode": subtitle_mode,
        "language": language,
        "candidate_method": "local Whisper transcript + heuristic ranking; not a virality prediction",
        "clips": clips,
        "publication": "MANUAL_APPROVAL_REQUIRED",
        "auto_publish": False,
        "external_actions": "NONE",
    }
    (folder / "clipping_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    ctx.setdefault("notes", []).append(
        f"{len(clips)} clip(s) exporté(s) en {ratio} ({width}x{height}); "
        "revue humaine requise, aucune publication automatique."
    )
    return "clipping_manifest.json"
