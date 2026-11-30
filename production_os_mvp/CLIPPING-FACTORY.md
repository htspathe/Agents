# Clipping Factory — Production OS

La Clipping Factory est un workflow dédié à la transformation de vidéos sources en clips courts. Elle utilise la file de missions Production OS, mais son pipeline métier ne déclenche ni YouTube Automation, ni KDP, ni CLOGZ.

## Pipeline

1. Import d'une source MP4, MOV, MKV ou WebM (300 Mo maximum).
2. Contrôle du fichier avec FFprobe : durée, dimensions, pistes vidéo/audio et codecs.
3. Analyse facultative par faster-whisper local (CPU INT8, modèle déjà présent sur disque).
4. Proposition de fenêtres de clips à partir de la transcription. Le score est heuristique ; il ne prédit pas la viralité.
5. Sélection de 1 à 10 extraits ou saisie manuelle des timecodes.
6. Recadrage FFmpeg en 9:16, 1:1 ou 16:9, en 540, 720 ou 1080 pixels sur le petit côté.
7. Génération facultative de fichiers de sous-titres SRT séparés.
8. Contrôle technique des exports et création de clipping_manifest.json.
9. Revue humaine obligatoire. La publication automatique reste désactivée.

## Prérequis

- FFmpeg et FFprobe disponibles dans le PATH.
- resource_manager.py pour l'encodage H.264 NVENC avec repli CPU.
- Pour les suggestions automatiques et les sous-titres : faster-whisper et un modèle local contenant model.bin.
- Modèle par défaut : %USERPROFILE%\\AI-Models\\faster-whisper-small.
- Variable facultative : PRODUCTION_WHISPER_MODEL_DIR.

Aucun modèle Whisper n'est téléchargé automatiquement. Si le paquet ou le modèle local est absent, le mode manuel reste disponible. La transcription est exécutée localement sur CPU INT8.

## Entrée et sortie

- Entrée : production_os_mvp/inbox/<source>.
- Cache local de transcription : production_os_mvp/inbox/.clipping-cache/ (non versionné).
- Sorties : production_os_mvp/outputs/<job_id>/.
- Livrables : clip_01.mp4, clip_02.mp4, fichiers SRT éventuels, clipping_manifest.json, publishing_manifest.json et qa_report.json.

Une mission legacy d'un seul clip vertical en 540x960 conserve aussi le nom short_vertical.mp4 pour compatibilité.

## API locale

- POST /api/upload : téléversement d'une source.
- POST /api/clipping/analyze : métadonnées et suggestions locales.
- POST /api/jobs avec workflow: clipping : crée et exécute une mission.

Toutes les routes API nécessitent le jeton de session local X-Production-Token. Les fichiers sources doivent être téléversés dans l'inbox ; les chemins arbitraires ne sont jamais acceptés.

## Limites de cette première version

- Le recadrage vertical est centré ; il ne suit pas encore automatiquement un visage ou un locuteur.
- Les sous-titres sont fournis en SRT séparé ; le burn-in animé n'est pas inclus.
- Le classement des extraits utilise des indices textuels déterministes et doit être validé par une personne.
- Aucune extraction depuis YouTube ou autre plateforme distante n'est intégrée à ce workflow.
- Aucun upload ni publication vers TikTok, Instagram ou YouTube n'est effectué.
