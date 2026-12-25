import asyncio
import hashlib
import hmac
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.api import routes_telephony
from app.audio.audio_buffer import AudioStreamBuffer
from app.config.settings import Settings, settings
from app.database.session import get_db_session
from app.main import app
from app.telephony.exotel import ExotelAgentStreamProvider
from app.whatsapp.commands import WhatsAppCommandProcessor

WEBHOOK = {"X-Webhook-Token": "test-webhook-token"}
OWNER = "+919876543210"

remote = TestClient(app, base_url="http://nyra.example", client=("203.0.113.9", 50000))
local = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))


@pytest.fixture(autouse=True)
def clear_cookies():
    remote.cookies.clear()
    local.cookies.clear()


# --- Telephony webhooks -----------------------------------------------------------

@pytest.mark.parametrize("path", ["/call/incoming", "/call/status", "/webhooks/telephony", "/call/sip/event"])
def test_telephony_webhooks_reject_missing_and_wrong_token(path):
    assert remote.post(path, json={"CallSid": "auth_1"}).status_code == 401
    assert remote.post(path, json={"CallSid": "auth_1"}, headers={"X-Webhook-Token": "wrong"}).status_code == 401


@pytest.mark.parametrize("path", ["/call/incoming", "/call/status", "/webhooks/telephony", "/call/sip/event"])
def test_telephony_webhooks_fail_closed_without_configured_token(monkeypatch, caplog, path):
    monkeypatch.setattr(settings, "telephony_webhook_token", "")
    with caplog.at_level(logging.ERROR):
        assert remote.post(path, json={"CallSid": "auth_2"}).status_code == 401
    assert "TELEPHONY_WEBHOOK_TOKEN is not set" in caplog.text


def test_insecure_switch_allows_webhooks_without_token(monkeypatch):
    monkeypatch.setattr(settings, "telephony_webhook_token", "")
    monkeypatch.setattr(settings, "allow_insecure_webhooks", True)
    assert remote.post("/call/incoming", json={"CallSid": "auth_3"}).status_code == 200


def test_insecure_switch_does_not_disable_a_configured_token(monkeypatch):
    monkeypatch.setattr(settings, "allow_insecure_webhooks", True)
    assert remote.post("/call/incoming", json={"CallSid": "auth_4"}).status_code == 401


def test_query_token_works_next_to_unrelated_authorization_header():
    response = remote.post(
        "/call/incoming?token=test-webhook-token",
        json={"CallSid": "auth_5"},
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    assert response.status_code == 200


@pytest.mark.parametrize("call_id", ['x"/><Evil/>', "a/../b", "x');alert(1)//", "a" * 129])
def test_unsafe_call_ids_are_rejected(call_id):
    response = remote.post("/call/incoming", json={"CallSid": call_id}, headers=WEBHOOK)
    assert response.status_code == 400


def test_non_string_webhook_fields_do_not_crash():
    payload = {"CallSid": 12345, "From": 9812345678, "Status": 7}
    assert remote.post("/call/incoming", json=payload, headers=WEBHOOK).status_code == 200
    assert remote.post("/call/status", json=payload, headers=WEBHOOK).status_code == 200


def test_form_encoded_webhook_is_parsed():
    """Needs python-multipart; without it the fields were silently dropped."""
    response = remote.post(
        "/call/incoming",
        data={"CallSid": "form_1", "From": "9812345678"},
        headers={**WEBHOOK, "Accept": "application/json"},
    )
    assert response.json()["call_id"] == "form_1"
    assert response.json()["phone_number"] == "+919812345678"


def test_status_webhook_does_not_log_token_or_phone_number(caplog):
    with caplog.at_level(logging.INFO):
        remote.post(
            "/call/status?token=test-webhook-token",
            json={"CallSid": "log_1", "Status": "ringing", "From": "+919800011122"},
        )
    app_log = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("nyra"))
    assert "log_1" in app_log
    assert "test-webhook-token" not in app_log
    assert "919800011122" not in app_log


# --- WhatsApp webhook ---------------------------------------------------------------

def whatsapp_body(text="REMIND 10AM", sender=OWNER.lstrip("+")):
    message = {"id": "wamid.1", "type": "text", "from": sender, "text": {"body": text}}
    return json.dumps({"entry": [{"changes": [{"value": {"messages": [message]}}]}]}).encode()


def sign(body, secret="app-secret"):
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


def count_reminders():
    from app.database.models import Task
    from app.database.session import AsyncSessionLocal

    async def run():
        async with AsyncSessionLocal() as db:
            return len((await db.execute(select(Task).where(Task.type == "reminder"))).scalars().all())

    return asyncio.run(run())


@pytest.fixture
def whatsapp(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "app-secret")
    monkeypatch.setattr(settings, "whatsapp_recipient_number", OWNER)


def test_whatsapp_accepts_signed_owner_command(whatsapp):
    before = count_reminders()
    body = whatsapp_body()
    assert remote.post("/webhooks/whatsapp", content=body, headers=sign(body)).status_code == 200
    assert count_reminders() == before + 1


def test_whatsapp_rejects_unsigned_wrong_and_tampered(whatsapp):
    before = count_reminders()
    body = whatsapp_body()
    for headers in ({}, sign(body, "other"), sign(body + b" "), {"X-Hub-Signature-256": "sha256="}):
        assert remote.post("/webhooks/whatsapp", content=body, headers=headers).status_code == 401
    assert count_reminders() == before


def test_whatsapp_fails_closed_without_app_secret(whatsapp, monkeypatch, caplog):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    body = whatsapp_body()
    assert remote.post("/webhooks/whatsapp", content=body, headers=sign(body, "")).status_code == 401
    assert "WHATSAPP_APP_SECRET is not set" in caplog.text

    monkeypatch.setattr(settings, "allow_insecure_webhooks", True)
    assert remote.post("/webhooks/whatsapp", content=body).status_code == 200


def test_whatsapp_commands_refused_without_owner_number(whatsapp, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_recipient_number", "")
    monkeypatch.setattr(settings, "allow_insecure_webhooks", True)
    assert WhatsAppCommandProcessor().is_authorized(OWNER) is False
    before = count_reminders()
    body = whatsapp_body()
    remote.post("/webhooks/whatsapp", content=body, headers=sign(body))
    assert count_reminders() == before


def test_whatsapp_logs_no_message_text_or_number(whatsapp, caplog):
    for sender in (OWNER.lstrip("+"), "15550001111"):
        body = whatsapp_body("REMIND private-dentist", sender)
        with caplog.at_level(logging.INFO):
            remote.post("/webhooks/whatsapp", content=body, headers=sign(body))
    app_log = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("nyra"))
    assert "wamid.1" in app_log
    assert "dentist" not in app_log.lower()
    assert "9876543210" not in app_log and "15550001111" not in app_log


def test_whatsapp_invalid_json_is_a_client_error(whatsapp):
    assert remote.post("/webhooks/whatsapp", content=b"{", headers=sign(b"{")).status_code == 400


def test_whatsapp_verification_handshake(monkeypatch):
    def verify(token):
        params = {"hub.mode": "subscribe", "hub.verify_token": token, "hub.challenge": "42"}
        return remote.get("/webhooks/whatsapp", params=params)

    assert verify("").status_code == 403

    monkeypatch.setattr(settings, "whatsapp_verify_token", "verify-me")
    assert verify("wrong").status_code == 403
    assert verify("é").status_code == 403
    assert verify("verify-me").text == "42"


@pytest.mark.asyncio
async def test_call_summary_is_never_addressed_to_the_caller():
    from app.conversation.state import CallSession
    from app.database.models import OutboxNotification
    from app.database.session import AsyncSessionLocal
    from app.llm.schemas import CallAnalysisResult
    from app.postcall.analyzer import PostCallProcessor

    processor = PostCallProcessor(llm_provider=MagicMock())
    processor.analyzer.analyze_transcript = AsyncMock(return_value=CallAnalysisResult(intent="i", summary="s", requested_action="a"))
    async with AsyncSessionLocal() as db:
        await processor.process_completed_call(db, CallSession("summary_1", "+919800011133"))
        rows = await db.execute(select(OutboxNotification).where(OutboxNotification.call_id == "summary_1"))
        assert rows.scalars().all() == []


# --- Dashboard ------------------------------------------------------------------------

DASHBOARD_PATHS = ["/api/dashboard/stats", "/api/dashboard/calls", "/api/dashboard/calls/none"]


@pytest.mark.parametrize("path", DASHBOARD_PATHS)
def test_dashboard_without_token_is_local_only(path):
    assert local.get(path).status_code in (200, 404)
    response = remote.get(path)
    assert response.status_code == 401
    assert "DASHBOARD_TOKEN" in response.json()["detail"]


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Forwarded-For": "127.0.0.1"},
        {"X-Forwarded-Host": "abc.ngrok.app"},
        {"X-Forwarded-Proto": "https"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Real-IP": "127.0.0.1"},
        {"Host": "rebound.example"},
    ],
)
def test_dashboard_tunnelled_or_rebound_request_is_not_local(headers):
    assert local.get("/api/dashboard/stats", headers=headers).status_code == 401


def test_dashboard_remote_client_cannot_claim_localhost_host():
    assert remote.get("/api/dashboard/stats", headers={"Host": "localhost"}).status_code == 401


def test_dashboard_token_as_bearer(monkeypatch):
    monkeypatch.setattr(settings, "dashboard_token", "dash-secret")
    assert local.get("/api/dashboard/stats").status_code == 401
    assert remote.get("/api/dashboard/stats", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert remote.get("/api/dashboard/stats", headers={"Authorization": "Bearer dash-secret"}).status_code == 200


def test_dashboard_login_cookie(monkeypatch):
    monkeypatch.setattr(settings, "dashboard_token", "dash-secret")
    assert remote.post("/api/dashboard/login", json={"token": "nope"}).status_code == 401

    response = remote.post("/api/dashboard/login", json={"token": "dash-secret"}, headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=strict" in cookie.lower() and "Secure" in cookie
    assert "dash-secret" not in cookie

    session = re.match(r"nyra_session=([^;]+)", cookie).group(1)
    assert remote.get("/api/dashboard/stats", headers={"Cookie": f"nyra_session={session}"}).status_code == 200

    expires, signature = session.split(".")
    forged = f"{int(expires) + 1}.{signature}"
    assert remote.get("/api/dashboard/stats", headers={"Cookie": f"nyra_session={forged}"}).status_code == 401

    monkeypatch.setattr(settings, "dashboard_token", "rotated")
    assert remote.get("/api/dashboard/stats", headers={"Cookie": f"nyra_session={session}"}).status_code == 401


def test_dashboard_login_impossible_without_configured_token():
    assert remote.post("/api/dashboard/login", json={"token": ""}).status_code == 401


def test_health_hides_details_and_llm_from_anonymous_callers(monkeypatch):
    from app.api import routes_health

    llm = MagicMock()
    monkeypatch.setattr(routes_health, "OllamaLLMProvider", llm)
    assert remote.get("/health").json() == {"status": "online"}
    llm.assert_not_called()


def test_dashboard_page_renders_call_data_as_text():
    """Runs the real page script in Node with a fake DOM that records every innerHTML write."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    page = Path(__file__).resolve().parent.parent / "dashboard" / "templates" / "index.html"
    script = re.search(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S).group(1)
    harness = """
const html = [], text = [];
class Node {
  constructor() { this.style = {}; }
  set innerHTML(v) { html.push(String(v)); } get innerHTML() { return ''; }
  set textContent(v) { text.push(String(v)); }
  set innerText(v) { text.push(String(v)); }
  append(...n) { n.forEach(x => typeof x === 'string' && text.push(x)); }
  appendChild(n) {} addEventListener() {}
}
const byId = {};
const document = { createElement: () => new Node(), getElementById: id => byId[id] ??= new Node() };
const evil = '<img src=x onerror=alert(1)>';
const call = { call_id: evil, caller_name: evil, phone_number: evil, intent: evil, priority: evil,
  summary: evil, requested_action: evil, duration_seconds: 1, messages: [{ role: 'user', content: evil }] };
const fetch = async url => ({ ok: true, status: 200,
  json: async () => url.endsWith('/calls') ? { calls: [call] } : call });
"""
    footer = """
;(async () => {
  await fetchCalls(); await openCallModal('x');
  console.log(JSON.stringify({ html, text }));
})();
"""
    result = subprocess.run(["node", "-e", harness + script + footer], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout.strip().splitlines()[-1])
    assert not any("onerror" in chunk for chunk in output["html"])
    assert sum("onerror" in chunk for chunk in output["text"]) >= 6


# --- CORS and request size ----------------------------------------------------------------

def test_cors_is_same_origin_by_default():
    response = local.get("/api/dashboard/stats", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_cors_configured_origins():
    from app.main import configure_cors

    def headers_for(setting, origin):
        target = FastAPI()
        configure_cors(target, setting)
        return TestClient(target).get("/", headers={"Origin": origin}).headers

    allowed = headers_for("https://a.example, https://b.example/", "https://b.example")
    assert allowed["access-control-allow-origin"] == "https://b.example"
    assert "access-control-allow-origin" not in headers_for("https://a.example", "https://evil.example")
    assert "access-control-allow-credentials" not in headers_for("*", "https://evil.example")


def test_oversized_bodies_are_rejected():
    big = b"x" * (1024 * 1024 + 1)
    assert remote.post("/webhooks/whatsapp", content=big).status_code == 413
    assert remote.post("/webhooks/whatsapp", content=(big[i::2] for i in range(2))).status_code == 413


def test_no_default_sip_password():
    assert Settings.model_fields["sip_password"].default == ""


# --- Call media stream ----------------------------------------------------------------------

@pytest.fixture
def quiet_call(monkeypatch):
    """Replace the speech models and the database, so only the stream route itself is tested."""
    empty = MagicMock()
    empty.scalars.return_value.first.return_value = None
    empty.scalars.return_value.all.return_value = []
    empty.scalar_one_or_none.return_value = None
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = empty
    monkeypatch.setitem(app.dependency_overrides, get_db_session, lambda: db)
    monkeypatch.setattr(routes_telephony.postcall_processor, "process_completed_call", AsyncMock())
    monkeypatch.setattr(routes_telephony.tts_provider, "synthesize_speech", AsyncMock(return_value=b"\0\0" * 160))


def stream_path(call_id, via="/call/incoming"):
    response = remote.post(via, json={"CallSid": call_id}, headers={**WEBHOOK, "Accept": "application/json"})
    return "/ws/call/" + response.json()["websocket_url"].split("/ws/call/")[1]


def assert_refused(path):
    with pytest.raises(WebSocketDisconnect):
        with remote.websocket_connect(path) as ws:
            ws.receive_text()


def talk(path):
    with remote.websocket_connect(path) as ws:
        ws.send_text(json.dumps({"event": "start", "stream_sid": "s1"}))
        assert json.loads(ws.receive_text())["event"] == "media"
        ws.send_text(json.dumps({"event": "stop"}))


def test_stream_refused_without_valid_token(quiet_call):
    path = stream_path("ws_1")
    token = path.rsplit("/", 1)[1]
    assert_refused("/ws/call/ws_1")
    assert_refused("/ws/call/ws_1/x")
    assert_refused("/ws/call/ws_1/9999999999.a.b")
    assert_refused(f"/ws/call/other_call/{token}")


@pytest.mark.parametrize("via", ["/call/incoming", "/call/sip/event"])
def test_stream_token_works_exactly_once(quiet_call, via):
    path = stream_path("ws_2" + via.replace("/", "_"), via)
    talk(path)
    assert_refused(path)


def test_stream_token_expires(quiet_call, monkeypatch):
    from app import security

    path = stream_path("ws_3")
    real_time = security.time.time
    monkeypatch.setattr(security.time, "time", lambda: real_time() + security.STREAM_TOKEN_SECONDS + 2)
    assert_refused(path)


def test_exotel_lookup_gets_json_with_stream_url(monkeypatch):
    monkeypatch.setattr(settings, "telephony_provider", "exotel")
    response = remote.get("/call/incoming", params={"CallSid": "exo_1", "token": "test-webhook-token"})
    assert "/ws/call/exo_1/" in response.json()["url"]


def test_stream_survives_malformed_messages(quiet_call):
    with remote.websocket_connect(stream_path("ws_4")) as ws:
        for bad in ("not json", "[]", '{"event": "media", "media": {"payload": "AAAA", "sample_rate": "x"}}'):
            ws.send_text(bad)
        ws.send_text(json.dumps({"event": "start", "stream_sid": "s1"}))
        assert json.loads(ws.receive_text())["event"] == "media"


def test_oversized_stream_message_closes_connection(quiet_call):
    with remote.websocket_connect(stream_path("ws_5")) as ws:
        ws.send_text("x" * (1024 * 1024 + 1))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 1009


def test_absurd_sample_rate_is_rejected():
    frame = json.dumps({"event": "media", "media": {"payload": "AAAAAA==", "sample_rate": 1}})
    with pytest.raises(ValueError):
        ExotelAgentStreamProvider().parse_websocket_event(frame)


def test_endless_speech_is_cut_into_turns():
    buffer = AudioStreamBuffer(max_speech_duration_ms=900)
    buffer.vad.is_speech_frame = lambda frame: True
    turn = buffer.add_pcm_chunk(b"\1\0" * 16000)
    assert turn is not None
    assert len(buffer.speech_buffer) < len(turn)
