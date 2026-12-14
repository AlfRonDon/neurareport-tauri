# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for NeuraReport desktop backend sidecar.

Run from the repo root:
  cd /home/rohith/desktop/neurareport-tauri
  .venv/bin/pyinstaller backend/neurareport-backend.spec
"""
import os
import sys
from pathlib import Path

repo_root = Path(SPECPATH).parent  # /home/rohith/desktop/neurareport-tauri
backend_dir = repo_root / 'backend'

print(f"[SPEC DEBUG] repo_root = {repo_root}")
print(f"[SPEC DEBUG] backend_dir = {backend_dir}")
print(f"[SPEC DEBUG] backend_dir.exists() = {backend_dir.exists()}")

# Verify critical files exist
_critical_check = backend_dir / 'app' / 'repositories' / 'state' / 'store.py'
print(f"[SPEC DEBUG] {_critical_check} exists = {_critical_check.exists()}")

# --- Auto-discover ALL backend.* modules so nothing is missed ---
_auto_backend = []
for py_file in sorted(backend_dir.rglob('*.py')):
    rel = py_file.relative_to(repo_root)
    # Skip tests, migrations, .venv, __pycache__
    parts = rel.parts
    if any(skip in parts for skip in ('tests', '.venv', '__pycache__', 'migrations')):
        continue
    # Convert path to module name: backend/app/foo.py -> backend.app.foo
    if rel.name == '__init__.py':
        mod = '.'.join(parts[:-1])
    else:
        mod = '.'.join(parts)[:-3]  # strip .py
    if mod:
        _auto_backend.append(mod)

print(f"[SPEC DEBUG] Auto-discovered {len(_auto_backend)} backend modules")
# Print all modules containing 'repositories' or 'state'
_repo_mods = [m for m in _auto_backend if 'repositor' in m or '.state' in m]
print(f"[SPEC DEBUG] Repository/state modules: {_repo_mods}")

# Also use collect_submodules as belt-and-suspenders
try:
    # Ensure backend is importable from the spec
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from PyInstaller.utils.hooks import collect_submodules, collect_data_files
    _collected = collect_submodules('backend')
    print(f"[SPEC DEBUG] collect_submodules found {len(_collected)} modules")
    _collected_repo = [m for m in _collected if 'repositor' in m or '.state' in m]
    print(f"[SPEC DEBUG] collect_submodules repo/state: {_collected_repo}")
    # Merge: use union of both approaches
    _all_mods = sorted(set(_auto_backend) | set(_collected))
    print(f"[SPEC DEBUG] Merged total: {len(_all_mods)} modules")
except Exception as e:
    print(f"[SPEC DEBUG] collect_submodules failed: {e}")
    _all_mods = _auto_backend

# --- Hidden imports: auto-discovered + collected + known dynamic imports ---
hidden_imports = _all_mods + [
    # uvicorn internals
    'uvicorn.logging',
    'uvicorn.loops',
    'uvicorn.loops.auto',
    'uvicorn.protocols',
    'uvicorn.protocols.http',
    'uvicorn.protocols.http.auto',
    'uvicorn.protocols.http.h11_impl',
    'uvicorn.protocols.http.httptools_impl',
    'uvicorn.protocols.websockets',
    'uvicorn.protocols.websockets.auto',
    'uvicorn.protocols.websockets.wsproto_impl',
    'uvicorn.lifespan',
    'uvicorn.lifespan.on',
    'uvicorn.lifespan.off',
    # SQLAlchemy dialects
    'sqlalchemy.dialects.sqlite',
    'aiosqlite',
    'sqlmodel',
    # FastAPI / Pydantic
    'fastapi',
    'pydantic',
    'pydantic_settings',
    'pydantic.deprecated.decorator',
    'multipart',
    # Email validator (often missed)
    'email_validator',
    # Starlette internals
    'starlette.responses',
    'starlette.routing',
    'starlette.middleware',
    'starlette.middleware.cors',
    # Playwright (PDF generation via bundled Chromium)
    'playwright',
    'playwright.sync_api',
    'playwright.async_api',
    'playwright._impl',
    'playwright._impl._driver',
    'playwright._impl._transport',
    'playwright._impl._connection',
    'playwright._impl._browser_type',
    'playwright._impl._browser',
    'playwright._impl._page',
    # Playwright dependencies (required at runtime, often missed)
    'greenlet',
    'pyee',
    'pyee.base',
    'pyee.cls',
    # XML processing (used by docx_export)
    'lxml',
    'lxml.etree',
    'lxml.html',
    # HTTP clients (used by integrations, enrichment, webhooks)
    'aiohttp',
    'bs4',
    'httpx',
    'httpx._transports',
    'httpx._transports.default',
    # Document processing (lazy imports inside functions)
    'fitz',
    'pdfplumber',
    'docx',
    'html2docx',
    'pdf2docx',
    'pptx',
    'ebooklib',
    'reportlab',
    'openpyxl',
    'xlrd',
    'html2text',
    # Image / scientific (inside try/except blocks)
    'cv2',
    'skimage',
    'skimage.metrics',
    'numpy',
    'pandas',
    'duckdb',
    'scipy',
    'scipy.stats',
    # General utilities (lazy imports)
    'bleach',
    'filelock',
    'yaml',
    'jinja2',
    'jsonschema',
    'cryptography',
    'cryptography.fernet',
    'apscheduler',
    'apscheduler.schedulers.asyncio',
    'apscheduler.executors.asyncio',
    'apscheduler.triggers.interval',
    # LLM clients
    'openai',
    'instructor',
    'tiktoken',
    'litellm',
]

# --- Data files needed at runtime ---
datas = []

# Playwright driver (node binary + scripts) — needed for PDF generation.
# IMPORTANT: Exclude browser binaries (chromium, firefox, webkit) — they are
# 400MB+ and cause NSIS extraction failures (antivirus blocks chrome.dll).
# The desktop app uses system Chrome/Edge via channel="msedge"/"chrome" instead,
# falling back to runtime download if no system browser is available.
try:
    _pw_datas = collect_data_files('playwright', include_py_files=False)
    # Filter out browser binaries — only keep the driver (node + CLI scripts)
    _pw_datas = [
        (src, dest) for src, dest in _pw_datas
        if 'chromium' not in src.lower()
        and 'firefox' not in src.lower()
        and 'webkit' not in src.lower()
        and 'playwright-browsers' not in src.lower()
        and 'ms-playwright' not in src.lower()
        # Exclude Vite browser stubs — deeply nested paths exceed Windows 260-char limit
        and '/vite/' not in src
        and '\\vite\\' not in src
    ]
    datas.extend(_pw_datas)
    print(f"[SPEC DEBUG] Playwright data files (driver only): {len(_pw_datas)} entries")
except Exception as e:
    print(f"[SPEC DEBUG] Playwright data collection skipped: {e}")

# JSON schemas loaded at module level by validation.py
schemas_dir = backend_dir / 'app' / 'schemas'
if schemas_dir.exists():
    datas.append((str(schemas_dir), 'backend/app/schemas'))

# JSON schemas used by validation helpers
json_schemas_dir = backend_dir / 'app' / 'services' / 'utils' / 'json_schemas'
if json_schemas_dir.exists():
    datas.append((str(json_schemas_dir), 'backend/app/services/utils/json_schemas'))

# RBAC model and policy files (casbin)
rbac_dir = backend_dir / 'app' / 'services' / 'rbac'
for rbac_file in ['model.conf', 'policy.csv']:
    rbac_path = rbac_dir / rbac_file
    if rbac_path.exists():
        datas.append((str(rbac_path), 'backend/app/services/rbac'))

# Prompt YAML templates
prompts_dir = backend_dir / 'app' / 'services' / 'prompts' / 'registry'
if prompts_dir.exists():
    datas.append((str(prompts_dir), 'backend/app/services/prompts/registry'))

# Database migrations
migrations_dir = backend_dir / 'app' / 'services' / 'db' / 'migrations'
if migrations_dir.exists():
    datas.append((str(migrations_dir), 'backend/app/services/db/migrations'))

# Report templates shipped with the app (seeded on first start)
bundled_templates_dir = backend_dir / 'app' / 'services' / 'templates' / 'bundled'
if bundled_templates_dir.exists():
    datas.append((str(bundled_templates_dir), 'backend/app/services/templates/bundled'))

# Version info
version_file = backend_dir / 'app' / 'version.json'
if version_file.exists():
    datas.append((str(version_file), 'backend/app'))

# Alembic config
alembic_ini = backend_dir / 'alembic.ini'
if alembic_ini.exists():
    datas.append((str(alembic_ini), 'backend'))

a = Analysis(
    [str(backend_dir / 'desktop_entry.py')],
    pathex=[str(repo_root)],
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(backend_dir / 'runtime_debug_hook.py')],
    excludes=[
        # Exclude heavy optional deps not needed for desktop SQLite mode
        'psycopg2',
        'asyncpg',
        'pymysql',
        'pymongo',
        'elasticsearch',
        'redis',
        'dramatiq',
        'celery',
        'boto3',
        'botocore',
        'google',
        'azure',
        'dropbox',
        'msal',
        'notion_client',
        'slack_sdk',
        'pymsteams',
        'sentence_transformers',
        'torch',
        'transformers',
        'spacy',
        'sklearn',
        'scikit-learn',
        'statsmodels',
        # 'playwright' — INCLUDED for PDF generation
        'opentelemetry',
        'prometheus_client',
        'sentry_sdk',
        'hvac',
        'casbin',
        'strawberry',
        'prefect',
    ],
    # CRITICAL: noarchive=True is REQUIRED. Multiple modules use Path(__file__)
    # to locate data files (schemas, prompts, RBAC configs) at import time.
    # With noarchive=True, .pyc files are on disk next to data files so these
    # paths resolve correctly. Removing this will break validation, prompts,
    # and connector auto-registration.
    noarchive=True,
)

pyz = PYZ(a.pure)

# One-dir mode: exe is a small launcher, COLLECT gathers all files into a folder.
# This avoids one-file CArchive/PYZ extraction issues on Windows.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='neurareport-backend',
    strip=False,
    upx=False,  # UPX-packed DLLs decompress on every launch and slow startup
    console=False,  # No visible CMD window; Tauri captures stdout/stderr via Stdio::piped()
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name='neurareport-backend',
)
