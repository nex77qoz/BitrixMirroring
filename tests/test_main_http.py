from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.helpers import make_settings

try:
    from fastapi.testclient import TestClient
    from main import _allowed_updates, _build_http_app
    IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - environment-specific import failure
    TestClient = None
    _build_http_app = None
    IMPORT_ERROR = exc


@unittest.skipIf(IMPORT_ERROR is not None, f"FastAPI runtime is unavailable: {IMPORT_ERROR}")
class MainHttpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings()
        self.application = SimpleNamespace(
            bot_data={"telegram_webhook_status": {"ok": True}},
            bot=object(),
            process_update=AsyncMock(),
        )
        self.mirror = SimpleNamespace(
            is_forwarding_enabled=Mock(return_value=True),
            set_forwarding_enabled=AsyncMock(return_value=False),
            schedule_bitrix_dialog_sync=AsyncMock(),
        )
        self.client = TestClient(_build_http_app(self.settings, self.application, self.mirror))

    def test_health_exposes_runtime_flags(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["telegram_webhook_enabled"])
        self.assertTrue(payload["forwarding_enabled"])

    def test_forwarding_status_requires_secret(self) -> None:
        response = self.client.get("/internal/forwarding")
        self.assertEqual(response.status_code, 403)

    def test_event_diagnostics_require_secret(self):
        self.assertEqual(self.client.get("/internal/bitrix/events").status_code, 403)
        self.mirror.event_status = AsyncMock(return_value={"mode": "fetch", "queue_size": 2})
        response = self.client.get("/internal/bitrix/events", headers={
            "X-Internal-Webhook-Secret": self.settings.mirror_internal_webhook_secret})
        self.assertEqual(response.json()["queue_size"], 2)

    def test_fetch_rejects_legacy_bridge(self):
        import dataclasses
        settings = dataclasses.replace(self.settings, bitrix_event_mode="fetch")
        client = TestClient(_build_http_app(settings, self.application, self.mirror))
        response = client.post(settings.mirror_internal_event_path, json={"dialog_id": "chat42"})
        self.assertEqual(response.status_code, 409)
        self.mirror.schedule_bitrix_dialog_sync.assert_not_awaited()

    def test_forwarding_toggle_calls_mirror(self) -> None:
        response = self.client.post(
            "/internal/forwarding",
            json={"enabled": False},
            headers={"X-Internal-Webhook-Secret": self.settings.mirror_internal_webhook_secret},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["forwarding_enabled"])
        self.mirror.set_forwarding_enabled.assert_awaited_once_with(False)

    def test_bitrix_event_bridge_requires_secret(self) -> None:
        response = self.client.post(
            self.settings.mirror_internal_event_path,
            json={"dialog_id": "chat42"},
            headers={"X-Internal-Webhook-Secret": "bad"},
        )
        self.assertEqual(response.status_code, 403)

    def test_bitrix_event_bridge_calls_schedule(self) -> None:
        self.mirror.schedule_bitrix_dialog_sync = AsyncMock(return_value=True)
        response = self.client.post(
            self.settings.mirror_internal_event_path,
            json={"dialog_id": "chat42", "event": "bitrix", "message_id": 7, "reply_id": 8},
            headers={"X-Internal-Webhook-Secret": self.settings.mirror_internal_webhook_secret},
        )
        self.assertEqual(response.status_code, 200)
        self.mirror.schedule_bitrix_dialog_sync.assert_awaited_once_with(
            "chat42",
            trigger="bitrix",
            message_id=7,
            reply_id=8,
        )

    def test_telegram_webhook_rejects_missing_secret(self) -> None:
        response = self.client.post(self.settings.telegram_webhook_path, json={"update_id": 1})
        self.assertEqual(response.status_code, 403)

    def test_allowed_updates_include_callback_query(self) -> None:
        self.assertIn("callback_query", _allowed_updates())

    def test_telegram_webhook_processes_update(self) -> None:
        fake_update = object()
        with patch("main.Update.de_json", return_value=fake_update) as de_json:
            response = self.client.post(
                self.settings.telegram_webhook_path,
                json={"update_id": 1},
                headers={"X-Telegram-Bot-Api-Secret-Token": self.settings.telegram_webhook_secret},
            )
        self.assertEqual(response.status_code, 200)
        de_json.assert_called_once()
        self.application.process_update.assert_awaited_once_with(fake_update)

    def test_secondary_startup_requests_retry_only_for_its_telegram_group(self):
        self.application.bot_data["secondary_portal"] = SimpleNamespace(
            mapping=SimpleNamespace(tg_chat_id=-10042), ready=False,
        )
        for group, expected_status in [(-10042, 503), (-10043, 200)]:
            update = SimpleNamespace(effective_chat=SimpleNamespace(id=group))
            with patch("main.Update.de_json", return_value=update):
                response = self.client.post(
                    self.settings.telegram_webhook_path, json={"update_id": 1},
                    headers={"X-Telegram-Bot-Api-Secret-Token": self.settings.telegram_webhook_secret},
                )
            self.assertEqual(response.status_code, expected_status)
        self.application.process_update.assert_awaited_once_with(update)
