"""
DispatchRelay FastAPI Server — Official Twilio ConversationRelay + SMS + Live Dispatch Console.

Endpoints:
  GET  /                         -> Live Mission-Control Dashboard + Browser ConversationRelay Simulator
  GET  /health                   -> Runtime & Twilio readiness probe
  POST /twiml                    -> Official Twilio Voice webhook returning <Connect><ConversationRelay> TwiML
  WS   /ws/conversation-relay    -> Official Twilio ConversationRelay JSON WebSocket (setup/prompt/interrupt/dtmf)
  WS   /ws/dashboard             -> Live broadcast stream of incidents, transcripts, and barge-in telemetry
  GET  /api/incidents            -> Current active incidents + available on-call crew roster
  POST /api/outbound-call        -> Trigger a real Twilio outbound Voice AI call (when Twilio creds are configured)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from .llm_adapter import stream_voice_tokens
from .triage_engine import DEFAULT_CREWS, IncidentSession, advance_triage

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(
    title="DispatchRelay — Twilio ConversationRelay Emergency Voice AI",
    version="1.0.0",
)

# In-memory live session registry & dashboard subscribers
SESSIONS: dict[str, IncidentSession] = {}
DASHBOARD_CLIENTS: set[WebSocket] = set()

E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")


def validate_twilio_signature(url: str, params: dict[str, str], signature: str | None, auth_token: str) -> bool:
    """Verify official Twilio X-Twilio-Signature HMAC-SHA1 header."""
    if not signature:
        return False
    s = url + "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    digest = hmac.new(auth_token.encode("utf-8"), s.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature)


async def broadcast_dashboard(event: dict[str, Any]) -> None:
    if not DASHBOARD_CLIENTS:
        return
    dead: list[WebSocket] = []
    payload = json.dumps(event)
    for ws in list(DASHBOARD_CLIENTS):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        DASHBOARD_CLIENTS.discard(ws)


async def send_twilio_sms_receipt(session: IncidentSession) -> bool:
    """Send real Twilio SMS dispatch confirmation when TWILIO_* env vars are configured."""
    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    from_num = os.getenv("TWILIO_PHONE_NUMBER")
    if not (sid and token and from_num) or not E164_RE.match(session.caller_phone):
        return False

    crew_name = (session.assigned_crew or {}).get("name", "On-Call Crew")
    eta = (session.assigned_crew or {}).get("etaMinutes", 20)
    body = (
        f"[DispatchRelay {session.ticket_id}] {session.severity}: {crew_name} dispatched to "
        f"{session.location}. ETA {eta} min. Audit digest: {session.to_dict()['dispatchDigest'][:12]}"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=(sid, token),
                data={"From": from_num, "To": session.caller_phone, "Body": body},
            )
            return resp.status_code in (200, 201)
    except Exception:
        return False


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    html_file = STATIC_DIR / "index.html"
    return HTMLResponse(html_file.read_text(encoding="utf-8"))


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "service": "dispatchrelay",
            "twilioConfigured": bool(os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_AUTH_TOKEN")),
            "llmConfigured": bool(os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY")),
            "activeSessions": len(SESSIONS),
        }
    )


@app.get("/api/incidents")
async def list_incidents() -> JSONResponse:
    return JSONResponse(
        {
            "incidents": [s.to_dict() for s in reversed(list(SESSIONS.values()))],
            "crews": DEFAULT_CREWS,
        }
    )


class OutboundCallRequest(BaseModel):
    to: str


@app.post("/api/outbound-call")
async def trigger_outbound_call(req: OutboundCallRequest, request: Request) -> JSONResponse:
    if not E164_RE.match(req.to.strip()):
        raise HTTPException(status_code=400, detail="Phone number must be valid E.164 format (e.g. +14155550199).")

    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    from_num = os.getenv("TWILIO_PHONE_NUMBER")
    public_host = os.getenv("PUBLIC_BASE_URL") or str(request.base_url).rstrip("/")

    if not (sid and token and from_num):
        raise HTTPException(
            status_code=503,
            detail="Twilio credentials (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER) are not set. Use the built-in Live Voice Simulator below!",
        )

    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json",
            auth=(sid, token),
            data={"To": req.to.strip(), "From": from_num, "Url": f"{public_host}/twiml"},
        )
        if resp.status_code not in (200, 201):
            raise HTTPException(status_code=502, detail=f"Twilio API error {resp.status_code}")
        data = resp.json()
        return JSONResponse({"status": "calling", "callSid": data.get("sid"), "to": req.to.strip()})


@app.post("/twiml")
@app.get("/twiml")
async def twiml_webhook(request: Request) -> Response:
    """Return official Twilio <Connect><ConversationRelay> TwiML pointing to our WebSocket."""
    enforce_sig = os.getenv("ENFORCE_TWILIO_SIGNATURE", "false").lower() == "true"
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if enforce_sig and auth_token and request.method == "POST":
        form = dict(await request.form())
        sig = request.headers.get("X-Twilio-Signature")
        if not validate_twilio_signature(str(request.url), {k: str(v) for k, v in form.items()}, sig, auth_token):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    public_base = os.getenv("PUBLIC_BASE_URL")
    if public_base:
        ws_url = re.sub(r"^https?://", "wss://", public_base.rstrip("/")) + "/ws/conversation-relay"
    else:
        proto = "wss" if request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https" else "ws"
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8000"
        ws_url = f"{proto}://{host}/ws/conversation-relay"

    tts_provider = xml_escape(os.getenv("CONVERSATION_RELAY_TTS", "ElevenLabs"))
    voice_id = xml_escape(os.getenv("CONVERSATION_RELAY_VOICE", "nPczCjzI2devNBz1zQrb"))
    greeting = xml_escape(
        "Thank you for calling DispatchRelay twenty-four seven emergency dispatch. "
        "Briefly tell me what happened and your location so I can get the right crew moving."
    )

    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <ConversationRelay
      url="{xml_escape(ws_url)}"
      welcomeGreeting="{greeting}"
      ttsProvider="{tts_provider}"
      voice="{voice_id}"
      interruptible="true"
      dtmfDetection="true"
      transcriptionProvider="Deepgram"
      language="en-US"
    />
  </Connect>
</Response>
""".strip()
    return Response(content=twiml, media_type="application/xml")


@app.websocket("/ws/dashboard")
async def dashboard_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    DASHBOARD_CLIENTS.add(websocket)
    try:
        await websocket.send_text(
            json.dumps(
                {
                    "event": "snapshot",
                    "incidents": [s.to_dict() for s in reversed(list(SESSIONS.values()))],
                    "crews": DEFAULT_CREWS,
                }
            )
        )
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        DASHBOARD_CLIENTS.discard(websocket)


@app.websocket("/ws/conversation-relay")
async def conversation_relay_ws(websocket: WebSocket) -> None:
    """
    Official Twilio ConversationRelay WebSocket handler.
    Supports setup, prompt, interrupt (true barge-in cancellation), and dtmf events.
    """
    await websocket.accept()
    session: IncidentSession | None = None
    active_stream_task: asyncio.Task[None] | None = None

    async def cancel_active_stream() -> None:
        nonlocal active_stream_task
        if active_stream_task and not active_stream_task.done():
            active_stream_task.cancel()
            try:
                await active_stream_task
            except asyncio.CancelledError:
                pass
        active_stream_task = None

    async def stream_turn(cur_session: IncidentSession, voice_prompt: str) -> None:
        result = advance_triage(cur_session, voice_prompt)
        if result["shouldSendSms"]:
            cur_session.sms_sent = await send_twilio_sms_receipt(cur_session)

        await broadcast_dashboard(
            {"event": "incident_updated", "incident": cur_session.to_dict(), "crews": DEFAULT_CREWS}
        )

        async for token in stream_voice_tokens(voice_prompt, result["reply"], cur_session.to_dict()):
            await websocket.send_text(json.dumps({"type": "text", "token": token, "last": False}))
        await websocket.send_text(json.dumps({"type": "text", "token": "", "last": True}))

    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            msg_type = msg.get("type")

            if msg_type == "setup":
                call_sid = str(msg.get("callSid") or msg.get("sessionId") or f"SIM-{len(SESSIONS) + 1:04d}")
                session = IncidentSession(
                    call_sid=call_sid,
                    caller_phone=str(msg.get("from") or "+15550199"),
                    to_phone=str(msg.get("to") or "+15550100"),
                )
                SESSIONS[call_sid] = session
                await broadcast_dashboard({"event": "call_started", "incident": session.to_dict()})

            elif msg_type == "prompt":
                if session is None:
                    session = IncidentSession(call_sid=f"SIM-{len(SESSIONS) + 1:04d}")
                    SESSIONS[session.call_sid] = session
                voice_prompt = str(msg.get("voicePrompt") or "").strip()
                if not voice_prompt:
                    continue
                await cancel_active_stream()
                active_stream_task = asyncio.create_task(stream_turn(session, voice_prompt))

            elif msg_type == "interrupt":
                await cancel_active_stream()
                if session is not None:
                    session.interrupt_count += 1
                    partial = str(msg.get("utteranceUntilInterrupt") or "")
                    session.transcript.append(
                        {
                            "role": "system",
                            "text": f"[Caller barge-in interrupt after: '{partial[:80]}']",
                        }
                    )
                    await broadcast_dashboard(
                        {"event": "barge_in", "callSid": session.call_sid, "incident": session.to_dict()}
                    )

            elif msg_type == "dtmf":
                digit = str(msg.get("digit") or "")
                if session is None:
                    session = IncidentSession(call_sid=f"SIM-{len(SESSIONS) + 1:04d}")
                    SESSIONS[session.call_sid] = session
                await cancel_active_stream()
                mapped = "Connect me to a human supervisor" if digit == "0" else ("Yes, confirm dispatch" if digit == "1" else "")
                if mapped:
                    active_stream_task = asyncio.create_task(stream_turn(session, mapped))

    except WebSocketDisconnect:
        await cancel_active_stream()
    except Exception:
        await cancel_active_stream()
        raise
