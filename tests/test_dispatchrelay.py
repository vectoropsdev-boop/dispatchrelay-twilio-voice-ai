import unittest
from fastapi.testclient import TestClient

from src.app import SESSIONS, app, validate_twilio_signature
from src.triage_engine import IncidentSession, advance_triage


class TestDispatchRelay(unittest.TestCase):
    def setUp(self) -> None:
        SESSIONS.clear()
        self.client = TestClient(app)

    def test_twiml_webhook_returns_valid_conversation_relay_xml(self) -> None:
        resp = self.client.post("/twiml")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("application/xml", resp.headers["content-type"])
        self.assertIn("<Connect>", resp.text)
        self.assertIn("<ConversationRelay", resp.text)
        self.assertIn("/ws/conversation-relay", resp.text)
        self.assertIn('interruptible="true"', resp.text)

    def test_p0_gas_leak_delivers_evacuation_advisory_and_auto_dispatches(self) -> None:
        sess = IncidentSession(call_sid="CA_TEST_GAS_1", caller_phone="+14155550101")
        out = advance_triage(sess, "We smell natural gas near the boiler room at 410 Market Street Suite 200!")
        self.assertEqual(sess.category, "GAS_OR_HAZMAT")
        self.assertEqual(sess.severity, "P0_CRITICAL")
        self.assertTrue(sess.safety_delivered)
        self.assertIn("evacuate", out["reply"].lower())
        self.assertEqual(sess.dispatch_status, "DISPATCHED")
        self.assertIsNotNone(sess.ticket_id)
        self.assertTrue(out["shouldSendSms"])
        self.assertEqual(sess.assigned_crew["crewId"], "CREW-HAZ-01")

    def test_p1_hvac_two_turn_confirmation_and_human_escalation(self) -> None:
        sess = IncidentSession(call_sid="CA_TEST_HVAC_2")
        r1 = advance_triage(sess, "Our server room HVAC chiller failed at 1200 Mission Street, my name is Sarah Chen")
        self.assertEqual(sess.category, "POWER_OR_HVAC_OUTAGE")
        self.assertEqual(sess.location, "1200 Mission Street")
        self.assertEqual(sess.assigned_crew["crewId"], "CREW-HVAC-03")
        self.assertEqual(sess.caller_name, "Sarah Chen")
        self.assertEqual(sess.dispatch_status, "AWAITING_CONFIRM")
        self.assertFalse(r1["shouldSendSms"])

        r2 = advance_triage(sess, "Yes please confirm and dispatch them right now")
        self.assertEqual(sess.dispatch_status, "DISPATCHED")
        self.assertTrue(r2["shouldSendSms"])
        self.assertIn("Sarah Chen", r2["reply"])

    def test_conversation_relay_websocket_setup_prompt_and_interrupt(self) -> None:
        with self.client.websocket_connect("/ws/conversation-relay") as ws:
            ws.send_json({"type": "setup", "callSid": "CA_WS_999", "from": "+14155550199", "to": "+18005550100"})
            ws.send_json({
                "type": "prompt",
                "voicePrompt": "A burst pipe is flooding 880 Howard Street!",
                "lang": "en-US",
            })
            tokens = []
            while True:
                frame = ws.receive_json()
                self.assertEqual(frame["type"], "text")
                tokens.append(frame["token"])
                if frame["last"]:
                    break
            full_text = "".join(tokens)
            self.assertIn("shutoff valve", full_text.lower())
            self.assertIn("INC-", full_text)

            # Test official Twilio barge-in interrupt frame
            ws.send_json({"type": "interrupt", "utteranceUntilInterrupt": "Immediate mitigation"})
            ws.send_json({"type": "dtmf", "digit": "0"})
            esc_tokens = []
            while True:
                frame = ws.receive_json()
                esc_tokens.append(frame["token"])
                if frame["last"]:
                    break
            self.assertIn("supervisor", "".join(esc_tokens).lower())

        self.assertEqual(SESSIONS["CA_WS_999"].interrupt_count, 1)
        self.assertEqual(SESSIONS["CA_WS_999"].dispatch_status, "ESCALATED_HUMAN")

    def test_twilio_signature_helper_rejects_bad_signature(self) -> None:
        self.assertFalse(validate_twilio_signature("https://example.com/twiml", {"CallSid": "CA1"}, "invalid", "secret"))


if __name__ == "__main__":
    unittest.main()
