import json
import re
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import engine
import agents
import clipping_factory
import stickman_bridge
import stickman_worker
import engine_manager
import resource_manager
import quota_monitor
import piper_tts
import voice_studio
import viral_storyboard
from unittest import mock


class ProductionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="production-os-test-")
        cls.old = (engine.ROOT, engine.DB, agents.ROOT, app.ROOT, engine_manager.ROOT, piper_tts.ROOT, resource_manager.ROOT, clipping_factory.ROOT)
        root = Path(cls.tmp.name)
        (root / "knowledge").mkdir()
        (root / "samples").mkdir()
        (root / "inbox").mkdir()
        (root / "outputs").mkdir()
        source = Path(__file__).resolve().parents[1]
        for file in (source / "knowledge").glob("*.md"):
            shutil.copy2(file, root / "knowledge" / file.name)
        shutil.copy2(source / "samples" / "clogz_catalog_demo.csv", root / "samples" / "clogz_catalog_demo.csv")
        engine.ROOT, agents.ROOT, app.ROOT, engine_manager.ROOT, piper_tts.ROOT, resource_manager.ROOT, clipping_factory.ROOT = root, root, root, root, root, root, root
        engine.DB = root / "test.sqlite3"
        engine_manager.invalidate_status_cache()
        piper_tts.invalidate_status_cache()
        resource_manager.invalidate_status_cache()
        engine.init()

    @classmethod
    def tearDownClass(cls):
        engine.ROOT, engine.DB, agents.ROOT, app.ROOT, engine_manager.ROOT, piper_tts.ROOT, resource_manager.ROOT, clipping_factory.ROOT = cls.old
        engine_manager.invalidate_status_cache()
        piper_tts.invalidate_status_cache()
        resource_manager.invalidate_status_cache()
        cls.tmp.cleanup()

    def launch(self, workflow, brief="Exemple de production contrôlée", **kwargs):
        job_id = engine.new_job({"workflow": workflow, "brief": brief, **kwargs})
        if workflow == "youtube":
            with mock.patch.object(piper_tts, "get_status", return_value={
                "ready": False, "note": "Piper absent dans les tests unitaires"
            }):
                engine.run_job(job_id)
        else:
            engine.run_job(job_id)
        return engine.job_detail(job_id)


    def test_dashboard_javascript_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js non installé")
        source = Path(__file__).resolve().parents[1] / "index.html"
        html = source.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
        self.assertTrue(scripts, "Aucun script JavaScript trouvé dans le dashboard")
        with tempfile.TemporaryDirectory(prefix="production-os-js-test-") as temp_dir:
            script = Path(temp_dir) / "dashboard.js"
            script.write_text("\n\n".join(scripts), encoding="utf-8")
            result = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_twelve_roles_registered(self):
        self.assertEqual(len(agents.AGENTS), 12)
        self.assertEqual(set(agents.HANDLERS), set(i for i, *_ in agents.AGENTS) - {"orchestrator"})

    def test_clogz_campaign(self):
        task = self.launch("clogz", "Promouvoir des chaussures confortables")
        self.assertEqual(task["status"], "awaiting_approval")
        files = {f["name"] for f in task["files"]}
        self.assertTrue({"visual.svg", "customer_reply_draft.md", "shopify_offline_audit.json", "publishing_manifest.json", "qa_report.json"}.issubset(files))
        folder = engine.ROOT / "outputs" / task["id"]
        audit = json.loads((folder / "shopify_offline_audit.json").read_text())
        self.assertFalse(audit["live_shopify_connected"])
        self.assertFalse(json.loads((folder / "publishing_manifest.json").read_text())["auto_publish"])
        self.assertFalse(json.loads((folder / "qa_report.json").read_text())["publication_ready"])

    def test_kdp_outline_only(self):
        task = self.launch("kdp", "Livre sur les finances personnelles")
        self.assertEqual(task["status"], "awaiting_approval")
        folder = engine.ROOT / "outputs" / task["id"]
        data = json.loads((folder / "kdp_metadata_draft.json").read_text())
        self.assertEqual(data["amazon_submission"], "NOT_READY")

    def test_piper_legacy_disabled_setting_is_enabled_once_on_upgrade(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / ".production_os_piper.json"
            config.write_text(json.dumps({
                "enabled": False, "voice": "fr_FR-siwis-medium",
                "python_path": "", "voice_dir": "", "sentence_silence": 0.18
            }), encoding="utf-8")
            with mock.patch.object(piper_tts, "settings_path", return_value=config):
                settings = piper_tts.get_settings()
            self.assertTrue(settings["enabled"])
            migrated = json.loads(config.read_text(encoding="utf-8"))
            self.assertTrue(migrated["enabled"])
            self.assertEqual(migrated["settings_schema_version"], 1)

    def test_piper_future_explicit_disabled_setting_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / ".production_os_piper.json"
            config.write_text(json.dumps({
                "enabled": False, "voice": "fr_FR-siwis-medium",
                "python_path": "", "voice_dir": "", "sentence_silence": 0.18,
                "settings_schema_version": 1
            }), encoding="utf-8")
            with mock.patch.object(piper_tts, "settings_path", return_value=config):
                settings = piper_tts.get_settings()
            self.assertFalse(settings["enabled"])

    def test_piper_blocks_english_content_until_an_english_voice_is_configured(self):
        folder = Path(engine.ROOT) / "outputs" / "piper-english"
        folder.mkdir(parents=True)
        (folder / "content.md").write_text(
            "## Voix off intégrale\nToday we explain compound interest.\n",
            encoding="utf-8"
        )
        with mock.patch.object(piper_tts, "get_settings", return_value={"voice": "fr_FR-siwis-medium"}):
            result = piper_tts.prepare_job_narration(folder, {"language": "en"})
        self.assertFalse(result["ready"])
        self.assertIn("voix française", result["note"])
        self.assertFalse((folder / "narration.wav").exists())

    def test_piper_rejects_voice_without_verified_attribution(self):
        with self.assertRaises(ValueError):
            piper_tts.save_settings({
                "enabled": True, "voice": "en_US-lessac-medium",
                "python_path": "", "voice_dir": "", "sentence_silence": 0.18
            })

    def test_piper_extracts_spoken_voiceover_section(self):
        source = (
            "# Script\n\n## Accroche\nUne question.\n\n"
            "## Voix off intégrale (à lire mot pour mot)\n"
            "Aujourd'hui, **nous expliquons** les intérêts composés.\n\n"
            "## Sources\nNe pas lire cette partie.\n"
        )
        self.assertEqual(
            piper_tts.extract_voiceover(source),
            "Aujourd'hui, nous expliquons les intérêts composés."
        )

    def test_piper_creates_clear_blocker_when_runtime_is_missing(self):
        folder = Path(engine.ROOT) / "outputs" / "piper-blocker"
        folder.mkdir(parents=True)
        (folder / "content.md").write_text(
            "## Voix off intégrale\nBienvenue sur Brain to Billions. Voici notre sujet.\n",
            encoding="utf-8"
        )
        with mock.patch.object(piper_tts, "get_settings", return_value={"voice": "fr_FR-siwis-medium"}), \
             mock.patch.object(piper_tts, "get_status", return_value={
                 "ready": False, "note": "Piper absent"
             }):
            result = piper_tts.prepare_job_narration(folder, {"stickman_duration": 60, "brief": "Expliquer l’inflation du train de vie"})
        self.assertFalse(result["ready"])
        self.assertTrue((folder / "narration.md").is_file())
        self.assertTrue((folder / "narration_blocker.md").is_file())
        self.assertFalse((folder / "narration.wav").exists())

    def test_piper_repairs_generic_voiceover_for_lifestyle_inflation(self):
        source = (
            "## Voix off (brouillon)\nAujourd'hui, nous allons comprendre : "
            "MISSION TEST — BRAIN TO BILLIONS.\n"
        )
        spoken, provenance, error = piper_tts._narration_source(
            source, {"brief": "Pourquoi l'inflation du train de vie absorbe les augmentations ?"}
        )
        self.assertIsNone(error)
        self.assertEqual(provenance, "curated_brain_to_billions_pilot")
        self.assertIn("dépense", spoken)
        self.assertNotIn("MISSION TEST", spoken)
        self.assertGreater(len(spoken.split()), 105)

    def test_piper_rejects_unrelated_generic_voiceover(self):
        source = "## Voix off\nAujourd'hui, nous allons comprendre : MISSION TEST.\n"
        spoken, provenance, error = piper_tts._narration_source(source, {"brief": "Les obligations d'État"})
        self.assertEqual(spoken, "")
        self.assertEqual(provenance, "blocked")
        self.assertIn("générique", error)

    def test_piper_rejects_audio_shorter_than_20_second_preview(self):
        folder = Path(engine.ROOT) / "outputs" / "piper-too-short"
        folder.mkdir(parents=True)
        (folder / "content.md").write_text(
            "## Voix off intégrale\nCe brouillon est incomplet.\n",
            encoding="utf-8"
        )
        settings = {"voice": "fr_FR-siwis-medium", "sentence_silence": 0.18}
        with mock.patch.object(piper_tts, "get_settings", return_value=settings), \
             mock.patch.object(piper_tts, "get_status", return_value={"ready": True}), \
             mock.patch.object(piper_tts, "synthesize_to_wav", return_value={
                 "duration_seconds": 7.4, "voice": settings["voice"]
             }):
            result = piper_tts.prepare_job_narration(folder, {
                "brief": "Pourquoi l'inflation du train de vie absorbe les augmentations ?",
                "stickman_duration": 60
            })
        self.assertFalse(result["ready"])
        self.assertIn("trop court", result["note"])
        self.assertTrue((folder / "narration_blocker.md").is_file())

    def test_piper_generates_and_stages_same_voice_wav(self):
        folder = Path(engine.ROOT) / "outputs" / "piper-ready"
        project = folder / "stickman_project"
        project.mkdir(parents=True)
        (folder / "content.md").write_text(
            "## Voix off intégrale\nBienvenue sur Brain to Billions. Nous parlons de création de richesse.\n",
            encoding="utf-8"
        )
        (folder / "stickman_request.md").write_text(
            "## Blocage narration — Piper requis\nAncien diagnostic Piper absent.\n\n## Consigne d'exécution\nCréer l'aperçu.",
            encoding="utf-8"
        )
        (folder / "stickman_job.json").write_text(
            json.dumps({"narration_ready": False}), encoding="utf-8"
        )
        settings = {"voice": "fr_FR-siwis-medium", "sentence_silence": 0.18}
        status = {"ready": True, "python_path": "python.exe", "voice_dir": "C:/voices"}
        def fake_synthesis(text, output_path, selected):
            with wave.open(str(output_path), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(22050)
                audio.writeframes(bytes(22050 * 2 * 22))
            return {"file": "narration.wav", "duration_seconds": 22.0, "sample_rate": 22050,
                    "size_bytes": output_path.stat().st_size, "voice": selected["voice"]}
        with mock.patch.object(piper_tts, "get_settings", return_value=settings), \
             mock.patch.object(piper_tts, "get_status", return_value=status), \
             mock.patch.object(piper_tts, "synthesize_to_wav", side_effect=fake_synthesis):
            result = piper_tts.prepare_job_narration(folder, {"stickman_duration": 60, "brief": "Comprendre l’inflation du train de vie"})
        staged = project / "assets" / "audio" / "narration.wav"
        self.assertTrue(result["ready"])
        self.assertEqual(result["voice"], "fr_FR-siwis-medium")
        self.assertTrue((folder / "narration.wav").is_file())
        self.assertTrue(staged.is_file())
        self.assertTrue((folder / "voice_attribution.md").is_file())
        metadata = json.loads((folder / "narration_metadata.json").read_text(encoding="utf-8"))
        self.assertIn("CC BY 4.0", metadata["voice_license"])
        self.assertEqual(metadata["model_repository_license"], "MIT")
        request = (folder / "stickman_request.md").read_text(encoding="utf-8")
        self.assertIn("Narration obligatoire — Piper local", request)
        self.assertNotIn("Blocage narration — Piper requis", request)
        manifest = json.loads((folder / "stickman_job.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["narration_ready"])

    def test_viral_timeline_contract_and_voiceover(self):
        data = viral_storyboard.load_template("brain_to_billions_lifestyle_inflation")
        report = viral_storyboard.validate_timeline(data)
        self.assertEqual(report["scenes"], 15)
        self.assertEqual(report["duration_seconds"], 35)
        self.assertTrue(report["requires_word_timestamps"])
        self.assertFalse(report["audio_rendered"])
        self.assertFalse(report["video_rendered"])
        self.assertEqual(data["metadata"]["voice_provider"], "ElevenLabs")
        self.assertEqual(data["scenes"][0]["narrative_phase"], "HOOK")
        self.assertEqual(data["scenes"][-1]["seamless_loop_to_scene_id"], 1)

    def test_viral_timeline_rejects_invalid_scene_and_missing_trigger(self):
        from copy import deepcopy
        payload = viral_storyboard.load_template("brain_to_billions_lifestyle_inflation")
        wrong = deepcopy(payload)
        wrong["scenes"][3]["visual_elements"][0]["trigger_word"] = "mot-inexistant"
        with self.assertRaises(ValueError):
            viral_storyboard.validate_timeline(wrong)
        wrong = deepcopy(payload)
        wrong["scenes"][2]["end_time_s"] = 9.5
        with self.assertRaises(ValueError):
            viral_storyboard.validate_timeline(wrong)

    def test_viral_timeline_rejects_unknown_and_non_youtube_template(self):
        with self.assertRaises(ValueError):
            viral_storyboard.load_template("../../secrets")
        with self.assertRaises(ValueError):
            engine.new_job({
                "workflow": "clogz", "brief": "Campagne test",
                "viral_template": "brain_to_billions_lifestyle_inflation"
            })

    def test_viral_template_staged_into_youtube_mission_without_paid_tts(self):
        with mock.patch.object(piper_tts, "prepare_job_narration", side_effect=AssertionError("Do not generate Piper for ElevenLabs preset")):
            task = self.launch(
                "youtube", "L'inflation du train de vie : pourquoi gagner plus ne rend pas riche",
                stickman_duration=60, viral_template="brain_to_billions_lifestyle_inflation"
            )
        self.assertEqual(task["status"], "awaiting_external")
        self.assertEqual(task["viral_template"], "brain_to_billions_lifestyle_inflation")
        self.assertEqual(task["stickman_duration"], 35)
        folder = engine.ROOT / "outputs" / task["id"]
        full = json.loads((folder / "viral_timeline.json").read_text(encoding="utf-8"))
        copy = json.loads((folder / "storyboard.json").read_text(encoding="utf-8"))
        self.assertEqual(copy, full)
        self.assertEqual(len(full["scenes"]), 15)
        self.assertTrue((folder / "viral_voiceover.txt").is_file())
        self.assertFalse((folder / "narration.wav").exists())
        report = json.loads((folder / "viral_timeline_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["render_status"], "not_rendered")
        self.assertEqual(report["voice_status"], "not_generated")
        manifest = json.loads((folder / "stickman_job.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["narration_provider"], "elevenlabs_pending")
        self.assertFalse(manifest["narration_ready"])
        request = (folder / "stickman_request.md").read_text(encoding="utf-8")
        self.assertIn("viral_timeline.json", request)
        self.assertIn("Ne lance pas Piper Siwis", request)
        with self.assertRaisesRegex(ValueError, "elevenlabs"):
            stickman_worker.start_worker(task["id"], "start")

    def test_voice_studio_validates_settings_and_never_persists_secret(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "voice.json"
            with mock.patch.object(voice_studio, "settings_path", return_value=file):
                current = voice_studio.save_settings({
                    "provider": "qwen3_local", "qwen_speaker": "Uncle_Fu",
                    "qwen_style": "Warm male podcast narrator.",
                    "elevenlabs_voice_id": "JBFqnCBsd6RMkjVDRZzb"
                })
                self.assertEqual(current["provider"], "qwen3_local")
                self.assertNotIn("api_key", file.read_text(encoding="utf-8"))
                with self.assertRaises(ValueError):
                    voice_studio.save_settings({"provider": "invalid"})

    def test_voice_studio_cannot_call_elevenlabs_without_explicit_consent(self):
        with mock.patch.dict(__import__("os").environ, {
            "ELEVENLABS_API_KEY": "test-secret-never-shared"
        }), mock.patch.object(voice_studio.urllib.request, "urlopen",
                             side_effect=AssertionError("No request permitted")):
            with self.assertRaisesRegex(voice_studio.VoiceError, "Autorisation explicite"):
                voice_studio._elevenlabs_audio(
                    "Bienvenue dans Brain to Billions.", voice_id="JBFqnCBsd6RMkjVDRZzb",
                    allow_charge=False
                )

    def test_voice_studio_real_character_alignment_maps_viral_triggers(self):
        timeline = viral_storyboard.load_template("brain_to_billions_lifestyle_inflation")
        spoken = " ".join(s["voiceover_text"] for s in timeline["scenes"])
        chars = list(spoken)
        alignment = {
            "characters": chars,
            "character_start_times_seconds": [i * 0.025 for i in range(len(chars))],
            "character_end_times_seconds": [(i + 1) * 0.025 for i in range(len(chars))],
        }
        words = voice_studio._word_alignments(spoken, alignment)
        events = voice_studio._trigger_timestamps(timeline, words)
        self.assertTrue(words)
        self.assertEqual(len(events), sum(len(s["visual_elements"]) for s in timeline["scenes"]))
        self.assertTrue(all(e["lead_in_ms"] == -100 for e in events))
        self.assertTrue(all(e["event_time_s"] >= 0 for e in events))

    def test_voice_studio_qwen_respects_memory_guard(self):
        with mock.patch.object(voice_studio, "qwen_python", return_value=sys.executable), \
             mock.patch.object(voice_studio, "available_ram_gb", return_value=1.8), \
             mock.patch.object(voice_studio.subprocess, "run",
                               side_effect=AssertionError("No model must load with low RAM")):
            with self.assertRaisesRegex(voice_studio.VoiceError, "RAM insuffisante"):
                voice_studio._local_qwen(
                    "Ceci est un test de la voix masculine de podcast.",
                    Path(engine.ROOT) / "outputs" / "preview.wav", "Uncle_Fu", "Warm"
                )

    def test_mission_qwen_selects_male_voice_without_generating_piper(self):
        with mock.patch.object(piper_tts, "prepare_job_narration",
                               side_effect=AssertionError("No Piper fallback permitted")):
            task = self.launch("youtube", "Pourquoi la dette personnelle augmente ?",
                               voice_provider="qwen3_local")
        folder = engine.ROOT / "outputs" / task["id"]
        self.assertEqual(task["voice_provider"], "qwen3_local")
        self.assertTrue((folder / "voice_request.json").is_file())
        self.assertFalse((folder / "narration.wav").exists())
        with self.assertRaisesRegex(ValueError, "qwen3_local"):
            stickman_worker.start_worker(task["id"], "start")

    def test_piper_pierre_voice_uses_male_speaker_one(self):
        with tempfile.TemporaryDirectory() as temp:
            wav_path = Path(temp) / "pierre.wav"
            commands = []
            def synth(command, **kwargs):
                commands.append(command)
                with wave.open(str(wav_path), "wb") as f:
                    f.setnchannels(1)
                    f.setsampwidth(2)
                    f.setframerate(22050)
                    f.writeframes(bytes(22050 * 2))
                return mock.Mock(returncode=0, stdout="", stderr="")
            settings = {"voice": "fr_FR-upmc-medium", "sentence_silence": 0.18}
            with mock.patch.object(piper_tts, "get_status", return_value={
                "ready": True, "python_path": sys.executable, "voice_dir": temp
            }), mock.patch.object(piper_tts.subprocess, "run", side_effect=synth):
                result = piper_tts.synthesize_to_wav(
                    "Bienvenue dans notre podcast sur les finances.", wav_path, settings
                )
            self.assertEqual(result["voice"], "fr_FR-upmc-medium")
            self.assertIn("--speaker", commands[0])
            self.assertEqual(commands[0][commands[0].index("--speaker") + 1], "1")

    def test_elevenlabs_alignment_builds_audio_job_without_live_api(self):
        task = self.launch(
            "youtube", "L'inflation du train de vie",
            stickman_duration=35, viral_template="brain_to_billions_lifestyle_inflation"
        )
        folder = engine.ROOT / "outputs" / task["id"]
        script = (folder / "viral_voiceover.txt").read_text(encoding="utf-8").strip()
        rate = 35 / len(script)
        alignment = {
            "characters": list(script),
            "character_start_times_seconds": [i * rate for i in range(len(script))],
            "character_end_times_seconds": [(i + 1) * rate for i in range(len(script))],
        }
        times = voice_studio._word_alignments(script, alignment)
        settings = {"provider": "elevenlabs", "elevenlabs_voice_id": "JBFqnCBsd6RMkjVDRZzb",
                    "qwen_speaker": "Uncle_Fu", "qwen_style": "Warm"}
        def fake_convert(_mp3, wav):
            with wave.open(str(wav), "wb") as f:
                f.setnchannels(1)
                f.setsampwidth(2)
                f.setframerate(8000)
                f.writeframes(bytes(8000 * 35 * 2))
        with mock.patch.object(voice_studio, "get_settings", return_value=settings), \
             mock.patch.object(voice_studio.shutil, "which", return_value="ffmpeg"), \
             mock.patch.object(voice_studio, "_elevenlabs_audio", return_value=(b"mock_mp3", times)) as api, \
             mock.patch.object(voice_studio, "_convert_mp3_to_wav", side_effect=fake_convert):
            meta = voice_studio.generate_for_job(task["id"], authorize_cloud_charge=True)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(meta["provider"], "elevenlabs")
        self.assertTrue(meta["has_real_word_timestamps"])
        self.assertFalse(meta["timing_review_required"])
        self.assertTrue((folder / "narration.wav").is_file())
        self.assertTrue((folder / "visual_trigger_timestamps.json").is_file())
        self.assertTrue((folder / "viral_subtitles.srt").is_file())
        subtitles = json.loads((folder / "dynamic_subtitle_timestamps.json").read_text(encoding="utf-8"))["cues"]
        self.assertGreater(len(subtitles), 15)
        self.assertTrue(all(cue["highlight_color"] == "#D4A359" for cue in subtitles))
        self.assertEqual(subtitles[0]["text"], "Tu gagnes plus.")
        self.assertEqual(
            stickman_worker._ensure_narration(folder, {"voice_provider": "elevenlabs",
                                                       "viral_template": "brain_to_billions_lifestyle_inflation"},
                                              "start")["provider"],
            "elevenlabs"
        )

    def test_youtube_storyboard(self):
        task = self.launch("youtube", "Comprendre le DCF")
        self.assertEqual(task["status"], "awaiting_external")
        folder = engine.ROOT / "outputs" / task["id"]
        data = json.loads((folder / "storyboard.json").read_text())
        self.assertFalse(data["requires_original_footage"])
        self.assertEqual(data["type"], "stickman_handoff")
        self.assertTrue((folder / "stickman_request.md").is_file())
        self.assertTrue((folder / "stickman_job.json").is_file())
        self.assertTrue((folder / "stickman_runtime_status.json").is_file())
        self.assertFalse((folder / "narration.md").is_file())
        self.assertTrue((folder / "narration_blocker.md").is_file())
        self.assertFalse((folder / "narration.wav").exists())
        self.assertIn("Piper", (folder / "stickman_request.md").read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            engine.decide_job(task["id"], "approve", "Approbation prématurée")


    def test_stickman_worker_can_be_started_from_dashboard(self):
        task = self.launch("youtube", "Comprendre la valorisation d'une entreprise")
        with mock.patch.object(piper_tts, "ensure_job_narration", return_value={"ready": True}), \
             mock.patch.object(engine_manager, "get_settings", return_value={
            "primary": "codex", "fallbacks": ["antigravity", "ollama"],
            "auto_fallback": True, "ollama_model": ""
        }), mock.patch.object(engine_manager, "get_engine_status", return_value={
            "codex": {"ready": True}, "antigravity": {"ready": False},
            "ollama": {"ready": False, "agent_ready": False}
        }), mock.patch.object(agents, "stickman_status", return_value={"runtime_ready": True}), \
             mock.patch.object(stickman_worker.subprocess, "Popen") as popen:
            popen.return_value.pid = __import__("os").getpid()
            result = stickman_worker.start_worker(task["id"], "start")
        self.assertEqual(result["state"], "starting")
        self.assertEqual(result["phase"], "start")
        command = popen.call_args.args[0]
        self.assertIn("run", command)
        self.assertIn(task["id"], command)
        state = stickman_worker.get_status(task["id"])
        self.assertEqual(state["state"], "starting")

    def test_stickman_worker_can_start_with_antigravity_when_codex_missing(self):
        task = self.launch("youtube", "Tester le moteur Gemini de secours")
        with mock.patch.object(piper_tts, "ensure_job_narration", return_value={"ready": True}), \
             mock.patch.object(engine_manager, "get_settings", return_value={
            "primary": "codex", "fallbacks": ["antigravity", "ollama"],
            "auto_fallback": True, "ollama_model": ""
        }), mock.patch.object(engine_manager, "get_engine_status", return_value={
            "codex": {"ready": False}, "antigravity": {"ready": True},
            "ollama": {"ready": False, "agent_ready": False}
        }), mock.patch.object(agents, "stickman_status", return_value={"runtime_ready": True}), \
             mock.patch.object(stickman_worker.subprocess, "Popen") as popen:
            popen.return_value.pid = __import__("os").getpid()
            result = stickman_worker.start_worker(task["id"], "start")
        self.assertEqual(result["state"], "starting")
        self.assertEqual(result["phase"], "start")

    def test_stickman_worker_codex_command_keeps_sandbox(self):
        args = stickman_worker.build_codex_args("start", Path(engine.ROOT))
        self.assertIn("--sandbox", args)
        self.assertIn("workspace-write", args)
        self.assertIn("--ask-for-approval", args)
        self.assertIn("never", args)
        self.assertNotIn("--yolo", args)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
        self.assertEqual(args[-4:], ["exec", "--skip-git-repo-check", "--json", "-"])

    def test_engine_manager_defaults_to_qwen25_3b_for_low_memory_windows(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / ".production_os_engines.json"
            config.write_text(json.dumps({"ollama_model": ""}), encoding="utf-8")
            with mock.patch.dict(__import__("os").environ, {"OLLAMA_MODEL": "", "STICKMAN_CODEX_MODEL": ""}), \
                 mock.patch.object(engine_manager, "settings_path", return_value=config):
                settings = engine_manager.get_settings()
        self.assertEqual(settings["ollama_model"], "qwen2.5:3b")

    def test_engine_manager_ollama_api_is_ready_without_cli_when_model_is_installed(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "models": [{"name": "qwen2.5:3b", "model": "qwen2.5:3b"}]
        }).encode("utf-8")
        with mock.patch.object(engine_manager, "find_ollama", return_value=None), \
             mock.patch.object(engine_manager, "_version", return_value=None), \
             mock.patch.object(engine_manager, "find_codex", return_value="codex"), \
             mock.patch.object(engine_manager.urllib.request, "urlopen", return_value=response):
            status = engine_manager._ollama_info("qwen2.5:3b")
        self.assertTrue(status["installed"])
        self.assertFalse(status["cli_installed"])
        self.assertTrue(status["service_running"])
        self.assertTrue(status["ready"])
        self.assertTrue(status["agent_ready"])
        self.assertIn("API Ollama prête", status["note"])

    def test_engine_manager_default_chain_and_manual_mode(self):
        defaults = {
            "primary": "codex", "fallbacks": ["antigravity", "ollama"],
            "auto_fallback": True, "ollama_model": "qwen2.5:3b"
        }
        self.assertEqual(engine_manager.provider_order(defaults), ["codex", "antigravity", "ollama"])
        manual = {**defaults, "primary": "antigravity", "auto_fallback": False}
        self.assertEqual(engine_manager.provider_order(manual), ["antigravity"])

    def test_engine_manager_saves_non_secret_settings_and_deduplicates(self):
        settings = engine_manager.save_settings({
            "primary": "antigravity",
            "fallbacks": ["codex", "codex", "antigravity", "ollama"],
            "auto_fallback": True,
            "ollama_model": "qwen3:8b"
        })
        self.assertEqual(settings["fallbacks"], ["codex", "ollama"])
        self.assertEqual(settings["ollama_model"], "qwen3:8b")
        self.assertTrue(engine_manager.settings_path().is_file())
        with self.assertRaises(ValueError):
            engine_manager.save_settings({"primary": "unknown", "fallbacks": []})

    def test_engine_manager_detects_quota_and_service_errors(self):
        self.assertTrue(engine_manager.should_fallback("HTTP 429: resource exhausted"))
        self.assertTrue(engine_manager.should_fallback("authentication required"))
        self.assertFalse(engine_manager.should_fallback("The output file was not created"))

    def test_engine_manager_text_generation_falls_back_to_antigravity(self):
        settings = {
            "primary": "codex", "fallbacks": ["antigravity", "ollama"],
            "auto_fallback": True, "ollama_model": ""
        }
        status = {
            "codex": {"ready": True}, "antigravity": {"ready": True},
            "ollama": {"ready": False}
        }
        ctx = {"notes": []}
        with mock.patch.object(engine_manager, "get_settings", return_value=settings), \
             mock.patch.object(engine_manager, "get_engine_status", return_value=status), \
             mock.patch.object(engine_manager, "_generate_codex", side_effect=engine_manager.ProviderError("codex", "429 quota exhausted")), \
             mock.patch.object(engine_manager, "_generate_antigravity", return_value="Texte généré par Gemini"):
            answer = engine_manager.generate_text("Rédige un paragraphe", "gabarit", ctx)
        self.assertEqual(answer, "Texte généré par Gemini")
        self.assertTrue(any("antigravity" in note for note in ctx["notes"]))

    def test_worker_ollama_uses_local_codex_harness(self):
        args = stickman_worker.build_codex_args(
            "start", Path(engine.ROOT), provider="ollama", model="qwen3:8b"
        )
        self.assertIn("--oss", args)
        self.assertIn("--local-provider", args)
        self.assertIn("ollama", args)
        self.assertIn("qwen3:8b", args)

    def test_worker_codex_exec_flags_follow_exec_subcommand(self):
        for phase, session_id in [
            ("start", None),
            ("resume", "123e4567-e89b-12d3-a456-426614174000"),
        ]:
            args = stickman_worker.build_codex_args(
                phase, Path(engine.ROOT), session_id=session_id
            )
            self.assertLess(args.index("exec"), args.index("--skip-git-repo-check"))
            self.assertNotIn("--skip-git-repo-check", args[:args.index("exec")])
            self.assertIn("--json", args)

    def test_engine_manager_codex_exec_flags_follow_exec_subcommand(self):
        args = engine_manager.build_codex_text_args(Path(engine.ROOT) / "answer.md")
        self.assertLess(args.index("exec"), args.index("--skip-git-repo-check"))
        self.assertLess(args.index("exec"), args.index("--output-last-message"))
        self.assertNotIn("--skip-git-repo-check", args[:args.index("exec")])
        self.assertIn("--json", args)

    def test_dashboard_start_action_recovers_existing_preview_without_provider(self):
        task = self.launch("youtube", "Récupération depuis le bouton dashboard")
        folder = Path(engine.ROOT) / "outputs" / task["id"]
        output = folder / "stickman_project" / "output"
        output.mkdir(parents=True, exist_ok=True)
        (output / "preview.mp4").write_bytes(b"existing-preview")

        with mock.patch.object(engine_manager, "get_engine_status", side_effect=AssertionError("provider must not start")), \
             mock.patch.object(stickman_worker.subprocess, "Popen", side_effect=AssertionError("worker must not relaunch")):
            result = stickman_worker.start_worker(task["id"], "start")

        self.assertTrue(result["recovered"])
        self.assertEqual(result["state"], "waiting_preview_approval")
        self.assertEqual(engine.get_job(task["id"])["status"], "awaiting_preview_approval")
        self.assertTrue((folder / "stickman_preview.mp4").is_file())

    def test_stickman_worker_imports_existing_preview_without_rerunning_sandboxed_agent(self):
        task = self.launch("youtube", "Récupération aperçu après échec SQLite")
        folder = Path(engine.ROOT) / "outputs" / task["id"]
        output = folder / "stickman_project" / "output"
        output.mkdir(parents=True, exist_ok=True)
        preview = output / "preview.mp4"
        preview.write_bytes(b"verified-preview")
        self.assertEqual(engine.get_job(task["id"])["status"], "awaiting_external")

        with mock.patch.object(piper_tts, "ensure_job_narration", return_value={"ready": True}), \
             mock.patch.object(stickman_worker, "_run_provider") as run_provider:
            result = stickman_worker.run_worker(task["id"], "start")

        self.assertEqual(result, 0)
        run_provider.assert_not_called()
        self.assertEqual(engine.get_job(task["id"])["status"], "awaiting_preview_approval")
        self.assertEqual(stickman_worker.get_status(task["id"])["state"], "waiting_preview_approval")
        self.assertEqual((folder / "stickman_preview.mp4").read_bytes(), b"verified-preview")
        self.assertTrue(stickman_worker.get_status(task["id"])["imported_by_worker"])

    def test_stickman_worker_falls_back_from_codex_quota_to_antigravity(self):
        task = self.launch("youtube", "Test bascule Codex vers Gemini")
        settings = {
            "primary": "codex", "fallbacks": ["antigravity", "ollama"],
            "auto_fallback": True, "ollama_model": "", "allow_gemini_api_key": False
        }
        status = {
            "codex": {"ready": True},
            "antigravity": {"ready": True},
            "ollama": {"ready": False, "agent_ready": False}
        }
        calls = []

        def fake_provider(provider, job_id, folder, phase, session_id, fallback_from=None):
            calls.append((provider, phase, fallback_from))
            if provider == "codex":
                return 1, None, "HTTP 429: resource exhausted; quota exceeded"
            preview = folder / "stickman_preview.mp4"
            preview.write_bytes(b"preview")
            stickman_bridge.mark_preview_ready(job_id, "stickman_preview.mp4")
            return 0, "123e4567-e89b-12d3-a456-426614174000", '{"event":"init"}'

        with mock.patch.object(piper_tts, "ensure_job_narration", return_value={"ready": True}), \
             mock.patch.object(engine_manager, "get_settings", return_value=settings), \
             mock.patch.object(engine_manager, "get_engine_status", return_value=status), \
             mock.patch.object(stickman_worker, "_run_provider", side_effect=fake_provider):
            result = stickman_worker.run_worker(task["id"], "start")

        self.assertEqual(result, 0, stickman_worker.get_status(task["id"]))
        self.assertEqual([call[0] for call in calls], ["codex", "antigravity"])
        self.assertEqual(calls[1][2], "codex")
        worker = stickman_worker.get_status(task["id"])
        self.assertEqual(worker["state"], "waiting_preview_approval")
        self.assertEqual(worker["provider"], "antigravity")
        self.assertTrue(any(item["provider"] == "codex" for item in worker["fallback_history"]))

    def test_stickman_worker_skips_codex_before_call_at_five_percent(self):
        task = self.launch("youtube", "Test quota cinq pour cent")
        settings = {
            "primary": "codex", "fallbacks": ["antigravity", "ollama"],
            "auto_fallback": True, "ollama_model": "",
            "switch_at_remaining_percent": 5, "allow_gemini_api_key": False
        }
        status = {
            "codex": {"ready": True}, "antigravity": {"ready": True},
            "ollama": {"ready": False, "agent_ready": False}
        }
        called = []
        quota_calls = []

        def fake_quota(provider, threshold):
            quota_calls.append((provider, threshold))
            if provider == "codex":
                return True, {"provider": provider, "fresh": True, "remaining_percent": 5}
            return False, {"provider": provider, "fresh": False, "remaining_percent": None}

        def fake_run(provider, job_id, folder, phase, session_id, fallback_from=None):
            called.append((provider, fallback_from))
            (folder / "stickman_preview.mp4").write_bytes(b"real-preview-mock")
            stickman_bridge.mark_preview_ready(job_id, "stickman_preview.mp4")
            return 0, "123e4567-e89b-12d3-a456-426614174000", "{}"

        with mock.patch.object(piper_tts, "ensure_job_narration", return_value={"ready": True}), \
             mock.patch.object(engine_manager, "get_settings", return_value=settings), \
             mock.patch.object(engine_manager, "get_engine_status", return_value=status), \
             mock.patch.object(quota_monitor, "quota_exhausted_soon", side_effect=fake_quota), \
             mock.patch.object(stickman_worker, "_run_provider", side_effect=fake_run):
            result = stickman_worker.run_worker(task["id"], "start")

        self.assertEqual(result, 0, stickman_worker.get_status(task["id"]))
        self.assertEqual(called, [("antigravity", "codex")])
        self.assertIn(("codex", 5), quota_calls)
        worker = stickman_worker.get_status(task["id"])
        self.assertEqual(worker["state"], "waiting_preview_approval")
        self.assertTrue(any(x["state"] == "low_quota" for x in worker["fallback_history"]))

    def test_text_generation_skips_codex_at_five_percent(self):
        settings = {
            "primary": "codex", "fallbacks": ["antigravity"],
            "auto_fallback": True, "ollama_model": "", "switch_at_remaining_percent": 5
        }
        status = {"codex": {"ready": True}, "antigravity": {"ready": True}}
        with mock.patch.object(engine_manager, "get_settings", return_value=settings), \
             mock.patch.object(engine_manager, "get_engine_status", return_value=status), \
             mock.patch.object(quota_monitor, "quota_exhausted_soon", side_effect=[
                 (True, {"remaining_percent": 4}),
                 (False, {"remaining_percent": 90}),
             ]), \
             mock.patch.object(engine_manager, "_generate_codex") as codex, \
             mock.patch.object(engine_manager, "_generate_antigravity", return_value="Texte Gemini"):
            result = engine_manager.generate_text("Test", "Fallback", {"notes": []})
        self.assertEqual(result, "Texte Gemini")
        codex.assert_not_called()

    def test_worker_antigravity_uses_headless_sandbox_without_permission_bypass(self):
        args = stickman_worker.build_antigravity_args("start", "Créer un aperçu")
        self.assertIn("--output-format", args)
        self.assertIn("stream-json", args)
        self.assertIn("--mode=auto", args)
        self.assertIn("--sandbox", args)
        self.assertNotIn("--dangerously-skip-permissions", args)

    def test_stickman_worker_rejects_director_route(self):
        task = self.launch("youtube", "Test route Director", stickman_mode="director", stickman_style="A6")
        with mock.patch.object(stickman_worker, "codex_status", return_value={
            "installed": True, "path": "codex.exe", "version": "test"
        }), mock.patch.object(agents, "stickman_status", return_value={"runtime_ready": True}):
            with self.assertRaisesRegex(ValueError, "Autopilot uniquement"):
                stickman_worker.start_worker(task["id"], "start")

    def test_stickman_worker_resume_requires_preview_approval(self):
        task = self.launch("youtube", "Test verrou d'approbation")
        with mock.patch.object(stickman_worker, "codex_status", return_value={
            "installed": True, "path": "codex.exe", "version": "test"
        }), mock.patch.object(agents, "stickman_status", return_value={"runtime_ready": True}):
            with self.assertRaisesRegex(ValueError, "statut actuel awaiting_external"):
                stickman_worker.start_worker(task["id"], "resume")

    def test_library_indexes_artifacts_and_filters(self):
        task = self.launch("youtube", "Comprendre le DCF et sa valorisation")
        library = engine.list_library()
        entry = next(item for item in library["jobs"] if item["id"] == task["id"])
        names = {item["name"] for item in entry["files"]}
        self.assertTrue({"research.md", "content.md", "storyboard.json", "visual.svg"}.issubset(names))
        self.assertGreaterEqual(library["stats"]["files"], len(names))

        documents = engine.list_library(workflow="youtube", kind="document")
        filtered = next(item for item in documents["jobs"] if item["id"] == task["id"])
        self.assertIn("content.md", {item["name"] for item in filtered["files"]})
        self.assertNotIn("storyboard.json", {item["name"] for item in filtered["files"]})

        searched = engine.list_library(query="Comprendre le DCF")
        self.assertIn(task["id"], {item["id"] for item in searched["jobs"]})

    def test_library_indexes_nested_stickman_outputs(self):
        task = self.launch("youtube", "Pourquoi les riches utilisent-ils la dette ?")
        nested = engine.ROOT / "outputs" / task["id"] / "stickman_project" / "output"
        nested.mkdir(parents=True)
        (nested / "preview.mp4").write_bytes(b"fake-preview")
        library = engine.list_library(workflow="youtube", kind="video")
        entry = next(item for item in library["jobs"] if item["id"] == task["id"])
        self.assertIn("stickman_project/output/preview.mp4", {item["name"] for item in entry["files"]})
        detail = engine.job_detail(task["id"])
        self.assertIn("stickman_project/output/preview.mp4", {item["name"] for item in detail["files"]})

    def test_human_approval_and_targeted_revision(self):
        task = self.launch("youtube", "Pourquoi les riches utilisent-ils la dette ?")
        nested = engine.ROOT / "outputs" / task["id"] / "stickman_project" / "output"
        nested.mkdir(parents=True)
        (nested / "approved-scene.png").write_bytes(b"scene-reference")
        (nested / "preview.mp4").write_bytes(b"first-preview")
        preview = stickman_bridge.mark_preview_ready(task["id"], "stickman_project/output/preview.mp4")
        self.assertEqual(preview["status"], "awaiting_preview_approval")
        self.assertEqual(json.loads((engine.ROOT / "outputs" / task["id"] / "publishing_manifest.json").read_text())["status"], "AWAITING_PREVIEW_APPROVAL")
        decision = engine.decide_job(
            task["id"], "request_changes",
            "Renforcer l'accroche et vérifier l'exemple financier.",
            "video"
        )
        self.assertEqual(decision["status"], "changes_requested")

        revision_id = engine.revise_job(task["id"])
        revision_input = json.loads(engine.get_job(revision_id)["input_json"])
        self.assertEqual(revision_input["revision_of"], task["id"])
        self.assertEqual(revision_input["start_agent"], "video")
        self.assertIn("Renforcer l'accroche", revision_input["correction_request"])
        self.assertTrue((engine.ROOT / "outputs" / revision_id / "stickman_project" / "output" / "approved-scene.png").is_file())
        self.assertFalse((engine.ROOT / "outputs" / revision_id / "stickman_project" / "output" / "preview.mp4").exists())
        self.assertFalse((engine.ROOT / "outputs" / revision_id / "stickman_preview.mp4").exists())

        engine.run_job(revision_id)
        revision = engine.job_detail(revision_id)
        self.assertEqual(revision["status"], "awaiting_external")
        self.assertTrue(any(item["name"] == "stickman_request.md" for item in revision["files"]))

        revision_output = engine.ROOT / "outputs" / revision_id / "stickman_project" / "output"
        revision_output.mkdir(parents=True, exist_ok=True)
        (revision_output / "preview.mp4").write_bytes(b"revised-preview")
        stickman_bridge.mark_preview_ready(revision_id, "stickman_project/output/preview.mp4")
        preview_approved = engine.decide_job(revision_id, "approve_preview", "Aperçu corrigé accepté")
        self.assertEqual(preview_approved["status"], "render_authorized")
        self.assertEqual(json.loads((engine.ROOT / "outputs" / revision_id / "publishing_manifest.json").read_text())["status"], "RENDER_AUTHORIZED")

        (revision_output / "final.mp4").write_bytes(b"final-render")
        (revision_output / "captions.srt").write_text("1\\n00:00:00,000 --> 00:00:01,000\\nTexte validé\\n", encoding="utf-8")
        final_ready = stickman_bridge.mark_final_ready(
            revision_id, "stickman_project/output/final.mp4", "stickman_project/output/captions.srt"
        )
        self.assertEqual(final_ready["status"], "awaiting_approval")
        final_qa = json.loads((engine.ROOT / "outputs" / revision_id / "qa_report.json").read_text())
        self.assertTrue(final_qa["stickman"]["final_video_received"])
        approved = engine.decide_job(revision_id, "approve", "Rendu final accepté")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(engine.get_job(revision_id)["status"], "approved")
        final_manifest = json.loads((engine.ROOT / "outputs" / revision_id / "publishing_manifest.json").read_text())
        self.assertEqual(final_manifest["status"], "APPROVED_MANUAL_REVIEW")
        self.assertFalse(final_manifest["auto_publish"])


    def test_downstream_revision_keeps_final_video_for_final_review(self):
        task = self.launch("youtube", "Expliquer le coût réel d'un crédit")
        output = engine.ROOT / "outputs" / task["id"] / "stickman_project" / "output"
        output.mkdir(parents=True)
        (output / "preview.mp4").write_bytes(b"preview")
        stickman_bridge.mark_preview_ready(task["id"], "stickman_project/output/preview.mp4")
        engine.decide_job(task["id"], "approve_preview", "Aperçu accepté")

        (output / "final.mp4").write_bytes(b"final")
        (output / "captions.srt").write_text("captions", encoding="utf-8")
        stickman_bridge.mark_final_ready(task["id"], "stickman_project/output/final.mp4", "stickman_project/output/captions.srt")

        engine.decide_job(task["id"], "request_changes", "Corriger le rapport QA, pas la vidéo.", "quality")
        revision_id = engine.revise_job(task["id"])
        engine.run_job(revision_id)

        revision = engine.job_detail(revision_id)
        self.assertEqual(revision["status"], "awaiting_approval")
        self.assertTrue((engine.ROOT / "outputs" / revision_id / "stickman_final.mp4").is_file())
        manifest = json.loads((engine.ROOT / "outputs" / revision_id / "publishing_manifest.json").read_text())
        self.assertEqual(manifest["status"], "AWAITING_FINAL_APPROVAL")

    def test_reject_requires_reason_and_is_terminal(self):
        task = self.launch("kdp", "Guide de budget personnel")
        with self.assertRaises(ValueError):
            engine.decide_job(task["id"], "reject", "non")
        result = engine.decide_job(task["id"], "reject", "Le contenu ne répond pas au brief.")
        self.assertEqual(result["status"], "rejected")
        with self.assertRaises(ValueError):
            engine.decide_job(task["id"], "approve", "")

    def test_invalid_stickman_mode_and_style(self):
        with self.assertRaises(ValueError):
            engine.new_job({"workflow": "youtube", "brief": "Test configuration Stickman", "stickman_mode": "autopilot", "stickman_style": "A6"})

    def test_invalid_workflow_and_no_rights(self):
        with self.assertRaises(ValueError):
            engine.new_job({"workflow": "unknown", "brief": "Une mission test"})
        with self.assertRaises(ValueError):
            engine.new_job({"workflow": "clipping", "brief": "Clip à extraire", "source_file": "source_demo.mp4"})

    @unittest.skipUnless(agents.ffmpeg_ready(), "FFmpeg/ffprobe non installés")
    def test_clipping_real_export(self):
        path = app.make_demo_video()
        self.assertTrue(path.exists())
        task = self.launch("clipping", "Extraire un Short original", source_file="source_demo.mp4",
                           rights_confirmed=True, start=1, end=4)
        self.assertEqual(task["status"], "awaiting_approval", task.get("error"))
        folder = engine.ROOT / "outputs" / task["id"]
        data = agents.probe(folder / "short_vertical.mp4")
        videos = [x for x in data["streams"] if x.get("codec_type") == "video"]
        self.assertEqual((videos[0]["width"], videos[0]["height"]), (540, 960))

    def test_traversal_is_blocked_before_job_creation(self):
        with self.assertRaisesRegex(ValueError, "source vidéo valide"):
            engine.new_job({
                "workflow": "clipping", "brief": "Essai path traversal",
                "source_file": "../secrets.mp4", "rights_confirmed": True,
                "start": 0, "end": 1,
            })

if __name__ == "__main__":
    unittest.main()
