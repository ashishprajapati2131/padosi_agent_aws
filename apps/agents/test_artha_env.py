"""The Artha partner key is found in the server .env even when the running process never loaded it."""

import os
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings

from apps.agents.services import artha_client

KEY = "owa_k1_abcdefghijklmnop1234"
NO_ARTHA_ENV = {k: v for k, v in os.environ.items() if not k.startswith("ARTHA_")}


class ArthaEnvTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.project = self.parent / "app"
        self.project.mkdir()
        patcher = mock.patch.dict(os.environ, NO_ARTHA_ENV, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings_patch = override_settings(BASE_DIR=self.project)
        settings_patch.enable()
        self.addCleanup(settings_patch.disable)

    def write(self, text, where="project", encoding="utf-8"):
        folder = self.project if where == "project" else self.parent
        (folder / ".env").write_bytes(text.encode(encoding))

    def test_key_added_after_start_is_used_without_restart(self):
        self.write(
            f"SECRET_KEY=x\nARTHA_BASE_URL=https://artha.example.com\nARTHA_PARTNER_KEY={KEY}\n"
        )
        cfg = artha_client.get_config()
        self.assertEqual(cfg["partner_key"], KEY)
        self.assertEqual(cfg["base_url"], "https://artha.example.com/api")
        self.assertTrue(artha_client.env_diagnostics()["restart_needed"])

    def test_an_empty_duplicate_line_does_not_hide_the_key(self):
        self.write(f"ARTHA_PARTNER_KEY={KEY}\nOTHER=1\nARTHA_PARTNER_KEY=\n")
        self.assertEqual(artha_client.get_config()["partner_key"], KEY)
        entries = artha_client.env_diagnostics()["files"][1]["entries"]
        self.assertEqual(
            [(e["line"], e["value"]) for e in entries],
            [(1, "…1234 (27 characters)"), (3, "EMPTY")],
        )

    def test_notepad_bom_and_utf16_files_are_read(self):
        self.write(f"ARTHA_PARTNER_KEY={KEY}\n", encoding="utf-8-sig")
        self.assertEqual(artha_client.get_config()["partner_key"], KEY)
        self.write(f"ARTHA_PARTNER_KEY={KEY}\n", encoding="utf-16")
        self.assertEqual(artha_client.get_config()["partner_key"], KEY)

    def test_parent_file_value_survives_an_empty_project_line(self):
        self.write(f"ARTHA_PARTNER_KEY={KEY}\n", where="parent")
        self.write("ARTHA_PARTNER_KEY=\n")
        self.assertEqual(artha_client.get_config()["partner_key"], KEY)

    def test_running_server_value_wins(self):
        self.write("ARTHA_PARTNER_KEY=from_file_value_123\n")
        with mock.patch.dict(os.environ, {"ARTHA_PARTNER_KEY": KEY}):
            self.assertEqual(artha_client.get_config()["partner_key"], KEY)
            self.assertFalse(artha_client.env_diagnostics()["restart_needed"])

    def test_diagnostics_never_show_the_key_and_report_bad_lines(self):
        self.write(f'BROKEN="unclosed\nARTHA_PARTNER_KEY={KEY}\n')
        diag = artha_client.env_diagnostics()
        self.assertNotIn(KEY, repr(diag))
        self.assertEqual(diag["files"][1]["unreadable"], ["line 1"])
        self.assertTrue(diag["in_files"]["ARTHA_PARTNER_KEY"])

    def test_missing_everywhere(self):
        self.assertFalse(artha_client.is_configured())
        self.assertEqual(
            artha_client.get_config()["base_url"], "http://localhost:2785/api"
        )
        diag = artha_client.env_diagnostics()
        self.assertFalse(diag["files"][0]["exists"])
        self.assertFalse(diag["restart_needed"])
