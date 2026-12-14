"""Regression test for actions.system_tray.stop() unhooking global hotkeys.

stop() assigned `_hotkeys_registered` without declaring it global, so reading it
raised UnboundLocalError whenever hotkeys were registered (Ruff F823).

Run: python -m pytest tests/test_system_tray.py -v
"""

import unittest
from unittest.mock import MagicMock, patch

from actions import system_tray


class StopUnhooksHotkeysTest(unittest.TestCase):

    def test_stop_unhooks_registered_hotkeys(self):
        fake_keyboard = MagicMock()
        with patch.object(system_tray, "_KEYBOARD", True), \
             patch.object(system_tray, "keyboard", fake_keyboard, create=True), \
             patch.object(system_tray, "_tray_icon", None), \
             patch.object(system_tray, "_hotkeys_registered", True):
            system_tray.stop()
            self.assertFalse(system_tray._hotkeys_registered)
        fake_keyboard.unhook_all_hotkeys.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
