"""Local-only Production OS server. Python standard library, no cloud setup."""
from __future__ import annotations
import argparse
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import zipfile
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import engine
import engine_manager
import comfyui_bridge
import smart_router
import quota_monitor
import resource_manager
import piper_tts
import voice_studio
import stickman_worker
import agent_orchestrator
import mcp_registry
import runtime_registry
import skill_registry
import media_factory
import hybrid_video
import scene_director
import clipping_factory
from agents import AGENTS, LABELS, ROOT, WORKFLOW_STEPS, stickman_status

TOKEN = secrets.token_urlsafe(36)
MAX_UPLOAD = 300 * 1024 * 1024
ALLOWED_UPLOADS = {".mp4", ".mov", ".mkv", ".webm"}
ALLOWED_ARTIFACTS = engine.ARTIFACT_EXTENSIONS


class Handler(BaseHTTPRequestHandler):
    server_version = "ProductionOS/0.8"

    def log_message(self, fmt, *args):
        sys.stderr.write("[HTTP] " + fmt % args + "\n")

    def respond(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def send_blob(self, raw, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; media-src 'self' blob:")
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        return secrets.compare_digest(self.headers.get("X-Production-Token", ""), TOKEN)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            raw = (ROOT / "index.html").read_text(encoding="utf-8").replace("__PRODUCTION_TOKEN__", TOKEN).encode("utf-8")
            self.send_blob(raw, "text/html; charset=utf-8")
            return
        # Do not allow read APIs without session token.
        if not self.authorized():
            self.respond(403, {"error": "Jeton de session local manquant"})
            return
        if path == "/api/piper/test-audio":
            audio_path = piper_tts.test_audio_path()
            if not audio_path.is_file():
                self.respond(404, {"error": "Aucun WAV de test Piper. Lance d'abord le test vocal."})
                return
            self.send_blob(audio_path.read_bytes(), "audio/wav")
            return
        if path == "/api/voices/preview-audio":
            audio = voice_studio.ROOT / ".production_os_runtime" / "voice_studio_preview.wav"
            if not audio.is_file():
                return self.respond(404, {"error": "Aucun test vocal Voice Studio n'a été généré."})
            self.send_blob(audio.read_bytes(), "audio/wav")
            return
        if path == "/api/state":
            self.respond(200, {"jobs": engine.list_jobs(), "stats": engine.stats(),
                               "agents": [{"id": i, "name": n, "role": r} for i, n, r in AGENTS],
                               "workflows": LABELS, "ffmpeg_installed": shutil.which("ffmpeg") is not None,
                               "ollama_model": os.environ.get("OLLAMA_MODEL") or None,
                               "stickman": stickman_status(), "codex": stickman_worker.codex_status(),
                               "engines": engine_manager.get_engine_status(),
                               "engine_settings": engine_manager.get_settings(),
                               "routing_profiles": smart_router.route_snapshot(engine_manager.get_settings()),
                               "comfyui": comfyui_bridge.get_status(),
                               "engine_quotas": {
                                   key: quota_monitor.get_quota(key)
                                   for key in engine_manager.PROVIDERS
                               },
                               "resources": resource_manager.get_status(),
                               "resource_settings": resource_manager.get_settings(),
                               "clipping_factory": clipping_factory.get_status(),
                               "piper": piper_tts.get_status(),
                               "piper_settings": piper_tts.get_settings(),
                               "voice_studio": voice_studio.status(),
                               "voice_studio_settings": voice_studio.get_settings(),
                               "agent_runtimes": runtime_registry.get_status(),
                               "skills_registry": skill_registry.get_status(),
                               "mcp_registry": mcp_registry.get_status()})
            return
        if path == "/api/agents/registry":
            self.respond(200, {
                "runtimes": runtime_registry.get_status(refresh=True),
                "skills": skill_registry.get_status(refresh=True),
                "mcp": mcp_registry.get_status(refresh=True),
                "logical_agents": [{"id": i, "name": n, "role": r} for i, n, r in AGENTS],
            })
            return
        if path == "/api/agents/plan":
            params = parse_qs(urlsplit(self.path).query)
            workflow = params.get("workflow", [""])[0][:40]
            brief = params.get("brief", [""])[0][:1200]
            try:
                self.respond(200, agent_orchestrator.build_plan(workflow, brief))
            except ValueError as exc:
                self.respond(400, {"error": str(exc)[:250]})
            return
        if path == "/api/scene-director/jobs":
            self.respond(200, {"jobs": scene_director.list_jobs()[:50]})
            return
        if path == "/api/hybrid-video/jobs":
            self.respond(200, {"jobs": hybrid_video.list_jobs()})
            return
        hybrid_file = re.fullmatch(r"/api/hybrid-video/jobs/([0-9a-f]{12})/file", path)
        if hybrid_file:
            try:
                target = hybrid_video.final_path(hybrid_file.group(1))
            except (ValueError, OSError):
                target = None
            if not target:
                return self.respond(404, {"error": "Rendu indisponible"})
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Disposition", 'attachment; filename="final.mp4"')
            self.send_header("Content-Length", str(target.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with target.open("rb") as stream:
                shutil.copyfileobj(stream, self.wfile, length=256*1024)
            return
        if path == "/api/video-factory/status":
            self.respond(200, media_factory.get_status())
            return
        if path == "/api/video-factory/jobs":
            self.respond(200, {"jobs": media_factory.list_jobs(50)})
            return
        video_file_match = re.fullmatch(r"/api/video-factory/jobs/([0-9a-f]{12})/file", path)
        if video_file_match:
            target = media_factory.output_path(video_file_match.group(1))
            if not target:
                self.respond(404, {"error": "Vidéo indisponible"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
            self.send_header("Content-Length", str(target.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with target.open("rb") as video_file:
                shutil.copyfileobj(video_file, self.wfile, length=256 * 1024)
            return
        video_job_match = re.fullmatch(r"/api/video-factory/jobs/([0-9a-f]{12})", path)
        if video_job_match:
            job = media_factory.get_job(video_job_match.group(1))
            if not job:
                self.respond(404, {"error": "Mission vidéo introuvable"})
            else:
                self.respond(200, job)
            return
        if path == "/api/library":
            params = parse_qs(urlsplit(self.path).query)
            result = engine.list_library(
                query=params.get("q", [""])[0],
                workflow=params.get("workflow", [""])[0],
                kind=params.get("kind", [""])[0],
                status=params.get("status", [""])[0]
            )
            self.respond(200, result)
            return
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/export\.zip", path)
        if m:
            job_id = m.group(1)
            job = engine.get_job(job_id)
            folder = (ROOT / "outputs" / job_id).resolve()
            output_root = (ROOT / "outputs").resolve()
            if not job or folder.parent != output_root or not folder.is_dir():
                self.respond(404, {"error": "Production introuvable"})
                return
            artifacts = []
            for item in folder.rglob("*"):
                if not item.is_file() or item.is_symlink() or item.name.startswith(".") or item.suffix.lower() not in ALLOWED_ARTIFACTS:
                    continue
                resolved = item.resolve()
                if folder in resolved.parents:
                    artifacts.append((resolved, item.relative_to(folder).as_posix()))
            if not artifacts:
                self.respond(404, {"error": "Aucun livrable à exporter"})
                return
            with tempfile.TemporaryDirectory(prefix="production-os-export-") as temp_dir:
                archive = Path(temp_dir) / f"production-os-{job_id}.zip"
                with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                    for artifact, archive_name in artifacts:
                        bundle.write(artifact, arcname=archive_name)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="production-os-{job_id}.zip"')
                self.send_header("Content-Length", str(archive.stat().st_size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                with archive.open("rb") as source:
                    shutil.copyfileobj(source, self.wfile, length=256*1024)
            return
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})", path)
        if m:
            detail = engine.job_detail(m.group(1))
            if not detail:
                return self.respond(404, {"error": "Mission introuvable"})
            detail["stickman_worker"] = stickman_worker.get_status(m.group(1))
            return self.respond(200, detail)
        m = re.fullmatch(r"/api/files/([0-9a-f]{12})/([^/]+)", path)
        if m:
            job_id, filename = m.groups()
            filename = unquote(filename)
            root = (ROOT / "outputs" / job_id).resolve()
            relative = Path(filename)
            if relative.is_absolute() or any(part in {".", ".."} for part in relative.parts):
                self.respond(404, {"error": "Fichier indisponible"})
                return
            target = (root / relative).resolve()
            if not target.is_file() or root not in target.parents or target.suffix.lower() not in ALLOWED_ARTIFACTS:
                self.respond(404, {"error": "Fichier indisponible"})
                return
            typ = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            # SVG produced by this program but opening it in same origin is not necessary.
            if target.suffix.lower() == ".svg":
                typ = "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", typ)
            self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
            self.send_header("Content-Length", str(target.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with target.open("rb") as f:
                shutil.copyfileobj(f, self.wfile, length=256*1024)
            return
        self.respond(404, {"error": "Route inconnue"})

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.authorized():
            self.respond(403, {"error": "Jeton de session local manquant"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.respond(400, {"error": "Taille invalide"})
        if length < 1 or length > MAX_UPLOAD:
            return self.respond(413, {"error": "Fichier ou requête trop volumineux"})
        if path == "/api/scene-director/jobs":
            if length > 16000:
                return self.respond(413, {"error": "Mission trop volumineuse"})
            try:
                job = scene_director.create(json.loads(self.rfile.read(length)))
                return self.respond(202, job)
            except (ValueError, TypeError, OSError) as exc:
                return self.respond(400, {"error": str(exc)[:400]})
        director_action = re.fullmatch(r"/api/scene-director/jobs/([0-9a-f]{12})/(resume|replace)", path)
        if director_action:
            if length > 2000:
                return self.respond(413, {"error": "Requête trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                job_id, action = director_action.groups()
                if action == "resume":
                    scene_director.resume(job_id)
                else:
                    scene_director.replace_scene(job_id, data.get("old_id"), data.get("new_id"))
                return self.respond(200, scene_director.get(job_id))
            except (ValueError, TypeError, OSError) as exc:
                return self.respond(400, {"error": str(exc)[:400]})
        if path == "/api/hybrid-video/jobs":
            if length > 60000:
                return self.respond(413, {"error": "Mission trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                mission = hybrid_video.create_from_media(data)
                return self.respond(201, {"id": mission["id"], "status": "queued"})
            except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                return self.respond(400, {"error": str(exc)[:400]})
        hybrid_start = re.fullmatch(r"/api/hybrid-video/jobs/([0-9a-f]{12})/run", path)
        if hybrid_start:
            if length > 1000:
                return self.respond(413, {"error": "Requête trop volumineuse"})
            self.rfile.read(length)
            try:
                hybrid_video.start(hybrid_start.group(1))
                return self.respond(202, {"id": hybrid_start.group(1), "status": "accepted"})
            except (ValueError, OSError) as exc:
                return self.respond(400, {"error": str(exc)[:400]})
        if path == "/api/video-factory/reference":
            if length > media_factory.MAX_REFERENCE_BYTES:
                return self.respond(413, {"error": "Image de référence limitée à 12 Mo"})
            try:
                result = media_factory.save_reference_image(
                    self.headers.get("X-Filename", "reference.png"), self.rfile, length
                )
                return self.respond(201, result)
            except (ValueError, OSError) as exc:
                return self.respond(400, {"error": str(exc)[:300]})
        if path == "/api/video-factory/jobs":
            if length > 20_000:
                return self.respond(413, {"error": "Brief vidéo trop volumineux"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                count = data.pop("count", 1)
                jobs = media_factory.create_jobs(data, count)
                return self.respond(202, {"jobs": jobs, "message": "Générations ajoutées à la file locale."})
            except (ValueError, TypeError) as exc:
                return self.respond(400, {"error": str(exc)[:500]})
        video_retry_match = re.fullmatch(r"/api/video-factory/jobs/([0-9a-f]{12})/retry", path)
        if video_retry_match:
            if length > 1000:
                return self.respond(413, {"error": "Requête de relance trop volumineuse"})
            try:
                if length:
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError("Objet JSON attendu")
                job = media_factory.retry_job(video_retry_match.group(1))
                return self.respond(202, {"job": job, "message": "Nouvelle génération ajoutée à la file."})
            except (ValueError, TypeError) as exc:
                return self.respond(400, {"error": str(exc)[:400]})
        if path == "/api/voices/settings":
            if length > 4000:
                return self.respond(413, {"error": "Configuration vocale trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                self.respond(200, {"settings": voice_studio.save_settings(data),
                                   "voice_studio": voice_studio.status()})
            except (ValueError, TypeError) as exc:
                self.respond(400, {"error": str(exc)[:350]})
            return
        if path == "/api/voices/test":
            if length > 2000:
                return self.respond(413, {"error": "Texte de test trop volumineux"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                text = data.get("text", "")
                provider = data.get("provider", "")
                approved = data.get("authorize_cloud_charge") is True
                self.respond(200, {"result": voice_studio.generate_preview(
                    text, provider, authorize_cloud_charge=approved
                )})
            except (ValueError, TypeError, voice_studio.VoiceError) as exc:
                self.respond(400, {"error": str(exc)[:500]})
            return
        voice_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/voice/generate", path)
        if voice_match:
            if length > 1500:
                return self.respond(413, {"error": "Demande vocale trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                result = voice_studio.generate_for_job(
                    voice_match.group(1),
                    authorize_cloud_charge=data.get("authorize_cloud_charge") is True,
                )
                self.respond(200, {"result": result, "id": voice_match.group(1)})
            except (ValueError, TypeError, voice_studio.VoiceError) as exc:
                self.respond(400, {"error": str(exc)[:500]})
            return
        if path == "/api/piper/settings":
            if length > 5000:
                return self.respond(413, {"error": "Configuration Piper trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                settings = piper_tts.save_settings(data)
                self.respond(200, {"settings": settings, "piper": piper_tts.get_status(refresh=True)})
            except (ValueError, TypeError) as exc:
                self.respond(400, {"error": str(exc)[:250]})
            return
        if path == "/api/piper/test":
            if length > 2000:
                return self.respond(413, {"error": "Texte de test Piper trop volumineux"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                text = data.get("text", "")
                if not isinstance(text, str) or len(text) > 600:
                    raise ValueError("Le texte de test doit rester sous 600 caractères.")
                result = piper_tts.generate_test_audio(text or None)
                self.respond(200, {"result": result, "piper": piper_tts.get_status(refresh=True)})
            except (ValueError, TypeError, piper_tts.PiperError) as exc:
                self.respond(400, {"error": str(exc)[:500]})
            return
        if path == "/api/resources/settings":
            if length > 4000:
                return self.respond(413, {"error": "Configuration matérielle trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                settings = resource_manager.save_settings(data)
                self.respond(200, {
                    "settings": settings,
                    "resources": resource_manager.get_status(refresh=True),
                })
            except (ValueError, TypeError) as exc:
                self.respond(400, {"error": str(exc)[:300]})
            return
        if path == "/api/engines/custom":
            if length > 10000:
                return self.respond(413, {"error": "Configuration du moteur trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                saved = engine_manager.add_custom_engine(data)
                engines = engine_manager.get_engine_status(refresh=True)
                settings = engine_manager.get_settings()
                self.respond(201, {
                    "custom_engine": saved,
                    "engines": engines,
                    "settings": settings,
                    "routing_profiles": smart_router.route_snapshot(settings),
                    "quotas": {key: quota_monitor.get_quota(key) for key in engine_manager.PROVIDERS},
                })
            except (ValueError, TypeError, OSError) as exc:
                self.respond(400, {"error": str(exc)[:350]})
            return
        if path == "/api/engines/custom/delete":
            if length > 2000:
                return self.respond(413, {"error": "Requête trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                engine_manager.delete_custom_engine(data.get("id", ""))
                engines = engine_manager.get_engine_status(refresh=True)
                settings = engine_manager.get_settings()
                self.respond(200, {
                    "engines": engines,
                    "settings": settings,
                    "routing_profiles": smart_router.route_snapshot(settings),
                    "quotas": {key: quota_monitor.get_quota(key) for key in engine_manager.PROVIDERS},
                })
            except (ValueError, TypeError, OSError) as exc:
                self.respond(400, {"error": str(exc)[:350]})
            return
        if path == "/api/engines/settings":
            if length > 8000:
                return self.respond(413, {"error": "Configuration des moteurs trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                settings = engine_manager.save_settings(data)
                self.respond(200, {
                    "settings": settings,
                    "engines": engine_manager.get_engine_status(refresh=True),
                    "routing_profiles": smart_router.route_snapshot(settings),
                    "quotas": {key: quota_monitor.get_quota(key) for key in engine_manager.PROVIDERS}
                })
            except (ValueError, TypeError) as exc:
                self.respond(400, {"error": str(exc)[:250]})
            return
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/stickman/(start|resume)", path)
        if m:
            if length > 2000:
                return self.respond(413, {"error": "Requête worker trop volumineuse"})
            try:
                body = self.rfile.read(length)
                if body:
                    data = json.loads(body)
                    if not isinstance(data, dict):
                        raise ValueError("Objet JSON attendu")
                result = stickman_worker.start_worker(m.group(1), m.group(2))
                return self.respond(202, result)
            except (ValueError, TypeError) as exc:
                return self.respond(400, {"error": str(exc)[:250]})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/decision", path)
        if m:
            if length > 5000:
                return self.respond(413, {"error": "Décision trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                decision = engine.decide_job(
                    m.group(1),
                    data.get("action", ""),
                    data.get("note", ""),
                    data.get("target_agent", "orchestrator")
                )
                if decision["action"] == "approve_preview":
                    try:
                        worker_result = stickman_worker.start_worker(m.group(1), "resume")
                        return self.respond(202, {
                            **decision,
                            "worker": worker_result,
                            "message": "Aperçu approuvé. Codex reprend automatiquement le rendu complet ; aucune publication n'est déclenchée."
                        })
                    except ValueError as exc:
                        return self.respond(200, {
                            **decision,
                            "worker_error": str(exc),
                            "message": "Aperçu approuvé et rendu autorisé. La reprise automatique n'a pas démarré : " + str(exc) + ". Tu peux réessayer depuis le panneau Stickman."
                        })
                if decision["action"] == "request_changes":
                    revision_id = engine.revise_job(m.group(1))
                    engine.run_async(revision_id)
                    return self.respond(202, {
                        **decision,
                        "revision_job_id": revision_id,
                        "revision_status": "queued",
                        "message": "La correction a été transmise à l'agent choisi ; une nouvelle mission a été créée."
                    })
                message = ("Aperçu Stickman approuvé. Le rendu complet est autorisé ; la mission attend le retour de l'agent."
                           if decision["action"] == "approve_preview"
                           else "Décision enregistrée. Aucune publication externe n'a été déclenchée.")
                return self.respond(200, {**decision, "message": message})
            except (ValueError, TypeError) as exc:
                return self.respond(400, {"error": str(exc)[:250]})
        if path == "/api/clipping/analyze":
            if length > 12000:
                return self.respond(413, {"error": "Requête d'analyse trop volumineuse"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                result = clipping_factory.analyze_source(data)
                return self.respond(200, result)
            except (ValueError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                return self.respond(400, {"error": str(exc)[:500]})
        if path == "/api/upload":
            original = Path(self.headers.get("X-Filename", "video.mp4")).name
            suffix = Path(original).suffix.lower()
            if suffix not in ALLOWED_UPLOADS:
                return self.respond(400, {"error": "Vidéo attendue : MP4, MOV, MKV ou WebM"})
            filename = uuid.uuid4().hex[:10] + suffix
            target = ROOT / "inbox" / filename
            try:
                with target.open("wb") as f:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(1024*1024, remaining))
                        if not chunk:
                            raise IOError("Téléversement incomplet")
                        f.write(chunk)
                        remaining -= len(chunk)
                self.respond(201, {"source_file": filename, "bytes": length})
            except OSError as exc:
                target.unlink(missing_ok=True)
                self.respond(400, {"error": str(exc)[:200]})
            return
        if path == "/api/jobs":
            if length > 20_000:
                return self.respond(413, {"error": "Brief trop volumineux"})
            try:
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Objet JSON attendu")
                job_id = engine.new_job(data)
                engine.run_async(job_id)
                self.respond(201, {"id": job_id, "status": "queued"})
            except (ValueError, TypeError) as exc:
                self.respond(400, {"error": str(exc)[:200]})
            return
        self.respond(404, {"error": "Route inconnue"})


def make_demo_video():
    if not shutil.which("ffmpeg"):
        raise RuntimeError("Installez FFmpeg pour créer une vidéo de démonstration")
    path = ROOT / "inbox" / "source_demo.mp4"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=24", "-t", "12", "-c:v", "libx264",
                    "-crf", "34", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=120)
    return path


def main():
    parser = argparse.ArgumentParser(description="Production OS MVP — 12 agents, local-first, multi-engine")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--demo", action="store_true", help="Créer trois missions de démonstration")
    parser.add_argument("--demo-video", action="store_true", help="Créer une source vidéo synthétique pour tester Clipping")
    args = parser.parse_args()
    engine.init()
    media_factory.start_worker()
    scene_director.start_worker()
    if args.demo_video:
        print("Vidéo synthétique disponible :", make_demo_video())
    if args.demo:
        for typ, brief in [("clogz", "Campagne pour les sabots Spider-Man"),
                           ("kdp", "Guide débutant de gestion du budget personnel"),
                           ("youtube", "Comprendre comment fonctionne la valorisation DCF")]:
            id_ = engine.new_job({"workflow": typ, "brief": brief})
            engine.run_job(id_)
            print(f"Démo {typ}: {id_}")
    if not (1 <= args.port <= 65535):
        parser.error("Port invalide")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Production OS démarré : http://127.0.0.1:{args.port}")
    print("Serveur local uniquement. Les moteurs cloud utilisent les sessions CLI déjà authentifiées ; aucune publication automatique.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur.")
    finally:
        scene_director.stop_worker()
        media_factory.stop_worker()
        server.server_close()


if __name__ == "__main__":
    main()
