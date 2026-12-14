# DispatchRelay — Real-Time Twilio ConversationRelay Emergency Voice AI Agent

> **Twilio Voice AI Hackathon (Track 1: The Voice AI Agent)** · Real-time **Twilio ConversationRelay** (`<Connect><ConversationRelay>`) + Deterministic Life-Safety & Crew Dispatch Engine + Instant SMS Confirmation + Live Mission-Control Dashboard.

## What DispatchRelay Solves

Commercial facilities, cold-storage operators, property managers, and data centers face 24/7 emergencies (natural gas leaks, burst pipes, chiller failures, fiber outages) where callers cannot wait on hold or navigate rigid IVR menus. Yet pure-LLM voice bots pose a serious liability: they can hallucinate ETAs, skip mandatory evacuation/shutoff warnings, or fail mid-sentence when a panicked caller interrupts.

**DispatchRelay** pairs **Twilio ConversationRelay** (sub-second Deepgram STT + ElevenLabs TTS + native barge-in interruption + DTMF detection) with a **deterministic safety & crew-dispatch engine** so every P0/P1 caller receives verified life-safety instructions, immediate nearest-crew routing, a SHA-256 audited incident ticket, and an automated Twilio SMS receipt.

## Architecture

1. **`POST /twiml`:** Returns official Twilio `<Connect><ConversationRelay>` XML pointing to `wss://<host>/ws/conversation-relay` with `interruptible="true"`, `dtmfDetection="true"`, Deepgram STT, and ElevenLabs TTS.
2. **`WS /ws/conversation-relay`:** Speaks Twilio's exact ConversationRelay JSON protocol (`setup`, `prompt`, `interrupt`, `dtmf` -> streaming `{type: "text", token, last}` frames). Handles real mid-sentence caller **barge-in** by cancelling the active `asyncio.Task` token stream immediately.
3. **Deterministic Safety & Dispatch Core (`src/triage_engine.py`):**
   - Guarantees mandatory life-safety warnings (evacuation / shutoff valve / UPS clearance) before collecting secondary details.
   - Auto-dispatches certified crews for `P0_CRITICAL` incidents and confirms `P1_URGENT` dispatches cleanly.
   - Emits canonical SHA-256 `dispatchDigest` audit stamps and sends automated **Twilio REST SMS receipts**.
4. **BYO LLM Streaming Adapter (`src/llm_adapter.py`):** Streams natural spoken replies via any OpenAI-compatible LLM (`OPENAI_API_KEY` / `LLM_API_KEY` + `LLM_BASE_URL`) grounded strictly in verified dispatch state, with seamless zero-downtime deterministic fallback.
5. **Live Mission-Control Console (`/` + `WS /ws/dashboard`):** Real-time active call board, severity badges, crew ETAs, barge-in counters, outbound Twilio phone trigger (`/api/outbound-call`), and built-in ConversationRelay simulator.

## Run & Verify Locally

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
uvicorn src.app:app --reload --port 8000
```

## Deploy Free to Render + Connect Twilio Number

1. Push to GitHub and create a free Web Service using `render.yaml`.
2. Set optional environment variables (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER`, `PUBLIC_BASE_URL`, `OPENAI_API_KEY`).
3. In Twilio Console -> Phone Numbers -> Voice Configuration -> set **A call comes in** webhook to `https://<your-app>.onrender.com/twiml` (`HTTP POST`).
