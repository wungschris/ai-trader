from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from core.mt5_client import MT5Client


class TerminalRecoveryTests(TestCase):
    def test_access_server_switch_keeps_terminal_attached(self):
        path = Path(__file__).resolve()
        client = MT5Client(Mock(), str(path))
        with patch("core.mt5_client.mt5") as mt5:
            info = SimpleNamespace(path=str(path.parent), connected=True)
            mt5.terminal_info.return_value = info
            self.assertFalse(client.ensure_initialized())
            self.assertTrue(client.connect_to_terminal(str(path)))
            info.connected = False
            self.assertFalse(client.connect_to_terminal(str(path)))
            self.assertFalse(client.ensure_initialized())
            mt5.shutdown.assert_not_called()
            info.connected = True
            self.assertTrue(client.connect_to_terminal(str(path)))
            mt5.initialize.assert_called_once_with(str(path), timeout=5000)

    def test_auth_failure_backs_off_and_uses_pinned_path(self):
        path = Path(__file__).resolve()
        client = MT5Client(Mock(), str(path))
        with (
            patch("core.mt5_client.mt5") as mt5,
            patch("core.mt5_client.monotonic") as clock,
        ):
            clock.return_value = 100
            mt5.initialize.return_value = False
            self.assertFalse(client.connect_to_terminal(str(path)))
            self.assertFalse(client.ensure_initialized())
            self.assertFalse(client.connect_to_terminal(str(path)))
            clock.return_value = 101
            mt5.initialize.return_value = True
            mt5.terminal_info.return_value = SimpleNamespace(
                path=str(path.parent), connected=True
            )
            self.assertTrue(client.connect_to_terminal(str(path)))
            self.assertEqual(mt5.initialize.call_count, 2)
