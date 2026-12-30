"""Start the shared Bridge CLI with a reader explicitly selected by its operator."""
from __future__ import annotations

import argparse
import base64
import importlib
import re
import sys
from pathlib import Path

from timeline_bridge import run_cli

from .adapter import AuthorizedReader, WeChatAdapter

_MODULE_FACTORY = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", re.ASCII)
_ACTOR_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DEFAULT_CONFIG = Path.home() / ".config/nia-timeline/wechat.json"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_ICON_BYTES = 65536


def _load_icon(raw_path: str) -> str:
    path = Path(raw_path).expanduser()
    if not path.is_file():
        raise ValueError("icon file not found")
    with path.open("rb") as fh:
        data = fh.read(_MAX_ICON_BYTES + 1)
    if len(data) > _MAX_ICON_BYTES or not data.startswith(_PNG_MAGIC):
        raise ValueError("invalid PNG icon")
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def _load_reader(spec: str) -> AuthorizedReader:
    if not _MODULE_FACTORY.fullmatch(spec):
        raise ValueError("expected module:factory")
    module_name, factory_name = spec.split(":")
    factory = getattr(importlib.import_module(module_name), factory_name)
    reader = factory()
    if not all(callable(getattr(reader, name, None)) for name in ("identity", "revision", "snapshot", "open_media")):
        raise ValueError("invalid authorized reader")
    return reader


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(
        prog="python -m wechat", add_help=False, allow_abbrev=False,
        description="Connect normalized records from an explicitly authorized reader (微信).",
        usage="%(prog)s [--reader MODULE:FACTORY] [--config PATH] {pair,run,unpair} ...",
        epilog="pair --url https://HOST starts browser approval; run starts the Bridge; unpair revokes it.",
    )
    parser.add_argument("--reader", metavar="MODULE:FACTORY", help="trusted local Python reader factory (required for pair and run)")
    parser.add_argument("--title", default="微信消息", help="display title shown in Nia Teams (default: 微信消息)")
    parser.add_argument("--icon", metavar="PATH", default=None, help="optional path to a PNG adapter icon (<= 64 KiB)")
    parser.add_argument("--enable-actions", action="store_true", help="optional experimental actions flag (CLI requires embedding WeChatAdapter with a custom action_runner)")
    parser.add_argument("--action-actor", default=None, help="authorized Nia Teams userId allowed to invoke actions")
    options, sdk_argv = parser.parse_known_args(argv)
    if not sdk_argv or any(arg in ("--help", "-h") for arg in sdk_argv):
        parser.print_help()
        return 0

    # Unpair only uses the stored credential and must work even when the provider
    # is no longer available. Delegate command and argument validation to the SDK.
    command_args = iter(sdk_argv)
    command = None
    for arg in command_args:
        if arg == "--config":
            next(command_args, None)
        elif not arg.startswith("-"):
            command = arg
            break
    if command == "unpair":
        return run_cli(None, sdk_argv, default_config=_DEFAULT_CONFIG)
    if command not in ("pair", "run"):
        parser.error("expected pair, run, or unpair")
    if options.reader is None:
        parser.error("--reader MODULE:FACTORY is required for pair and run")
    if options.enable_actions:
        if not options.action_actor or not _ACTOR_RE.fullmatch(options.action_actor):
            parser.error("--action-actor is required when --enable-actions is set")
        parser.error("--enable-actions requires embedding WeChatAdapter with a custom action_runner")
    adapter_kwargs: dict = {"title": options.title}
    if options.icon is not None:
        try:
            adapter_kwargs["icon"] = _load_icon(options.icon)
        except Exception:
            parser.error("invalid --icon PNG file (expected a readable PNG <= 64 KiB)")
    try:
        adapter = WeChatAdapter(_load_reader(options.reader), **adapter_kwargs)
    except Exception:
        parser.error("could not load the authorized reader; check its module, factory, and dependencies")
    return run_cli(adapter, sdk_argv, default_config=_DEFAULT_CONFIG)


if __name__ == "__main__":
    raise SystemExit(main())
