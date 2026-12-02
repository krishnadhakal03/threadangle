"""Phase 3, Gate 1 — model registry (the §5 manifest, machine-readable).

``backend/models.local.yaml`` holds one record per model (M1–M8):
id, version, purpose, license, size on disk, VRAM, RAM, typical time,
quality notes, local path, install check, and the approved download
command. This module loads it and answers the one question every
tier asks before it runs: "is this model installed here?"

A model whose file (or import) is absent reports ``installed: False``
and its tier refuses to run — ``require_model()`` raises
:class:`ModelNotInstalledError` with a message naming the approved
download command. Nothing downloads silently: downloads need
``LOCAL_MODEL_ALLOW_DOWNLOAD=1`` plus an explicit approval, and no
code in Gate 1 downloads anything at all.

YAML parsing uses PyYAML when installed and a small purpose-built
fallback parser otherwise (the manifest is flat records only, so the
fallback only needs ``key: value`` lines and ``- item`` lists). The
registry therefore works on the dev VM (PyYAML present) and on a
machine without it.
"""
from __future__ import annotations

import importlib.util
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("threadangle.model_registry")

DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parents[1] / "models.local.yaml"

# Fields that parse as ints in the manifest.
_INT_FIELDS = {"size_mb", "vram_mb", "ram_mb", "typical_time_s"}


class ModelNotInstalledError(RuntimeError):
    """A tier refused to run because its model is not installed locally."""


class RegistryError(RuntimeError):
    """The manifest is missing or unparseable."""


@dataclass
class ModelRecord:
    """One §5 manifest line, plus its live install status."""

    id: str
    version: str = ""
    purpose: str = ""
    license: str = ""
    size_mb: int = 0
    vram_mb: int = 0
    ram_mb: int = 0
    typical_time_s: int = 0
    quality_notes: str = ""
    local_path: str = ""
    install_check: str = "file"  # file | dir | import
    import_name: str = ""
    download_command: str = ""
    gate: str = ""
    adopted: bool = False
    installed: bool = False
    install_detail: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "version": self.version,
            "purpose": self.purpose,
            "license": self.license,
            "size_mb": self.size_mb,
            "vram_mb": self.vram_mb,
            "ram_mb": self.ram_mb,
            "typical_time_s": self.typical_time_s,
            "quality_notes": self.quality_notes,
            "local_path": self.local_path,
            "install_check": self.install_check,
            "import_name": self.import_name,
            "download_command": self.download_command,
            "gate": self.gate,
            "adopted": self.adopted,
            "installed": self.installed,
            "install_detail": self.install_detail,
        }


def _scalar(value: str):
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    low = text.lower()
    if low in {"true", "yes"}:
        return True
    if low in {"false", "no"}:
        return False
    if low in {"null", "~", ""}:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def _parse_simple_yaml(text: str) -> dict:
    """Minimal YAML subset for the flat manifest (no PyYAML needed).

    Handles: a top-level ``models:`` key, ``- key: value`` list items,
    ``key: value`` continuation lines, ``#`` comments, single/double
    quoted scalars. Anything else raises RegistryError — the manifest
    must stay flat, and a fancier manifest must use real PyYAML.
    """
    models: list[dict] = []
    current: dict | None = None
    in_models = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if indent == 0:
            if stripped.startswith("models:"):
                in_models = True
                continue
            raise RegistryError(
                f"simple YAML parser: unexpected top-level line: {line!r}"
            )
        if not in_models:
            raise RegistryError(
                f"simple YAML parser: content before 'models:': {line!r}"
            )
        if stripped.startswith("- "):
            current = {}
            models.append(current)
            rest = stripped[2:].strip()
            if rest:
                if ":" not in rest:
                    raise RegistryError(
                        f"simple YAML parser: bad list item: {line!r}"
                    )
                key, _, value = rest.partition(":")
                current[key.strip()] = _scalar(value)
            continue
        if current is None:
            raise RegistryError(
                f"simple YAML parser: key/value before any list item: {line!r}"
            )
        if ":" not in stripped:
            raise RegistryError(
                f"simple YAML parser: bad line (no ':'): {line!r}"
            )
        key, _, value = stripped.partition(":")
        current[key.strip()] = _scalar(value)
    return {"models": models}


def _load_manifest(path: Path) -> list[dict]:
    if not path.exists():
        raise RegistryError(f"model manifest not found: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-not-found]  # optional dep

        data = yaml.safe_load(text)
    except ImportError:
        data = _parse_simple_yaml(text)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise RegistryError(
            f"model manifest {path} must contain a top-level 'models' list"
        )
    return data["models"]


def _check_installed(record: ModelRecord) -> tuple[bool, str]:
    check = (record.install_check or "file").strip().lower()
    if check == "import":
        name = (record.import_name or record.id).strip()
        found = importlib.util.find_spec(name) is not None
        return found, (
            f"import {name} {'found' if found else 'not installed'}"
        )
    path_text = (record.local_path or "").strip()
    if not path_text:
        return False, "no local_path recorded for this model"
    path = Path(path_text)
    if check == "dir":
        if not path.exists():
            return False, f"directory missing: {path_text}"
        has_files = any(p.is_file() for p in path.iterdir())
        return has_files, (
            f"directory {path_text} "
            + ("contains model files" if has_files else "is empty")
        )
    # file (default)
    if path.exists():
        return True, f"file present: {path_text}"
    return False, f"file missing: {path_text}"


class ModelRegistry:
    """The loaded manifest. Use :func:`get_registry` (cached singleton)."""

    def __init__(self, manifest_path: Path | None = None):
        self.manifest_path = Path(manifest_path or DEFAULT_MANIFEST_PATH)
        self._records: dict[str, ModelRecord] = {}
        self._load()

    def _load(self) -> None:
        for raw in _load_manifest(self.manifest_path):
            if not isinstance(raw, dict) or not raw.get("id"):
                raise RegistryError(
                    f"manifest {self.manifest_path}: every model needs an 'id'"
                )
            record = ModelRecord(
                id=str(raw["id"]),
                version=str(raw.get("version") or ""),
                purpose=str(raw.get("purpose") or ""),
                license=str(raw.get("license") or ""),
                size_mb=int(raw.get("size_mb") or 0),
                vram_mb=int(raw.get("vram_mb") or 0),
                ram_mb=int(raw.get("ram_mb") or 0),
                typical_time_s=int(raw.get("typical_time_s") or 0),
                quality_notes=str(raw.get("quality_notes") or ""),
                local_path=str(raw.get("local_path") or ""),
                install_check=str(raw.get("install_check") or "file"),
                import_name=str(raw.get("import_name") or ""),
                download_command=str(raw.get("download_command") or ""),
                gate=str(raw.get("gate") or ""),
                adopted=bool(raw.get("adopted") or False),
            )
            installed, detail = _check_installed(record)
            record.installed = installed
            record.install_detail = detail
            self._records[record.id] = record
        logger.info(
            "[MODEL_REGISTRY] loaded %d models from %s (%d installed)",
            len(self._records),
            self.manifest_path,
            sum(1 for r in self._records.values() if r.installed),
        )

    def refresh(self) -> None:
        """Re-check install status (after an approved download, e.g.)."""
        self._records.clear()
        self._load()

    def list_models(self) -> list[ModelRecord]:
        return list(self._records.values())

    def get_model(self, model_id: str) -> ModelRecord | None:
        return self._records.get(model_id)

    def is_installed(self, model_id: str) -> bool:
        record = self._records.get(model_id)
        return bool(record and record.installed)

    def require_model(self, model_id: str) -> ModelRecord:
        """Return the record, or refuse loudly with the download command.

        A tier calls this before it loads anything: an absent model is
        a visible refusal naming the approved download — never a silent
        download and never a silent fallback.
        """
        record = self._records.get(model_id)
        if record is None:
            raise ModelNotInstalledError(
                f"unknown model {model_id!r} — not in {self.manifest_path}"
            )
        if not record.installed:
            raise ModelNotInstalledError(
                f"model {model_id} is not installed locally "
                f"({record.install_detail}). Approved download "
                f"(needs explicit approval, {record.size_mb} MB): "
                f"{record.download_command or '(no download command recorded)'}"
            )
        return record


_registry: ModelRegistry | None = None


def get_registry(manifest_path: Path | None = None) -> ModelRegistry:
    """Cached registry (pass a path only in tests / scripts)."""
    global _registry
    if _registry is None or manifest_path is not None:
        _registry = ModelRegistry(manifest_path)
    return _registry


def reset_registry_for_tests() -> None:
    global _registry
    _registry = None


def downloads_allowed() -> bool:
    """``LOCAL_MODEL_ALLOW_DOWNLOAD=1`` — off by default (Gate 1: 0)."""
    return str(os.getenv("LOCAL_MODEL_ALLOW_DOWNLOAD", "0")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
