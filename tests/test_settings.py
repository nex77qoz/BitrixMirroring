from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from settings import ChatMapping, Settings, _parse_topic_ids, _validate_chat_mappings


class SettingsTestCase(unittest.TestCase):
    def test_parse_topic_ids_keeps_order_and_uniqueness(self) -> None:
        self.assertEqual(_parse_topic_ids("1, 2, 1, bad, 3"), (1, 2, 3))

    def test_fetch_does_not_treat_client_id_as_bot_token(self):
        env = {"TELEGRAM_BOT_TOKEN": "token", "BITRIX_WEBHOOK_BASE": "https://example.org/rest/1/key",
               "BITRIX_BOT_ID": "7", "BITRIX_BOT_CLIENT_ID": "old-client-id", "BITRIX_EVENT_MODE": "fetch"}
        with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ValueError, "CLIENT_ID is not"):
            Settings.from_env()
        legacy = {**env, "BITRIX_EVENT_MODE": "legacy", "BITRIX_WEBHOOK_BASE": "http://example.org/rest/1/key"}
        with patch.dict(os.environ, legacy, clear=True):
            self.assertEqual(Settings.from_env().bitrix_bot_token, "old-client-id")
        with patch.dict(os.environ, {**legacy, "BITRIX_BOT_TOKEN": "new-token"}, clear=True):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                Settings.from_env()

    def test_fetch_requires_explicit_reaction_limitation_and_internal_secret(self):
        env = {"TELEGRAM_BOT_TOKEN": "token", "BITRIX_WEBHOOK_BASE": "https://example.org/rest/1/key",
               "BITRIX_BOT_ID": "7", "BITRIX_BOT_TOKEN": "bot-token", "BITRIX_EVENT_MODE": "fetch",
               "BITRIX_WEBHOOK_BRIDGE_ENABLED": "false"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "REACTION_POLICY"):
                Settings.from_env()
            os.environ["BITRIX_REACTION_POLICY"] = "bot_only"
            os.environ["MIRROR_INTERNAL_WEBHOOK_SECRET"] = "internal-secret"
            self.assertEqual(Settings.from_env().bitrix_event_mode, "fetch")

    def test_validate_chat_mappings_rejects_conflicting_topic(self) -> None:
        mappings = (
            ChatMapping(1, -100, "chat1", (7,), ""),
            ChatMapping(2, -100, "chat2", (7,), ""),
        )
        with self.assertRaises(ValueError):
            _validate_chat_mappings(mappings)

    def test_from_env_builds_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "TELEGRAM_BOT_TOKEN": "token",
                "BITRIX_WEBHOOK_BASE": "https://example.bitrix24.ru/rest/1/token/",
                "BITRIX_BOT_ID": "12",
                "BITRIX_BOT_TOKEN": "bot-token",
                "MIRROR_STATE_DB_PATH": os.path.join(tmpdir, "state.sqlite3"),
                "ENABLE_SOCKS5_PROXY": "false",
                "BITRIX_WEBHOOK_BRIDGE_ENABLED": "true",
                "MIRROR_INTERNAL_WEBHOOK_SECRET": "internal-secret",
                "TELEGRAM_WEBHOOK_ENABLED": "true",
                "TELEGRAM_WEBHOOK_PUBLIC_URL": "https://bot.example.com",
                "TELEGRAM_WEBHOOK_SECRET": "tg-secret",
            }
            with patch.dict(os.environ, env, clear=True):
                settings = Settings.from_env()
        self.assertEqual(settings.bitrix_webhook_base, "https://example.bitrix24.ru/rest/1/token")
        self.assertTrue(settings.bitrix_webhook_bridge_enabled)
        self.assertTrue(settings.telegram_webhook_enabled)
        self.assertEqual(settings.telegram_webhook_path, "/telegram/webhook")

    def test_from_env_requires_internal_secret_when_bridge_enabled(self) -> None:
        env = {
            "TELEGRAM_BOT_TOKEN": "token",
            "BITRIX_WEBHOOK_BASE": "https://example.bitrix24.ru/rest/1/token",
            "BITRIX_BOT_ID": "12",
            "BITRIX_BOT_TOKEN": "bot-token",
            "BITRIX_WEBHOOK_BRIDGE_ENABLED": "true",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()

