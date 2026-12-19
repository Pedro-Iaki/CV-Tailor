"""Paths, environment settings and output naming.

Two layouts:
- Source checkout: data/, output/ and .env in the repository (as before).
- Portable app (the packaged CV Tailor.exe, or CV_PORTABLE=1): everything lives next
  to the executable, so the folder can be moved or copied as a whole:
  Data/ (settings.env, master.yaml, applications.db, variants/, webview cache) and
  Output/ (PDFs). Nothing is written to the registry or the user profile.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FROZEN = bool(getattr(sys, "frozen", False))  # running as the PyInstaller-built app
# Read-only resources (templates) ship inside the app bundle when frozen.
RESOURCES = Path(getattr(sys, "_MEIPASS", ROOT)) if FROZEN else ROOT
TEMPLATES_DIR = RESOURCES / "templates"
# The placeholder master a new user starts from (also the README's example).
SAMPLE_MASTER = RESOURCES / "examples" / "master.sample.yaml"

DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_PDF_NAME = "{name}_CV_{role}_{LANG}"


def is_portable() -> bool:
    return FROZEN or os.environ.get("CV_PORTABLE", "").strip().lower() in ("1", "true", "yes", "on")


def app_home() -> Path:
    """The portable app's folder (next to the exe), or the repository."""
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(os.environ.get("CV_APP_HOME") or ROOT)


def default_dirs() -> tuple[Path, Path, Path]:
    """(data dir, output dir, settings file) for the current layout."""
    home = app_home()
    if is_portable():
        return home / "Data", home / "Output", home / "Data" / "settings.env"
    return ROOT / "data", ROOT / "output", ROOT / ".env"


def settings_path() -> Path:
    return default_dirs()[2]


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    load_dotenv(settings_path(), override=False)  # real environment variables win


@dataclass
class Config:
    data_dir: Path
    output_dir: Path
    master_path: Path
    variants_dir: Path
    db_path: Path
    model: str
    effort: str | None
    route_threshold: float
    pdf_name: str
    allow_generation: bool = False  # opt-in: LLM-drafted text, approved item by item
    llm_base_url: str | None = None  # set: use a local OpenAI-compatible server instead of Anthropic
    llm_api_key: str | None = None
    llm_timeout: float = 600.0
    llm_reasoning: str | None = None  # local server only: reasoning_effort (low/medium/high)
    # Local server only: output-token cap per call, thinking included. Keep it at most
    # the server's context window minus the prompt (about 4.5k tokens).
    llm_max_tokens: int = 4096
    # Careful mode (careful.py): free-text analysis, selection, one review round.
    careful: bool = False
    # Reasoning for careful mode's two free-text passes on a local server ("" = the
    # model's default, which for Qwen means thinking on). None: same as llm_reasoning.
    careful_reasoning: str | None = None
    embed_model: str | None = None  # Ollama embedding model for relevance hints (optional)
    pdf_engine: str = "auto"  # auto | browser (Edge/Chrome) | weasyprint

    @property
    def master_history_dir(self) -> Path:
        """Earlier versions of master.yaml kept by the desktop app's builder (for undo)."""
        return self.data_dir / "master-history"

    @property
    def worked_examples_path(self) -> Path:
        return self.data_dir / "worked_examples.yaml"

    @classmethod
    def from_env(cls) -> "Config":
        _load_dotenv()
        default_data, default_output, _ = default_dirs()
        data_dir = Path(os.environ.get("CV_DATA_DIR") or default_data)
        output_dir = Path(os.environ.get("CV_OUTPUT_DIR") or default_output)
        master = Path(os.environ.get("CV_MASTER") or data_dir / "master.yaml")
        try:
            threshold = float(os.environ.get("ROUTE_THRESHOLD") or 0.6)
        except ValueError:
            threshold = 0.6
        effort = os.environ.get("CV_EFFORT", "low").strip() or None
        try:
            timeout = float(os.environ.get("CV_LLM_TIMEOUT") or 600)
        except ValueError:
            timeout = 600.0
        try:
            max_tokens = max(256, int(os.environ.get("CV_LLM_MAX_TOKENS") or 4096))
        except ValueError:
            max_tokens = 4096
        return cls(
            data_dir=data_dir,
            output_dir=output_dir,
            master_path=master,
            variants_dir=data_dir / "variants",
            db_path=data_dir / "applications.db",
            model=os.environ.get("CV_MODEL") or DEFAULT_MODEL,
            effort=effort,
            route_threshold=threshold,
            pdf_name=os.environ.get("CV_PDF_NAME") or DEFAULT_PDF_NAME,
            allow_generation=os.environ.get("CV_ALLOW_GENERATION", "").strip().lower()
            in ("1", "true", "yes", "on"),
            llm_base_url=os.environ.get("CV_LLM_BASE_URL", "").strip() or None,
            llm_api_key=os.environ.get("CV_LLM_API_KEY", "").strip() or None,
            llm_timeout=timeout,
            llm_reasoning=os.environ.get("CV_LLM_REASONING", "").strip().lower() or None,
            llm_max_tokens=max_tokens,
            careful=os.environ.get("CV_LLM_MODE", "").strip().lower() == "careful",
            careful_reasoning=_careful_reasoning(os.environ.get("CV_LLM_CAREFUL_REASONING")),
            embed_model=os.environ.get("CV_LLM_EMBED_MODEL", "").strip() or None,
            pdf_engine=os.environ.get("CV_PDF_ENGINE", "").strip().lower() or "auto",
        )


# ---------------------------------------------------------------- naming

def strip_accents(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return "".join(c for c in norm if not unicodedata.combining(c))


def filename_part(text: str, max_len: int = 60) -> str:
    """'João Silva' -> 'Joao_Silva'. Any non [A-Za-z0-9] run becomes '_'."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", strip_accents(text or "")).strip("_")
    return s[:max_len].rstrip("_") or "x"


def folder_slug(text: str, max_len: int = 60) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", strip_accents(text or "").lower()).strip("-")
    return s[:max_len].rstrip("-") or "x"


def app_folder_name(app_id: int, date: str, company: str) -> str:
    return f"{app_id:04d}_{date}_{folder_slug(company)}"


def pdf_filename(template: str, *, name: str, role: str, lang: str, company: str = "") -> str:
    fields = {
        "name": filename_part(name),
        "role": filename_part(role),
        "company": filename_part(company),
        "LANG": lang.upper(),
        "lang": lang.lower(),
    }
    try:
        base = template.format(**fields)
    except (KeyError, IndexError, ValueError):
        base = DEFAULT_PDF_NAME.format(**fields)
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("_")[:120]
    return f"{base}.pdf"


def _careful_reasoning(value: str | None) -> str | None:
    """CV_LLM_CAREFUL_REASONING: unset -> None (same as CV_LLM_REASONING); "default" or
    set but empty -> "" (the model's own default, which for Qwen means thinking on)."""
    if value is None:
        return None
    value = value.strip().lower()
    return "" if value in ("", "default") else value


def normalize_key(text: str) -> str:
    """Lowercase, accent-free, punctuation-free text for comparisons."""
    s = re.sub(r"[^a-z0-9]+", " ", strip_accents(text or "").lower())
    return " ".join(s.split())


def company_key(company: str, role: str) -> str:
    return f"{normalize_key(company)}|{normalize_key(role)}"
