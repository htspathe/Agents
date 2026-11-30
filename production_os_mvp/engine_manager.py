"""Multi-provider model routing for Production OS.

Secrets stay in environment variables or provider-native credential stores.
This module persists only non-sensitive routing preferences.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import smart_router

ROOT = Path(__file__).resolve().parent
SETTINGS_FILE = ".production_os_engines.json"
CUSTOM_ENGINES_FILE = ".production_os_custom_engines.json"
BASE_PROVIDERS = ("codex", "antigravity", "opencode", "freellmapi", "ollama")
PROVIDERS = BASE_PROVIDERS
DEFAULT_SETTINGS = {
    "primary": "codex",
    "fallbacks": ["antigravity", "opencode", "freellmapi", "ollama"],
    "selection_mode": "auto",
    "performance_learning": True,
    "zone_priorities": {},
    "task_priorities": {},
    "allow_paid_calls": False,
    "opencode_model": "opencode/mimo-v2.6-flash-free",
    "auto_fallback": True,
    "ollama_model": "qwen2.5:3b",
    "freellmapi_model": "",
    "allow_gemini_api_key": False,
    "switch_at_remaining_percent": 5,
}
_STATUS_LOCK = threading.Lock()
_STATUS_CACHE: dict | None = None
_STATUS_CACHE_AT = 0.0
STATUS_TTL_SECONDS = 15
_CUSTOM_ENGINE_LOCK = threading.RLock()
_ENV_LOCK = threading.RLock()


def custom_engines_path() -> Path:
    return ROOT / CUSTOM_ENGINES_FILE


def _custom_provider_id(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")[:40].strip("_")
    if not slug:
        raise ValueError("Le nom du moteur doit contenir au moins une lettre ou un chiffre.")
    return "custom_" + slug


def _custom_api_key_env(provider_id: str) -> str:
    return "PRODUCTION_OS_ENGINE_" + provider_id.upper() + "_API_KEY"


def _normalize_custom_base_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 400:
        raise ValueError("URL API invalide.")
    raw = value.strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
        hostname = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("URL API invalide.") from exc
    if (
        parsed.scheme not in {"https", "http"}
        or not hostname
        or parsed.username or parsed.password
        or parsed.query or parsed.fragment
    ):
        raise ValueError("Utilise une URL HTTPS valide (ou HTTP uniquement pour localhost).")
    if parsed.scheme == "http" and hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("HTTP non chiffré est autorisé uniquement pour une API locale.")
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    elif not path.endswith("/v1"):
        path += "/v1"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def get_custom_engines() -> dict:
    """Read non-secret metadata for user-added OpenAI-compatible text engines."""
    path = custom_engines_path()
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 128_000:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload.get("engines", {}) if isinstance(payload, dict) else {}
        if not isinstance(rows, dict):
            return {}
    except (OSError, ValueError, TypeError):
        return {}
    result = {}
    for provider_id, row in rows.items():
        if (
            not isinstance(provider_id, str)
            or not re.fullmatch(r"custom_[a-z0-9_]{1,40}", provider_id)
            or not isinstance(row, dict)
        ):
            continue
        name = str(row.get("name") or "").strip()[:80]
        model = str(row.get("model") or "").strip()[:180]
        try:
            base_url = _normalize_custom_base_url(str(row.get("base_url") or ""))
        except ValueError:
            continue
        free_models = row.get("free_models", [])
        if not isinstance(free_models, list):
            free_models = []
        free_models = list(dict.fromkeys(
            str(item).strip()[:180] for item in free_models
            if isinstance(item, str) and item.strip()
        ))[:50]
        if not name or not model:
            continue
        result[provider_id] = {
            "id": provider_id,
            "name": name,
            "base_url": base_url,
            "model": model,
            "free_models": free_models,
            "api_key_env": _custom_api_key_env(provider_id),
            "protocol": "openai_compatible",
            "custom": True,
        }
    return result


def _sync_custom_providers() -> dict:
    global PROVIDERS
    custom = get_custom_engines()
    ids = tuple(sorted(custom))
    PROVIDERS = BASE_PROVIDERS + ids
    smart_router.set_custom_providers(ids)
    return custom


def _atomic_write(path: Path, content: str, secret: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refus d'écrire dans un lien symbolique : {path.name}")
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(content, encoding="utf-8", newline="\n")
    if secret:
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
    os.replace(temp, path)
    if secret:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _write_local_env_secret(key_name: str, secret_value: str | None) -> None:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,120}", key_name):
        raise ValueError("Nom de variable d'environnement invalide.")
    path = ROOT / ".env.local"
    with _ENV_LOCK:
        if path.is_symlink():
            raise ValueError("Le fichier .env.local ne doit pas être un lien symbolique.")
        if path.exists() and path.stat().st_size > 256_000:
            raise ValueError(".env.local dépasse la taille maximale autorisée.")
        current = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        lines = current.splitlines()
        prefix = key_name + "="
        kept = []
        for line in lines:
            candidate = line.strip()
            if candidate.lower().startswith("export "):
                candidate = candidate[7:].strip()
            if candidate.split("=", 1)[0].strip() == key_name and "=" in candidate:
                continue
            kept.append(line)
        if secret_value is not None:
            if (
                not isinstance(secret_value, str)
                or not secret_value
                or len(secret_value) > 4096
                or any(ch in secret_value for ch in "\r\n\x00")
            ):
                raise ValueError("Clé API invalide (1 à 4096 caractères, sans saut de ligne).")
            kept.append(prefix + secret_value)
        updated = "\n".join(kept).rstrip() + ("\n" if kept else "")
        _atomic_write(path, updated, secret=True)
        if secret_value is None:
            os.environ.pop(key_name, None)
        else:
            os.environ[key_name] = secret_value


def add_custom_engine(data: dict) -> dict:
    """Persist a custom engine's secret in .env.local and metadata without the key."""
    if not isinstance(data, dict):
        raise ValueError("Configuration du moteur invalide.")
    name = data.get("name")
    model = data.get("model")
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 80:
        raise ValueError("Le nom du moteur doit contenir entre 2 et 80 caractères.")
    if not isinstance(model, str) or not model.strip() or len(model.strip()) > 180:
        raise ValueError("Indique l'identifiant exact du modèle.")
    provider_id = _custom_provider_id(name.strip())
    base_url = _normalize_custom_base_url(data.get("base_url", ""))
    free_models = data.get("free_models", [])
    if isinstance(free_models, str):
        free_models = [item.strip() for item in free_models.split(",") if item.strip()]
    if not isinstance(free_models, list) or len(free_models) > 50:
        raise ValueError("La liste des modèles gratuits est invalide (50 maximum).")
    free_models = list(dict.fromkeys(
        item.strip()[:180] for item in free_models
        if isinstance(item, str) and item.strip()
    ))
    api_key = data.get("api_key", "")
    if not isinstance(api_key, str):
        raise ValueError("Clé API invalide.")
    env_name = _custom_api_key_env(provider_id)
    with _CUSTOM_ENGINE_LOCK:
        engines = get_custom_engines()
        previous = engines.get(provider_id)
        if not api_key.strip():
            if not previous or not os.environ.get(env_name, "").strip():
                raise ValueError("La clé API est obligatoire pour ajouter un moteur.")
            api_key = os.environ[env_name]
        _write_local_env_secret(env_name, api_key.strip())
        engines[provider_id] = {
            "id": provider_id,
            "name": name.strip(),
            "base_url": base_url,
            "model": model.strip(),
            "free_models": free_models,
            "api_key_env": env_name,
            "protocol": "openai_compatible",
            "custom": True,
        }
        _atomic_write(
            custom_engines_path(),
            json.dumps({"engines": engines}, ensure_ascii=False, indent=2) + "\n",
        )
    _sync_custom_providers()
    invalidate_status_cache()
    return dict(engines[provider_id])


def delete_custom_engine(provider_id: str) -> None:
    if not isinstance(provider_id, str) or not re.fullmatch(r"custom_[a-z0-9_]{1,40}", provider_id):
        raise ValueError("Identifiant de moteur personnalisé invalide.")
    with _CUSTOM_ENGINE_LOCK:
        engines = get_custom_engines()
        if provider_id not in engines:
            raise ValueError("Ce moteur personnalisé n'existe pas.")
        removed = engines[provider_id]

        # Remove this provider from persisted routing before unregistering it,
        # while it is still a valid provider ID for settings validation.
        settings = get_settings()
        cleaned = dict(settings)
        if cleaned.get("primary") == provider_id:
            cleaned["primary"] = "codex"
        cleaned["fallbacks"] = [item for item in cleaned.get("fallbacks", []) if item != provider_id]
        cleaned["zone_priorities"] = {
            key: [item for item in values if item != provider_id]
            for key, values in cleaned.get("zone_priorities", {}).items()
            if any(item != provider_id for item in values)
        }
        cleaned["task_priorities"] = {
            key: [item for item in values if item != provider_id]
            for key, values in cleaned.get("task_priorities", {}).items()
            if any(item != provider_id for item in values)
        }
        save_settings(cleaned)

        _write_local_env_secret(removed["api_key_env"], None)
        engines.pop(provider_id)
        _atomic_write(
            custom_engines_path(),
            json.dumps({"engines": engines}, ensure_ascii=False, indent=2) + "\n",
        )
    _sync_custom_providers()
    invalidate_status_cache()


def _load_freellmapi_env() -> None:
    """Load only named FreeLLMAPI settings; process env always wins."""
    allowed = {
        "FREELLMAPI_URL", "FREELLMAPI_API_KEY",
        "FREELLMAPI_MODEL", "FREELLMAPI_FREE_TEXT_MODELS",
    }
    for path in (ROOT / ".env.local", ROOT / ".env"):
        try:
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 64_000:
                continue
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if (key in allowed or re.fullmatch(r"PRODUCTION_OS_ENGINE_CUSTOM_[A-Z0-9_]+_API_KEY", key)) and value:
                    os.environ.setdefault(key, value)
        except OSError:
            continue


_load_freellmapi_env()
_sync_custom_providers()


class ProviderError(RuntimeError):
    def __init__(self, provider: str, message: str, retryable: bool = True):
        super().__init__(message)
        self.provider = provider
        self.retryable = retryable


def settings_path() -> Path:
    return ROOT / SETTINGS_FILE


def get_settings() -> dict:
    _sync_custom_providers()
    result = dict(DEFAULT_SETTINGS)
    result["fallbacks"] = list(DEFAULT_SETTINGS["fallbacks"])
    result["zone_priorities"] = {}
    result["task_priorities"] = {}
    result["ollama_model"] = (
        os.environ.get("OLLAMA_MODEL", "").strip()
        or os.environ.get("STICKMAN_CODEX_MODEL", "").strip()
        or DEFAULT_SETTINGS["ollama_model"]
    )
    result["freellmapi_model"] = os.environ.get("FREELLMAPI_MODEL", "").strip()
    path = settings_path()
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            primary = stored.get("primary")
            if primary in PROVIDERS:
                result["primary"] = primary
            fallbacks = stored.get("fallbacks")
            if isinstance(fallbacks, list):
                result["fallbacks"] = _clean_fallbacks(fallbacks, result["primary"])
            if isinstance(stored.get("auto_fallback"), bool):
                result["auto_fallback"] = stored["auto_fallback"]
            if isinstance(stored.get("ollama_model"), str) and stored["ollama_model"].strip():
                result["ollama_model"] = stored["ollama_model"].strip()[:120]
            if isinstance(stored.get("freellmapi_model"), str):
                result["freellmapi_model"] = stored["freellmapi_model"].strip()[:180]
            if isinstance(stored.get("allow_gemini_api_key"), bool):
                result["allow_gemini_api_key"] = stored["allow_gemini_api_key"]
            if stored.get("selection_mode") in {"auto", "manual"}:
                result["selection_mode"] = stored["selection_mode"]
            if type(stored.get("performance_learning")) is bool:
                result["performance_learning"] = stored["performance_learning"]
            if type(stored.get("allow_paid_calls")) is bool:
                result["allow_paid_calls"] = stored["allow_paid_calls"]
            if isinstance(stored.get("opencode_model"), str):
                saved_model = stored["opencode_model"].strip()[:160]
                # Recover from the previous setup script that wrote an empty ollama/ reference.
                result["opencode_model"] = DEFAULT_SETTINGS["opencode_model"] if saved_model == "ollama/" else (saved_model or DEFAULT_SETTINGS["opencode_model"])
            try:
                zones, tasks = smart_router.validate_priorities(
                    stored.get("zone_priorities", {}), stored.get("task_priorities", {})
                )
                result["zone_priorities"], result["task_priorities"] = zones, tasks
            except ValueError:
                pass
            threshold = stored.get("switch_at_remaining_percent")
            if type(threshold) is int and 1 <= threshold <= 50:
                result["switch_at_remaining_percent"] = threshold
    except (OSError, ValueError, TypeError):
        pass
    return result


def _clean_fallbacks(values, primary: str) -> list[str]:
    clean = []
    if not isinstance(values, (list, tuple)):
        return clean
    for value in values:
        if value in PROVIDERS and value != primary and value not in clean:
            clean.append(value)
    return clean


def save_settings(data: dict) -> dict:
    _sync_custom_providers()
    if not isinstance(data, dict):
        raise ValueError("Configuration des moteurs invalide")
    primary = data.get("primary", "codex")
    if primary not in PROVIDERS:
        raise ValueError("Moteur principal inconnu")
    fallbacks = _clean_fallbacks(data.get("fallbacks", []), primary)
    auto_fallback = data.get("auto_fallback", True)
    if not isinstance(auto_fallback, bool):
        raise ValueError("Le basculement automatique doit être un booléen")
    model = data.get("ollama_model", DEFAULT_SETTINGS["ollama_model"]) or DEFAULT_SETTINGS["ollama_model"]
    if not isinstance(model, str) or len(model.strip()) > 120:
        raise ValueError("Nom de modèle Ollama invalide")
    freellmapi_model = data.get("freellmapi_model", os.environ.get("FREELLMAPI_MODEL", ""))
    if not isinstance(freellmapi_model, str) or len(freellmapi_model.strip()) > 180 or any(ord(ch) < 32 for ch in freellmapi_model):
        raise ValueError("Nom de modèle FreeLLMAPI invalide")
    allow_gemini_api_key = data.get("allow_gemini_api_key", False)
    if not isinstance(allow_gemini_api_key, bool):
        raise ValueError("L'autorisation Gemini API doit être un booléen")
    threshold = data.get("switch_at_remaining_percent", 5)
    if type(threshold) is not int or not 1 <= threshold <= 50:
        raise ValueError("Le seuil de quota doit être un entier entre 1 et 50 %")
    selection_mode = data.get("selection_mode", "auto")
    if selection_mode not in {"auto", "manual"}:
        raise ValueError("Mode de sélection inconnu")
    learning = data.get("performance_learning", True)
    allow_paid = data.get("allow_paid_calls", False)
    if type(learning) is not bool or type(allow_paid) is not bool:
        raise ValueError("Options de routage invalides")
    opencode_model = data.get("opencode_model", "")
    if not isinstance(opencode_model, str) or len(opencode_model.strip()) > 160 or opencode_model.strip() in {"ollama/", "opencode/"}:
        raise ValueError("Modèle OpenCode invalide (nom manquant)")
    zones, tasks = smart_router.validate_priorities(
        data.get("zone_priorities", {}), data.get("task_priorities", {})
    )
    settings = {
        "primary": primary,
        "selection_mode": selection_mode,
        "performance_learning": learning,
        "allow_paid_calls": allow_paid,
        "opencode_model": opencode_model.strip() or DEFAULT_SETTINGS["opencode_model"],
        "zone_priorities": zones,
        "task_priorities": tasks,
        "fallbacks": fallbacks,
        "auto_fallback": auto_fallback,
        "ollama_model": model.strip(),
        "freellmapi_model": freellmapi_model.strip(),
        "allow_gemini_api_key": allow_gemini_api_key,
        "switch_at_remaining_percent": threshold,
    }
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)
    invalidate_status_cache()
    return settings


def invalidate_status_cache() -> None:
    global _STATUS_CACHE, _STATUS_CACHE_AT
    with _STATUS_LOCK:
        _STATUS_CACHE = None
        _STATUS_CACHE_AT = 0.0


def _find_binary(env_name: str, names: list[str], extra: list[str] | None = None) -> str | None:
    candidates = [os.environ.get(env_name, "").strip()]
    candidates.extend(shutil.which(name) for name in names)
    candidates.extend(extra or [])
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(candidate) or candidate
        try:
            path = Path(resolved).expanduser()
            if path.is_file():
                return str(path.resolve())
        except (OSError, ValueError):
            continue
    return None


def find_codex() -> str | None:
    appdata = os.environ.get("APPDATA", "").strip()
    local = os.environ.get("LOCALAPPDATA", "").strip()
    extra = []
    configured_stickman = os.environ.get("STICKMAN_CODEX_BIN", "").strip()
    if configured_stickman:
        extra.append(configured_stickman)
    if appdata:
        extra.append(str(Path(appdata) / "npm" / "codex.cmd"))
    if local:
        extra.extend([
            str(Path(local) / "Programs" / "codex" / "codex.exe"),
            str(Path(local) / "Microsoft" / "WinGet" / "Links" / "codex.exe"),
        ])
    extra.append(str(Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"))
    return _find_binary("PRODUCTION_CODEX_BIN", ["codex", "codex.cmd"], extra)


def find_antigravity() -> str | None:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    extra = []
    if local:
        extra.append(str(Path(local) / "agy" / "bin" / "agy.exe"))
    extra.append(str(Path.home() / ".local" / "bin" / "agy"))
    return _find_binary("ANTIGRAVITY_CLI_BIN", ["agy", "agy.exe"], extra)


def find_opencode() -> str | None:
    appdata = os.environ.get("APPDATA", "").strip()
    local = os.environ.get("LOCALAPPDATA", "").strip()
    extra = []
    if appdata:
        extra.append(str(Path(appdata) / "npm" / "opencode.cmd"))
    if local:
        extra.extend([
            str(Path(local) / "Programs" / "opencode" / "opencode.exe"),
            str(Path(local) / "Microsoft" / "WinGet" / "Links" / "opencode.exe"),
        ])
    extra.append(str(Path.home() / ".opencode" / "bin" / "opencode.exe"))
    extra.append(str(Path.home() / ".opencode" / "bin" / "opencode"))
    return _find_binary("PRODUCTION_OPENCODE_BIN", ["opencode", "opencode.exe", "opencode.cmd"], extra)


def _opencode_model(settings: dict) -> str:
    selected = str(settings.get("opencode_model") or "").strip()
    return DEFAULT_SETTINGS["opencode_model"] if selected in {"", "ollama/", "opencode/"} else selected


def _model_allowed(model: str, settings: dict) -> bool:
    if settings.get("allow_paid_calls", False):
        return True
    if re.fullmatch(r"ollama/[^\s/]+", model):
        return True
    # Free cloud tiers still require network access and may require login,
    # but never opt into an explicitly metered model.
    if re.fullmatch(r"opencode/[a-zA-Z0-9._-]+-free", model):
        return True
    free_models = {
        name.strip() for name in os.environ.get("PRODUCTION_OPENCODE_FREE_MODELS", "").split(",")
        if name.strip()
    }
    return model in free_models


def find_ollama() -> str | None:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files").strip()
    extra = []
    if local:
        extra.extend([
            str(Path(local) / "Programs" / "Ollama" / "ollama.exe"),
            str(Path(local) / "Microsoft" / "WinGet" / "Links" / "ollama.exe"),
        ])
        winget = Path(local) / "Microsoft" / "WinGet" / "Packages"
        try:
            extra.extend(str(path) for path in winget.glob("Ollama.Ollama_*/*/ollama.exe"))
            extra.extend(str(path) for path in winget.glob("Ollama.Ollama_*/ollama.exe"))
        except OSError:
            pass
    if program_files:
        extra.append(str(Path(program_files) / "Ollama" / "ollama.exe"))
    extra.append(str(Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe"))
    return _find_binary("OLLAMA_BIN", ["ollama", "ollama.exe"], extra)


def _command(executable: str, args: list[str]):
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        return subprocess.list2cmdline([executable, *args]), True
    return [executable, *args], False


def _antigravity_api_key_mode() -> bool:
    config_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        return config.get("modelProvider") == "gemini" and bool(os.environ.get("GEMINI_API_KEY", "").strip())
    except (OSError, ValueError, TypeError):
        return False


def _version(executable: str | None) -> str | None:
    if not executable:
        return None
    command, shell = _command(executable, ["--version"])
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=6, check=False, shell=shell
        )
        lines = (result.stdout or result.stderr).strip().splitlines()
        return lines[0][:100] if result.returncode == 0 and lines else None
    except (OSError, subprocess.SubprocessError):
        return None


def _ollama_info(model: str) -> dict:
    executable = find_ollama()
    version = _version(executable)
    selected = str(model or DEFAULT_SETTINGS["ollama_model"]).strip()
    models = []
    running = False
    try:
        request = urllib.request.Request("http://127.0.0.1:11434/api/tags")
        with urllib.request.urlopen(request, timeout=2.5) as response:
            payload = json.loads(response.read(1_000_000).decode("utf-8"))
        models = [
            str(item.get("name") or item.get("model") or "")
            for item in payload.get("models", [])
            if isinstance(item, dict) and (item.get("name") or item.get("model"))
        ]
        running = True
    except (OSError, ValueError, TypeError, urllib.error.URLError):
        pass
    installed_model = selected in models if selected else False
    codex_harness = bool(find_codex())
    # The local HTTP API is authoritative for text generation. The CLI is
    # optional for direct /api/generate calls; Codex is still required as the
    # agentic harness for Stickman/Ollama mode.
    ready = bool(running and installed_model)
    agent_ready = bool(ready and codex_harness)
    if not running:
        note = (
            "Service Ollama local injoignable sur 127.0.0.1:11434. "
            "Démarre Ollama puis actualise le diagnostic."
        )
    elif not selected:
        note = "Service Ollama actif. Choisis un modèle déjà téléchargé dans le panneau."
    elif not installed_model:
        note = f"Le modèle {selected} n'est pas présent dans ollama list."
    elif not executable:
        note = f"API Ollama prête avec {selected}. CLI introuvable, mais inutile pour la génération de texte ; Codex CLI reste requis pour le mode agent."
    else:
        note = f"Modèle local prêt : {selected}."
    return {
        "installed": bool(executable or running),
        "cli_installed": bool(executable),
        "ready": ready,
        "agent_ready": agent_ready,
        "version": version,
        "service_running": running,
        "model": selected or None,
        "models": models,
        "note": note,
        "requires_codex_harness": True,
        "agent_note": ("Codex CLI requis pour le mode agent local." if not codex_harness else "Harness Codex disponible pour le modèle local."),
    }


def _freellmapi_base_url() -> str:
    """Return the local FreeLLMAPI origin; remote endpoints are intentionally rejected."""
    raw = os.environ.get("FREELLMAPI_URL", "http://127.0.0.1:3001").strip().rstrip("/")
    parsed = urlsplit(raw)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username or parsed.password
        or parsed.path.rstrip("/") not in {"", "/v1"}
        or parsed.query or parsed.fragment
    ):
        raise ValueError(
            "FREELLMAPI_URL doit désigner le service HTTP local (127.0.0.1:3001 par défaut)."
        )
    return f"http://{parsed.netloc}"


def _freellmapi_free_models() -> list[str]:
    return list(dict.fromkeys(
        value.strip()[:180]
        for value in os.environ.get("FREELLMAPI_FREE_TEXT_MODELS", "").split(",")
        if value.strip()
    ))


def _freellmapi_info(model: str = "", settings: dict | None = None) -> dict:
    """Discover OpenAI-compatible text models without exposing the local API key."""
    settings = settings or get_settings()
    selected = str(model or settings.get("freellmapi_model") or "").strip()
    free_models = _freellmapi_free_models()
    api_key = os.environ.get("FREELLMAPI_API_KEY", "").strip()
    models: list[str] = []
    service_running = False
    authenticated = False
    note = ""

    try:
        base = _freellmapi_base_url()
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        request = urllib.request.Request(base + "/v1/models", headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=3.5) as response:
            raw = response.read(1_000_001)
        service_running = True
        authenticated = bool(api_key)
        if not api_key:
            note = "FREELLMAPI_API_KEY manquante : ajoute la clé unifiée dans .env.local ou dans l’environnement du serveur."
        if len(raw) > 1_000_000:
            raise ValueError("Réponse /v1/models trop volumineuse.")
        payload = json.loads(raw.decode("utf-8"))
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) and isinstance(payload, dict):
            rows = payload.get("models", [])
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, str):
                    model_id = row.strip()
                elif isinstance(row, dict):
                    model_id = str(row.get("id") or row.get("name") or "").strip()
                else:
                    model_id = ""
                if model_id and len(model_id) <= 180 and model_id not in models:
                    models.append(model_id)
    except urllib.error.HTTPError as exc:
        service_running = True
        note = (
            "FreeLLMAPI répond, mais la clé API est absente ou refusée."
            if exc.code in {401, 403}
            else "FreeLLMAPI répond, mais l'endpoint /v1/models est introuvable."
            if exc.code == 404
            else f"Erreur HTTP FreeLLMAPI : {exc.code}."
        )
    except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
        note = (
            str(exc)[:220] if isinstance(exc, ValueError)
            else f"FreeLLMAPI injoignable ou réponse invalide ({type(exc).__name__})."
        )

    if not note and not models:
        note = "FreeLLMAPI répond, mais aucun modèle n'est exposé par /v1/models."

    if not selected:
        if settings.get("allow_paid_calls", False):
            selected = models[0] if models else ""
        else:
            selected = next((item for item in models if item in free_models), "")

    model_allowed = bool(selected) and (
        settings.get("allow_paid_calls", False) or selected in free_models
    )
    model_available = bool(selected) and selected in models
    ready = bool(authenticated and model_available and model_allowed)

    if not note and not ready:
        if not selected:
            note = (
                "Aucun modèle texte gratuit autorisé. Renseigne FREELLMAPI_FREE_TEXT_MODELS "
                "avec un identifiant exact confirmé gratuit dans ton compte."
            )
        elif not model_available:
            note = f"Le modèle sélectionné ({selected}) n'est pas exposé par /v1/models."
        else:
            note = "Modèle bloqué par la politique budget zéro : il n'est pas dans l'allowlist gratuite."
    if ready:
        note = (
            f"API locale prête · modèle {selected}. "
            "Le quota distant n'est pas exposé par l'API de modèles."
        )

    return {
        "installed": service_running,
        "service_running": service_running,
        "ready": ready,
        "agent_ready": ready,
        "model": selected or None,
        "models": models,
        "free_models": [item for item in free_models if item in models],
        "has_api_key": bool(api_key),
        "authentication": "accepted" if authenticated else "not_verified",
        "note": note or "FreeLLMAPI non configuré.",
        "quota_source": None,
    }


def _custom_engine_info(provider_id: str, config: dict, settings: dict) -> dict:
    api_key = os.environ.get(config.get("api_key_env", ""), "").strip()
    models = []
    service_running = False
    authenticated = False
    note = ""
    if not api_key:
        note = "Clé API absente du fichier .env.local."
    else:
        try:
            request = urllib.request.Request(
                config["base_url"] + "/models",
                headers={"Accept": "application/json", "Authorization": "Bearer " + api_key},
                method="GET",
            )
            with urllib.request.urlopen(request, timeout=4) as response:
                raw = response.read(1_000_001)
            service_running = True
            authenticated = True
            if len(raw) > 1_000_000:
                raise ValueError("Réponse /models trop volumineuse.")
            payload = json.loads(raw.decode("utf-8"))
            rows = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(rows, list) and isinstance(payload, dict):
                rows = payload.get("models", [])
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, str):
                        model_id = row.strip()
                    elif isinstance(row, dict):
                        model_id = str(row.get("id") or row.get("name") or "").strip()
                    else:
                        model_id = ""
                    if model_id and len(model_id) <= 180 and model_id not in models:
                        models.append(model_id)
        except urllib.error.HTTPError as exc:
            service_running = exc.code in {401, 403, 404}
            note = (
                "Clé API refusée par le fournisseur."
                if exc.code in {401, 403}
                else "Endpoint /models introuvable : vérifie l'URL de base."
                if exc.code == 404
                else f"Erreur HTTP fournisseur : {exc.code}."
            )
        except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
            note = (
                str(exc)[:200] if isinstance(exc, ValueError)
                else f"API inaccessible ou réponse invalide ({type(exc).__name__})."
            )

    selected = config["model"]
    free_models = config.get("free_models", [])
    model_available = selected in models
    model_allowed = bool(settings.get("allow_paid_calls", False) or selected in free_models)
    ready = bool(authenticated and model_available and model_allowed)
    if not note and not ready:
        if not models:
            note = "Aucun modèle retourné par /models."
        elif not model_available:
            note = f"Le modèle {selected} n'est pas exposé par l'API."
        else:
            note = "Modèle bloqué en budget zéro : ajoute son ID à la liste des modèles gratuits confirmés ou autorise les appels payants."
    if ready:
        note = f"API connectée · {selected} · protocole OpenAI-compatible."
    return {
        "id": provider_id,
        "name": config["name"],
        "custom": True,
        "installed": service_running,
        "service_running": service_running,
        "ready": ready,
        "agent_ready": ready,
        "model": selected,
        "models": models,
        "free_models": [item for item in free_models if item in models],
        "has_api_key": bool(api_key),
        "authentication": "accepted" if authenticated else "not_verified",
        "note": note or "Moteur personnalisé non configuré.",
        "quota_source": None,
    }


def get_engine_status(refresh: bool = False) -> dict:
    global _STATUS_CACHE, _STATUS_CACHE_AT
    custom_engines = _sync_custom_providers()
    with _STATUS_LOCK:
        if not refresh and _STATUS_CACHE is not None and time.monotonic() - _STATUS_CACHE_AT < STATUS_TTL_SECONDS:
            return json.loads(json.dumps(_STATUS_CACHE))
    codex = find_codex()
    agy = find_antigravity()
    oc = find_opencode()
    settings = get_settings()
    codex_version = _version(codex)
    agy_version = _version(agy)
    oc_version = _version(oc)
    oc_model = _opencode_model(settings)
    oc_allowed = _model_allowed(oc_model, settings)
    gemini_api_key_mode = _antigravity_api_key_mode()
    allow_gemini_api_key = settings.get("allow_gemini_api_key", False)
    antigravity_ready = bool(agy and agy_version and (
        not gemini_api_key_mode or (allow_gemini_api_key and settings.get("allow_paid_calls", False))
    ))
    antigravity_note = (
        "Mode Gemini API par clé détecté : appels potentiellement facturables. Autorisation désactivée dans Production OS."
        if gemini_api_key_mode and not allow_gemini_api_key
        else "Antigravity CLI détecté ; authentification Google vérifiée au premier lancement."
    )
    result = {
        "codex": {
            "installed": bool(codex and codex_version),
            "ready": bool(codex and codex_version),
            "version": codex_version,
            "authentication": "not_checked",
            "note": "Codex CLI détecté ; authentification et quota vérifiés au premier lancement.",
        } if codex and codex_version else {
            "installed": bool(codex), "ready": False, "version": codex_version,
            "authentication": "not_checked", "note": "Codex CLI introuvable ou non exécutable.",
        },
        "antigravity": {
            "installed": bool(agy and agy_version),
            "ready": antigravity_ready,
            "version": agy_version,
            "authentication": "api_key" if gemini_api_key_mode else "account_or_unknown",
            "note": antigravity_note,
        } if agy and agy_version else {
            "installed": bool(agy), "ready": False, "version": agy_version,
            "authentication": "not_checked", "note": "Antigravity CLI introuvable ou non exécutable.",
        },
        "opencode": {
            "installed": bool(oc and oc_version),
            "ready": bool(oc and oc_version and oc_allowed and (
                not oc_model.startswith("ollama/") or _ollama_info(oc_model.split("/", 1)[1]).get("ready")
            )),
            "version": oc_version,
            "model": oc_model,
            "authentication": "not_checked",
            "note": (
                "OpenCode introuvable : installe le CLI puis sélectionne un modèle."
                if not oc or not oc_version else
                "Modèle potentiellement facturable bloqué par la politique budget zéro."
                if not oc_allowed else
                "OpenCode détecté, modèle gratuit sélectionné. Accès réseau/authentification vérifiés à la première mission."
                if oc_model.startswith("opencode/") else
                "OpenCode détecté. Authentification validée seulement à la première mission."
            ),
        },
        "freellmapi": _freellmapi_info(settings.get("freellmapi_model", ""), settings),
        "ollama": _ollama_info(settings.get("ollama_model", "")),
    }
    for provider_id, config in custom_engines.items():
        result[provider_id] = _custom_engine_info(provider_id, config, settings)
    with _STATUS_LOCK:
        _STATUS_CACHE = result
        _STATUS_CACHE_AT = time.monotonic()
    return json.loads(json.dumps(result))


def provider_order(settings: dict | None = None, ctx: dict | None = None) -> list[str]:
    _sync_custom_providers()
    settings = settings or get_settings()
    ctx = ctx or {}
    return smart_router.provider_order(
        settings,
        str(ctx.get("workflow") or ""),
        str(ctx.get("active_agent") or "content"),
    )


def available_providers(settings: dict | None = None, status: dict | None = None, agentic: bool = False, ctx: dict | None = None) -> list[str]:
    status = status or get_engine_status()
    field = "agent_ready" if agentic else "ready"
    return [provider for provider in provider_order(settings, ctx) if status.get(provider, {}).get(field, status.get(provider, {}).get("ready"))]


def should_fallback(error_text: str) -> bool:
    value = str(error_text or "").lower()
    markers = (
        "429", "rate limit", "rate_limit", "quota", "resource exhausted",
        "usage limit", "limit reached", "exceeded your quota", "quota exceeded",
        "you've hit your usage limit", "you have hit your usage limit",
        "rate exceeded", "capacity exhausted", "billing", "insufficient_quota",
        "temporarily unavailable", "service unavailable", "overloaded",
        "502", "503", "504", "gateway timeout", "authentication required",
        "unauthorized", "invalid api key", "token expired", "sign in",
        "connection reset", "connection refused", "timed out", "timeout",
    )
    return any(marker in value for marker in markers)


def _run_capture(executable: str, args: list[str], prompt: str, timeout: int, provider: str) -> str:
    command, shell = _command(executable, args)
    try:
        result = subprocess.run(
            command, input=prompt, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            check=False, shell=shell
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(provider, f"{provider}: délai dépassé après {timeout}s", True) from exc
    except OSError as exc:
        raise ProviderError(provider, f"{provider}: exécution impossible ({type(exc).__name__})", True) from exc
    combined = (result.stderr or "") + "\n" + (result.stdout or "")
    if result.returncode != 0:
        raise ProviderError(provider, combined[-2400:] or f"{provider}: code de sortie {result.returncode}", True)
    return result.stdout.strip()


def build_codex_text_args(output: Path) -> list[str]:
    return [
        "--cd", str(ROOT), "--sandbox", "read-only", "--ask-for-approval", "never",
        "exec", "--skip-git-repo-check", "--output-last-message", str(output),
        "--json", "-"
    ]


def _generate_codex(prompt: str, timeout: int = 150) -> str:
    executable = find_codex()
    if not executable:
        raise ProviderError("codex", "Codex CLI introuvable", True)
    with tempfile.TemporaryDirectory(prefix="production-os-codex-") as temp:
        output = Path(temp) / "answer.md"
        args = build_codex_text_args(output)
        _run_capture(executable, args, prompt, timeout, "codex")
        if not output.is_file():
            raise ProviderError("codex", "Codex n'a pas fourni de réponse finale.", True)
        answer = output.read_text(encoding="utf-8").strip()
        if not answer:
            raise ProviderError("codex", "Réponse Codex vide.", True)
        return answer


def _generate_antigravity(prompt: str, timeout: int = 150) -> str:
    executable = find_antigravity()
    if not executable:
        raise ProviderError("antigravity", "Antigravity CLI introuvable", True)
    seconds = max(1, int(timeout))
    args = [
        "-p", prompt, "--output-format", "json", "--print-timeout",
        f"{seconds}s", "--mode=plan", "--sandbox"
    ]
    raw = _run_capture(executable, args, "", timeout + 10, "antigravity")
    try:
        envelope = json.loads(raw)
        if envelope.get("status") != "SUCCESS":
            raise ProviderError("antigravity", envelope.get("error") or "Antigravity n'a pas terminé correctement.", True)
        answer = str(envelope.get("response") or "").strip()
    except json.JSONDecodeError:
        answer = raw
    if not answer:
        raise ProviderError("antigravity", "Réponse Antigravity vide.", True)
    return answer


def _generate_opencode(prompt: str, timeout: int = 150) -> str:
    """Read-only OpenCode agent with explicit model and no permission to mutate files."""
    executable = find_opencode()
    if not executable:
        raise ProviderError("opencode", "OpenCode CLI introuvable", True)
    settings = get_settings()
    model = _opencode_model(settings)
    if not _model_allowed(model, settings):
        raise ProviderError("opencode", "Modèle OpenCode non autorisé par le budget zéro", False)
    perms = {"edit": "deny", "bash": "deny", "webfetch": "deny",
             "websearch": "deny", "external_directory": "deny"}
    env = dict(os.environ)
    env["OPENCODE_PERMISSION"] = json.dumps(perms)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"permission": perms})
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
    args = ["run", "--agent", "plan", "--model", model, "--format", "json", prompt[:9000]]
    command, shell = _command(executable, args)
    try:
        result = subprocess.run(
            command, cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            check=False, shell=shell
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError("opencode", "OpenCode : délai dépassé", True) from exc
    except OSError as exc:
        raise ProviderError("opencode", "OpenCode : lancement impossible", True) from exc
    if result.returncode:
        raise ProviderError("opencode", (result.stderr or result.stdout)[-2000:], True)
    parts = []
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        part = event.get("part") or {}
        if event.get("type") == "text" and isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif event.get("type") == "text" and isinstance(event.get("text"), str):
            parts.append(event["text"])
    answer = "\n".join(parts).strip()
    if not answer:
        raise ProviderError("opencode", "OpenCode : aucune réponse textuelle exploitable", True)
    return answer


def _generate_ollama(prompt: str, timeout: int = 180) -> str:
    settings = get_settings()
    model = settings.get("ollama_model") or os.environ.get("OLLAMA_MODEL", "").strip()
    if not model:
        raise ProviderError("ollama", "Aucun modèle Ollama sélectionné.", True)
    payload = json.dumps({
        "model": model, "prompt": prompt[:9000], "stream": False,
        "options": {"temperature": 0.45},
    }).encode("utf-8")
    request = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate", data=payload,
        headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(2_000_000).decode("utf-8"))
        answer = str(data.get("response") or "").strip()
    except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
        raise ProviderError("ollama", f"Ollama indisponible ({type(exc).__name__}).", True) from exc
    if not answer:
        raise ProviderError("ollama", "Réponse Ollama vide.", True)
    return answer


def _generate_freellmapi(prompt: str, timeout: int = 150) -> str:
    """Generate text through the local OpenAI-compatible FreeLLMAPI gateway."""
    settings = get_settings()
    status = _freellmapi_info(settings.get("freellmapi_model", ""), settings)
    if not status.get("ready"):
        raise ProviderError("freellmapi", str(status.get("note") or "FreeLLMAPI non prêt."), True)

    try:
        base = _freellmapi_base_url()
    except ValueError as exc:
        raise ProviderError("freellmapi", str(exc), False) from exc

    api_key = os.environ.get("FREELLMAPI_API_KEY", "").strip()
    model = str(status.get("model") or "")
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt[:9000]}],
        "temperature": 0.45,
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(
        base + "/v1/chat/completions", data=payload, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("Réponse FreeLLMAPI trop volumineuse.")
        data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        retryable = exc.code in {408, 409, 425, 429, 500, 502, 503, 504}
        raise ProviderError(
            "freellmapi", f"FreeLLMAPI HTTP {exc.code} sur chat/completions.", retryable
        ) from exc
    except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
        raise ProviderError(
            "freellmapi", f"FreeLLMAPI indisponible ({type(exc).__name__}).", True
        ) from exc

    choices = data.get("choices", []) if isinstance(data, dict) else []
    message = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
    content = message.get("content", "") if isinstance(message, dict) else ""
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text") or "")
            for part in content if isinstance(part, dict)
        )
    answer = str(content or "").strip()
    if not answer:
        raise ProviderError("freellmapi", "FreeLLMAPI n'a renvoyé aucun contenu textuel.", True)
    return answer


def _generate_custom_engine(provider_id: str, prompt: str, timeout: int = 150) -> str:
    config = get_custom_engines().get(provider_id)
    if not config:
        raise ProviderError(provider_id, "Moteur personnalisé supprimé ou introuvable.", False)
    settings = get_settings()
    status = _custom_engine_info(provider_id, config, settings)
    if not status.get("ready"):
        raise ProviderError(provider_id, str(status.get("note") or "Moteur personnalisé non prêt."), True)
    api_key = os.environ.get(config["api_key_env"], "").strip()
    payload = json.dumps({
        "model": config["model"],
        "messages": [{"role": "user", "content": prompt[:9000]}],
        "temperature": 0.45,
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config["base_url"] + "/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": "Bearer " + api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("Réponse du moteur personnalisé trop volumineuse.")
        data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        retryable = exc.code in {408, 409, 425, 429, 500, 502, 503, 504}
        raise ProviderError(provider_id, f"{config['name']} HTTP {exc.code} sur chat/completions.", retryable) from exc
    except (OSError, ValueError, TypeError, urllib.error.URLError) as exc:
        raise ProviderError(provider_id, f"{config['name']} indisponible ({type(exc).__name__}).", True) from exc
    choices = data.get("choices", []) if isinstance(data, dict) else []
    message = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
    content = message.get("content", "") if isinstance(message, dict) else ""
    if isinstance(content, list):
        content = "\\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict)
        )
    answer = str(content or "").strip()
    if not answer:
        raise ProviderError(provider_id, f"{config['name']} n'a renvoyé aucun contenu textuel.", True)
    return answer


def generate_text(prompt: str, fallback: str, ctx: dict) -> str:
    custom_engines = _sync_custom_providers()
    settings = get_settings()
    status = get_engine_status()
    attempted = []
    generators = {
        "codex": _generate_codex,
        "antigravity": _generate_antigravity,
        "opencode": _generate_opencode,
        "freellmapi": _generate_freellmapi,
        "ollama": _generate_ollama,
    }
    for provider_id in custom_engines:
        generators[provider_id] = lambda prompt, provider_id=provider_id: _generate_custom_engine(provider_id, prompt)
    # Late import avoids a cycle: quota_monitor uses engine_manager's binary discovery.
    import quota_monitor
    for provider in provider_order(settings, ctx):
        if not status.get(provider, {}).get("ready"):
            attempted.append(f"{provider}: non disponible")
            continue
        # Check billing again at invocation time; cached status is not an authorization.
        if not settings.get("allow_paid_calls", False):
            if provider == "opencode" and not _model_allowed(_opencode_model(settings), settings):
                attempted.append("opencode: modèle potentiellement facturable bloqué")
                continue
            if provider == "antigravity" and _antigravity_api_key_mode():
                attempted.append("antigravity: API Gemini facturable bloquée")
                continue
            if provider == "codex" and os.environ.get("OPENAI_API_KEY", "").strip():
                attempted.append("codex: clé OPENAI_API_KEY détectée, mode budget zéro")
                continue
        if settings.get("auto_fallback", True):
            low, info = quota_monitor.quota_exhausted_soon(
                provider, settings.get("switch_at_remaining_percent", 5)
            )
            if low:
                attempted.append(
                    f"{provider}: quota {info['remaining_percent']} % restant, "
                    f"seuil {settings.get('switch_at_remaining_percent', 5)} %"
                )
                continue
        started = time.monotonic()
        try:
            answer = generators[provider](prompt[:9000])
            smart_router.record_attempt(str(ctx.get("workflow", "")), str(ctx.get("active_agent", "content")), provider, True, time.monotonic() - started)
            ctx.setdefault("notes", []).append(f"Génération de texte via {provider}.")
            if attempted:
                ctx["notes"].append("Moteurs indisponibles ou en échec avant succès : " + "; ".join(attempted))
            return answer[:18000]
        except ProviderError as exc:
            smart_router.record_attempt(str(ctx.get("workflow", "")), str(ctx.get("active_agent", "content")), provider, False, time.monotonic() - started)
            attempted.append(f"{provider}: {str(exc)[:240]}")
        except Exception as exc:
            smart_router.record_attempt(str(ctx.get("workflow", "")), str(ctx.get("active_agent", "content")), provider, False, time.monotonic() - started)
            attempted.append(f"{provider}: {type(exc).__name__}")
    if attempted:
        ctx.setdefault("notes", []).append("Aucun moteur IA utilisable ; gabarit déterministe conservé. " + "; ".join(attempted))
    else:
        ctx.setdefault("notes", []).append("Aucun moteur IA n'est configuré ; gabarit déterministe conservé.")
    return fallback
