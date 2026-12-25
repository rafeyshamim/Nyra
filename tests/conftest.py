"""Test setup: runs before the app is imported, so a developer's own .env and database stay untouched."""
import asyncio
import importlib.util
import os
import sys
import tempfile
import types

import pytest

_tmp_dir = tempfile.TemporaryDirectory(prefix="nyra-tests-")
os.environ.update(
    DATABASE_URL=f"sqlite+aiosqlite:///{_tmp_dir.name}/test.db",
    TELEPHONY_PROVIDER="sip",
    TELEPHONY_WEBHOOK_TOKEN="test-webhook-token",
    PUBLIC_BASE_URL="http://localhost:8000",
    WHATSAPP_PROVIDER="mock",
    WHATSAPP_TOKEN="",
    WHATSAPP_RECIPIENT_NUMBER="",
    WHATSAPP_VERIFY_TOKEN="",
    WHATSAPP_APP_SECRET="",
    DASHBOARD_TOKEN="",
    CORS_ALLOWED_ORIGINS="",
    ALLOW_INSECURE_WEBHOOKS="false",
)

collect_ignore = []

# CI installs requirements-test.txt, which leaves out the speech models.
if importlib.util.find_spec("faster_whisper") is None:
    stub = types.ModuleType("faster_whisper")
    stub.WhisperModel = type("WhisperModel", (), {"__init__": lambda self, *args, **kwargs: None})
    sys.modules["faster_whisper"] = stub
    collect_ignore.append("test_stt.py")


@pytest.fixture(scope="session", autouse=True)
def _create_tables():
    from app.database.session import init_db

    asyncio.run(init_db())
