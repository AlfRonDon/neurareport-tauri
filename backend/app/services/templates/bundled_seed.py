from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Optional

BUNDLED_DIR = Path(__file__).resolve().parent / "bundled"
SEED_FLAG_KEY = "bundled_templates"
TEMPLATE_FILES = ("report_final.html", "contract.json", "mapping_keys.json", "overview.md")

logger = logging.getLogger("neura.templates.bundled")


def _display_name(folder: str) -> str:
    return re.sub(r"^\d+[-_ ]*", "", folder).replace("-", " ").replace("_", " ").strip() or folder


def _template_id(folder: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _display_name(folder).lower()).strip("-")
    return f"bundled-{slug}-pdf"


def _digest(src: Path) -> str:
    h = hashlib.sha256()
    for name in TEMPLATE_FILES:
        f = src / name
        if f.is_file():
            h.update(name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def seed_bundled_templates(
    uploads_root: Path,
    *,
    state: Any = None,
    bundled_dir: Optional[Path] = None,
) -> list[str]:
    """Install the report templates shipped with the app, once per content version.

    Skipped when NEURA_BUNDLED_TEMPLATES=false (plant-specific; use that in builds for other plants).

    A template is (re)installed only when the bundled content hash differs from the
    hash recorded at the last install, so a template the user deleted stays deleted
    until a new app version ships a changed copy. Returns the ids installed.
    """
    if state is None:
        from backend.app.repositories.state.store import state_store as state

    src_root = Path(bundled_dir) if bundled_dir else BUNDLED_DIR
    if not src_root.is_dir():
        logger.warning("bundled_templates_dir_missing path=%s", src_root)
        return []

    installed: list[str] = []
    for src in sorted(p for p in src_root.iterdir() if p.is_dir()):
        try:
            digest = _digest(src)
            tid = _template_id(src.name)
            with state.transaction() as st:
                seen = (st.get("_seed_flags") or {}).get(SEED_FLAG_KEY) or {}
            if seen.get(tid) == digest:
                continue

            tdir = (Path(uploads_root) / tid).resolve()
            tdir.mkdir(parents=True, exist_ok=True)
            for name in TEMPLATE_FILES:
                if (src / name).is_file():
                    shutil.copyfile(src / name, tdir / name)

            keys: list[str] = []
            mk = src / "mapping_keys.json"
            if mk.is_file():
                data = json.loads(mk.read_text(encoding="utf-8"))
                raw = data.get("keys", []) if isinstance(data, dict) else []
                keys = [k for k in raw if isinstance(k, str) and k.strip()]

            state.upsert_template(
                tid,
                name=_display_name(src.name),
                status="approved" if (tdir / "contract.json").exists() else "draft",
                artifacts={},
                connection_id=None,
                mapping_keys=keys,
                template_type="pdf",
            )
            with state.transaction() as st:
                flags = st.get("_seed_flags") or {}
                bundle = dict(flags.get(SEED_FLAG_KEY) or {})
                bundle[tid] = digest
                flags[SEED_FLAG_KEY] = bundle
                st["_seed_flags"] = flags
            installed.append(tid)
            logger.info("bundled_template_installed id=%s", tid)
        except Exception as exc:
            logger.warning("bundled_template_seed_failed folder=%s error=%s", src.name, exc)
    return installed
