import base64
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wechat import WeChatAdapter
from wechat.__main__ import main


class LauncherTests(unittest.TestCase):
    @patch("wechat.__main__.run_cli", return_value=0)
    def test_pair_delegates_to_sdk_with_explicit_reader(self, cli):
        args = ["--config", "fixture.json", "pair", "--url", "https://teams.example"]
        self.assertEqual(main(["--reader", "wechat.example:SyntheticReader", *args]), 0)
        adapter, forwarded = cli.call_args.args
        self.assertIsInstance(adapter, WeChatAdapter)
        self.assertEqual(forwarded, args)
        self.assertEqual(adapter._title, "微信消息")
        self.assertEqual(main(["--reader", "wechat.example:SyntheticReader", "--title", "微信", "run"]), 0)
        self.assertEqual(cli.call_args.args[0]._title, "微信")

    @patch("wechat.__main__.run_cli", return_value=0)
    def test_icon_option_loads_png_and_rejects_invalid(self, cli):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "icon.png"
            good.write_bytes(png_bytes)
            bad = Path(tmp) / "not-a-png.bin"
            bad.write_bytes(b"GIF89a")
            too_big = Path(tmp) / "big.png"
            too_big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 65536)

            self.assertEqual(main(["--reader", "wechat.example:SyntheticReader", "--icon", str(good), "run"]), 0)
            adapter = cli.call_args.args[0]
            self.assertEqual(adapter._icon, "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii"))

            cli.reset_mock()
            for invalid in (bad, too_big, Path(tmp) / "missing.png"):
                with self.subTest(icon=invalid.name), contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                    main(["--reader", "wechat.example:SyntheticReader", "--icon", str(invalid), "run"])
                self.assertEqual(exc.exception.code, 2)
                self.assertNotIn(str(invalid), err.getvalue())
            cli.assert_not_called()

    @patch("wechat.__main__.run_cli", return_value=0)
    def test_enable_actions_requires_actor_and_custom_runner(self, cli):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            main(["--reader", "wechat.example:SyntheticReader", "--enable-actions", "run"])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("--action-actor", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            main([
                "--reader", "wechat.example:SyntheticReader",
                "--enable-actions",
                "--action-actor", "000000000000000000000001",
                "run",
            ])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("action_runner", err.getvalue())
        cli.assert_not_called()

    @patch("wechat.__main__.run_cli", return_value=0)
    def test_unpair_does_not_import_reader(self, cli):
        self.assertEqual(main(["--reader", "missing:reader", "unpair"]), 0)
        self.assertEqual(cli.call_args.args, (None, ["unpair"]))

    def test_bad_or_missing_provider_fails_without_network(self):
        for argv in (["run"], ["--reader", "/tmp/source.py:reader", "run"], ["--reader", "missing:reader", "run"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                main(argv)
            self.assertEqual(exc.exception.code, 2)
            self.assertNotIn("/tmp/source.py", err.getvalue())
