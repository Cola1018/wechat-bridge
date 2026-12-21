#!/usr/bin/env python3
"""mac_wechat_send.py — Dual-mode (locked & unlocked) Mac WeChat sender with strict Vision OCR verification.

- Locked screen: uses Nia Teams `locked-use` (auto-yields on human input, always calls `locked-use end`).
- Unlocked screen: uses native macOS CoreGraphics CGEvent + silent window screencapture, restoring
  clipboard and previous frontmost app afterward.
- Anti-misdelivery: searches by unique WeChat alias first (for private chats), then verifies the
  active chat header title via Apple Vision OCR before pasting or sending ANY message. Fail-closed.
"""
import fcntl
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

_PARENT_BRIDGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_BRIDGE = _PARENT_BRIDGE if os.path.isfile(os.path.join(_PARENT_BRIDGE, "wxconf.py")) else "~/wechat-bridge"
BRIDGE_ROOT = os.path.expanduser(os.environ.get("WECHAT_BRIDGE_DIR") or _DEFAULT_BRIDGE)
sys.path.insert(0, BRIDGE_ROOT)
sys.path.insert(0, os.path.join(BRIDGE_ROOT, "wechat-db"))

import wxconf  # type: ignore
import wx_gui  # type: ignore

LU = wxconf.path("lockedUse")
LOCK_DIR = os.path.expanduser(os.environ.get("WECHAT_REPLY_STATE_DIR") or "~/.cache/wechat-reply-mcp")
GUI_LOCK_PATH = os.path.join(LOCK_DIR, "gui-send.lock")
SECRET_FILE = os.path.expanduser(os.environ.get("WECHAT_REPLY_SECRET_FILE") or "~/.nia/push/wechat-reply-secret")


def verify_caller_gate(req: dict) -> None:
    """Enforce single-path sending: only allow invocation spawned directly by sibling server.mjs."""
    ppid = os.getppid()
    try:
        ps = subprocess.run(
            ["/bin/ps", "-p", str(ppid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        parent_cmd = (ps.stdout or "").strip()
    except Exception:
        parent_cmd = ""
    parts = parent_cmd.split()
    parent_exe = os.path.basename(parts[0]).lower() if parts else ""
    expected_script = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.mjs"))
    matched_script = any(
        arg.endswith("server.mjs") and (
            (os.path.isabs(arg) and os.path.realpath(arg) == expected_script)
            or arg in ("server.mjs", "./server.mjs")
        )
        for arg in parts[1:]
    )
    if not parent_cmd or not matched_script or parent_exe != "node":
        raise SendError(
            "direct_call_forbidden",
            "禁止直接调用 mac_wechat_send.py：发微信必须经 wechat-reply TaskBar 点卡确认触发",
        )
    try:
        expected = open(SECRET_FILE, "r", encoding="utf-8").read().strip()
    except OSError:
        expected = ""
    provided = str(req.get("authSecret") or "").strip()
    if len(expected) < 32 or not hmac.compare_digest(provided, expected):
        raise SendError(
            "direct_call_forbidden",
            "缺少有效的本地点卡服务调用口令，已拒绝发送",
        )


class SendError(Exception):
    def __init__(self, code: str, message: str, detail=None):
        super().__init__(message)
        self.code = code
        self.detail = detail


def get_clipboard():
    # 2026-12-21: Universal Clipboard (com.apple.is-remote-clipboard) fetches lazily and can
    # exceed 5s when the source device is slow; never abort sending over clipboard backup.
    try:
        p = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=8)
        return p.stdout if p.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None


def set_clipboard(data) -> None:
    if data is None:
        return
    subprocess.run(["/usr/bin/pbcopy"], input=data, check=True, timeout=5)


def set_clipboard_text(text: str) -> None:
    set_clipboard(text.encode("utf-8"))


def frontmost_bundle_id() -> str:
    js = 'ObjC.import("AppKit"); var a = $.NSWorkspace.sharedWorkspace.frontmostApplication; a ? ObjC.unwrap(a.bundleIdentifier) : "";'
    p = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return (p.stdout or "").strip()


def activate_bundle_id(bundle_id: str) -> None:
    if not bundle_id:
        return
    js = (
        'ObjC.import("AppKit");'
        f"var apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier({json.dumps(bundle_id)});"
        "if (apps && apps.count > 0) { apps.objectAtIndex(0).activateWithOptions(3); }"
    )
    subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
        capture_output=True,
        timeout=5,
    )


def unlocked_main_window():
    pid = wx_gui.wechat_pid()

    def pick():
        ws = [w for w in wx_gui.windows(pid) if w["layer"] == 0 and w["w"] >= 700 and w["h"] >= 500]
        return max(ws, key=lambda w: w["w"] * w["h"]) if ws else None

    activate_bundle_id("com.tencent.xinWeChat")
    time.sleep(0.35)
    w = pick()
    if not w:
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e",
                'tell application "WeChat" to reopen',
                "-e",
                'tell application "WeChat" to activate',
            ],
            capture_output=True,
            timeout=10,
        )
        time.sleep(1.5)
        w = pick()
    if not w:
        raise SendError("no_window", "找不到微信主窗口（微信可能处于锁定或未登录状态）")
    return w


def cg_click(screen_x: float, screen_y: float) -> None:
    js = f"""
ObjC.import("CoreGraphics");
var pt = $.CGPointMake({float(screen_x)}, {float(screen_y)});
var move = $.CGEventCreateMouseEvent(null, $.kCGEventMouseMoved, pt, $.kCGMouseButtonLeft);
var down = $.CGEventCreateMouseEvent(null, $.kCGEventLeftMouseDown, pt, $.kCGMouseButtonLeft);
var up = $.CGEventCreateMouseEvent(null, $.kCGEventLeftMouseUp, pt, $.kCGMouseButtonLeft);
$.CGEventPost($.kCGHIDEventTap, move);
$.CGEventPost($.kCGHIDEventTap, down);
$.CGEventPost($.kCGHIDEventTap, up);
"""
    p = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if p.returncode != 0:
        raise SendError("cg_click_failed", f"点击失败: {(p.stderr or '').strip()[:200]}")


KEY_CODES = {
    "a": 0,
    "f": 3,
    "v": 9,
    "return": 36,
    "escape": 53,
    "down": 125,
}


def cg_key(key_spec: str) -> None:
    parts = [x.strip().lower() for x in key_spec.split("+") if x.strip()]
    flags = 0
    key_name = parts[-1]
    for mod in parts[:-1]:
        if mod in ("cmd", "command"):
            flags |= 0x100000
        elif mod == "shift":
            flags |= 0x20000
        elif mod in ("alt", "option"):
            flags |= 0x80000
        elif mod in ("ctrl", "control"):
            flags |= 0x40000
    if key_name not in KEY_CODES:
        raise SendError("bad_key", f"不支持的按键: {key_spec}")
    code = KEY_CODES[key_name]
    js = f"""
ObjC.import("CoreGraphics");
var down = $.CGEventCreateKeyboardEvent(null, {code}, true);
var up = $.CGEventCreateKeyboardEvent(null, {code}, false);
if ({flags} !== 0) {{
  $.CGEventSetFlags(down, {flags});
  $.CGEventSetFlags(up, {flags});
}}
$.CGEventPost($.kCGHIDEventTap, down);
$.CGEventPost($.kCGHIDEventTap, up);
"""
    p = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if p.returncode != 0:
        raise SendError("cg_key_failed", f"按键失败({key_spec}): {(p.stderr or '').strip()[:200]}")


def unlocked_capture(window_id: int, out_path: str) -> None:
    p = subprocess.run(
        ["/usr/sbin/screencapture", "-x", "-l", str(window_id), out_path],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if p.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        raise SendError("capture_failed", f"截屏失败: {(p.stderr or '').strip()[:200]}")


def _is_meaningful_title_text(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if t in ("...", "…", "。", "O", "o", "日~", "Q", "x", "×", "+", "-", "—"):
        return False
    # Reject isolated circled digits / symbol-only OCR artifacts like "④", "⊕", "©"
    for ch in t:
        cat = unicodedata.category(ch)
        # Keep if contains any Letter (L*) or standard ASCII/CJK decimal digit (Nd)
        if cat.startswith("L") or cat == "Nd":
            return True
    return False


def _run_vision_crop_ocr(png_path: str, win_w: float, win_h: float, roi_x0: float, roi_w: float, roi_h: float, lang_corr: bool = False, scale: float = 1.0):
    """Crop the header ROI via CoreImage before Vision OCR so single CJK chars are not dropped."""
    jxa = f"""
ObjC.import("Foundation");
ObjC.import("Vision");
ObjC.import("CoreImage");
ObjC.import("AppKit");

var p = {json.dumps(png_path)};
var url = $.NSURL.fileURLWithPath(p);
var ci = $.CIImage.imageWithContentsOfURL(url);
var ext = ci.extent;
var imgW = ext.size.width;
var imgH = ext.size.height;
var cx = {roi_x0} * imgW;
var cw = {roi_w} * imgW;
var ch = {roi_h} * imgH;
var cy = imgH - ch;

var cropped = ci.imageByCroppingToRect($.CGRectMake(cx, cy, cw, ch));
var shifted = cropped.imageByApplyingTransform($.CGAffineTransformMakeTranslation(-cx, -cy));
if ({float(scale)} > 1.0) {{
  shifted = shifted.imageByApplyingTransform($.CGAffineTransformMakeScale({float(scale)}, {float(scale)}));
}}

var req = $.VNRecognizeTextRequest.alloc.init;
req.setRecognitionLevel(0);
req.setUsesLanguageCorrection({str(lang_corr).lower()});
req.setMinimumTextHeight(0.0);
req.setRecognitionLanguages($(["zh-Hans", "en-US"]));

var h = $.VNImageRequestHandler.alloc.initWithCIImageOptions(shifted, $({{}}));
h.performRequestsError($([req]), null);
var obs = req.results ? req.results.js : [];
var items = obs.map(function(r) {{
  var b = r.boundingBox;
  var fullX = {roi_x0} + b.origin.x * {roi_w};
  var fullYTop = (1.0 - (b.origin.y + b.size.height)) * {roi_h};
  return {{
    text: r.topCandidates(1).objectAtIndex(0).string.js,
    xPt: Math.round(fullX * {win_w}),
    yPt: Math.round(fullYTop * {win_h}),
    wPt: Math.round(b.size.width * {roi_w} * {win_w})
  }};
}});
items.sort(function(a, b) {{ return a.xPt - b.xPt; }});
JSON.stringify(items);
"""
    p = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if p.returncode != 0:
        raise SendError("ocr_failed", f"窗口标题 OCR 失败: {(p.stderr or '').strip()[:200]}")
    return json.loads(p.stdout.strip() or "[]")


def ocr_chat_header(png_path: str, win_w: float, win_h: float, scale: float = 1.0):
    """Run Apple Vision OCR strictly on the active chat pane's header bar."""
    # Left icon rail (~60pt) + chat list (~200-255pt) ends around ~265-310pt.
    # Start crop slightly earlier (~255pt) so single-CJK headers near the left edge keep padding.
    # If right split panel is open (e.g. 1512pt window), chat pane spans ~280..700pt.
    roi_x0 = max(255.0 / win_w, 0.16)
    roi_x1 = min(710.0 / win_w, 0.88)
    roi_w = max(0.20, roi_x1 - roi_x0)
    roi_h = min(56.0 / win_h, 0.075)

    items = _run_vision_crop_ocr(png_path, win_w, win_h, roi_x0, roi_w, roi_h, lang_corr=False, scale=scale)

    def extract_title(raw_items):
        # Filter strictly to primary chat title band (y <= 46pt avoids chat messages at y >= 58pt,
        # x <= 620pt avoids right toolbar icons, and drop icon/symbol-only OCR artifacts like "④").
        title_items = [
            it
            for it in raw_items
            if it["yPt"] <= 46
            and it["xPt"] >= 270
            and it["xPt"] <= min(win_w - 80, 620)
            and _is_meaningful_title_text(it["text"])
        ]
        if not title_items:
            return ""
        first_x = title_items[0]["xPt"]
        first_y = title_items[0]["yPt"]
        parts = [title_items[0]["text"].strip()]
        right_edge = first_x + title_items[0]["wPt"]
        for it in title_items[1:]:
            if abs(it["yPt"] - first_y) <= 16 and (it["xPt"] - right_edge) <= 40:
                parts.append(it["text"].strip())
                right_edge = max(right_edge, it["xPt"] + it["wPt"])
        return "".join(parts).strip()

    observed = extract_title(items)
    if not observed:
        # Fallback: tighter crop focused on the left half of the chat header with language correction on
        tight_x1 = min(460.0 / win_w, roi_x1)
        tight_w = max(0.10, tight_x1 - roi_x0)
        tight_h = min(64.0 / win_h, 0.085)
        tight_items = _run_vision_crop_ocr(png_path, win_w, win_h, roi_x0, tight_w, tight_h, lang_corr=True, scale=scale)
        if tight_items:
            items = tight_items
            observed = extract_title(tight_items)
    return observed, items


def norm_title(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    # Strip trailing WeChat group member count like "(12)" or "（12）"
    s = re.sub(r"[\(（]\d+[\)）]\s*$", "", s.strip())
    # 2026-12-18: OCR confuses CJK "一" with dashes/long bars ("周一" -> "周-"); fold them together.
    s = re.sub(r"[一\-‐‑‒–—―−ー_]", "-", s)
    # Strip whitespace and zero-width chars
    s = re.sub(r"[\s\u200b-\u200f\ufeff]+", "", s)
    return s.lower()


def header_matches(observed: str, verify_names: list, member_hints: list) -> bool:
    obs_raw = (observed or "").strip()
    if not obs_raw:
        return False
    obs_truncated = obs_raw.endswith("...") or obs_raw.endswith("…")
    obs_clean = norm_title(re.sub(r"(?:\.{2,}|…+)$", "", obs_raw))
    if not obs_clean:
        return False

    for target in verify_names or []:
        tgt = norm_title(target)
        if not tgt:
            continue
        if obs_clean == tgt:
            return True
        if obs_truncated:
            min_prefix = 2 if len(tgt) <= 3 else 3
            if len(obs_clean) >= min_prefix and tgt.startswith(obs_clean):
                return True
        # Handle tiny trailing icon/badge OCR artifact (at most 2 extra chars) when target is >= 2 chars
        if len(tgt) >= 2 and obs_clean.startswith(tgt) and len(obs_clean) <= len(tgt) + 2:
            return True
        # Handle slight OCR drop of 1 trailing punctuation/char on longer names (>= 4 chars)
        if len(tgt) >= 4 and len(obs_clean) >= 3 and (tgt.startswith(obs_clean) or obs_clean.startswith(tgt)):
            shorter, longer = (obs_clean, tgt) if len(obs_clean) <= len(tgt) else (tgt, obs_clean)
            if len(shorter) / float(len(longer)) >= 0.75:
                return True

    # Unnamed group fallback: verify distinct member names appear in the observed header
    if member_hints:
        hits = 0
        for m in member_hints:
            mn = norm_title(m)
            if len(mn) >= 2 and mn in obs_clean:
                hits += 1
            elif len(mn) == 1 and mn in obs_clean and len(member_hints) <= 3:
                hits += 1
        needed = 2 if len(member_hints) >= 2 else 1
        if hits >= needed:
            return True

        # 2026-12-18: unnamed group titles are member lists in WeChat's own order and get
        # truncated ("A、met…"). Match segment-wise: every full segment must be a known member,
        # and a truncated trailing segment (>= 3 chars) must be a prefix of a remaining member.
        # OCR often drops the trailing ellipsis, so do not require obs_truncated here.
        if "、" in obs_clean or obs_truncated:
            hints = [norm_title(m) for m in member_hints if norm_title(m)]
            segs = [s for s in re.split(r"[、,，]", obs_clean) if s]
            used = set()
            ok = bool(segs)
            seg_hits = 0
            for i, seg in enumerate(segs):
                is_last = i == len(segs) - 1
                idx = next((j for j, h in enumerate(hints) if j not in used and h == seg), None)
                if idx is None and is_last and len(seg) >= 3:
                    idx = next((j for j, h in enumerate(hints) if j not in used and h.startswith(seg)), None)
                if idx is None:
                    ok = False
                    break
                used.add(idx)
                seg_hits += 1
            if ok and seg_hits >= needed:
                return True

    return False


def raw_locked_use_status() -> dict:
    p = subprocess.run([LU, "status", "--json"], capture_output=True, text=True, timeout=20)
    return json.loads(p.stdout or "{}")


def wait_locked_use_ready(max_wait_sec: float = 28.0):
    deadline = time.time() + max_wait_sec
    while True:
        raw = raw_locked_use_status()
        state = (raw.get("session") or {}).get("state")
        available = bool(raw.get("available"))
        protected_active = bool(raw.get("protectedSessionActive"))
        shields_releasing = bool(raw.get("shieldsReleasing"))
        stage = str(raw.get("stage") or "").lower()
        blockers = raw.get("blockers") or []
        blockers_txt = " ".join(blockers).lower()
        cd = raw.get("cooldownRemainingSeconds") or 0

        # Critical race guard: if another locked-use session is currently holding a temporary
        # protected unlock or releasing shields, `session.state` transiently reads "unlocked".
        # Never mistake that for a human-unlocked desktop! Wait until locked-use returns to idle.
        if protected_active or shields_releasing or stage in ("preparing", "authorizing", "unlocking", "active", "relocking", "releasing"):
            if time.time() < deadline:
                time.sleep(1.2)
                continue
            raise SendError("busy", "锁屏通道正忙（另一个锁屏任务尚未结束），请稍后再试")

        if state != "locked":
            return state, raw
        if available:
            return "locked", raw
        if ("shield" in blockers_txt or "releasing" in blockers_txt or (cd and cd <= 20)) and time.time() < deadline:
            time.sleep(1.5)
            continue
        if cd:
            raise SendError("cooldown", f"锁屏通道冷却中，约 {cd} 秒后再试")
        raise SendError("unavailable", f"locked-use 不可用: {'; '.join(blockers)[:250]}")


def send_wechat(req: dict) -> dict:
    verify_caller_gate(req)
    messages = [str(m).strip() for m in (req.get("messages") or []) if str(m).strip()]
    if not messages:
        raise SendError("empty_messages", "没有可发送的消息内容")
    if len(messages) > 8:
        raise SendError("too_many_messages", "单次最多连续发送 8 条消息")

    search_queries = [str(q).strip() for q in (req.get("searchQueries") or []) if str(q).strip()]
    verify_names = [str(v).strip() for v in (req.get("verifyNames") or []) if str(v).strip()]
    member_hints = [str(m).strip() for m in (req.get("memberHints") or []) if str(m).strip()]
    display_name = str(req.get("displayName") or "").strip()
    dry_run = bool(req.get("dryRun", False))
    debug_save_path = str(req.get("debugSavePath") or "").strip() if dry_run else ""

    if not search_queries:
        raise SendError("no_search_query", "无法定位目标微信会话（缺少可用搜索标识）")
    if not verify_names and not member_hints:
        raise SendError("no_verify_name", "缺少目标会话核验名称，拒绝发送")

    os.makedirs(LOCK_DIR, exist_ok=True)
    with open(GUI_LOCK_PATH, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        # 2026-12-19: locked-use watchdog aborted sends with activeDisplayCountUnavailable when the
        # display slept (displaysleep=2). Hold a display-sleep assertion for the send only; -t caps it.
        caff = None
        try:
            caff = subprocess.Popen(["/usr/bin/caffeinate", "-d", "-t", "180"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            caff = None
        try:
            state, _st = wait_locked_use_ready()
            if state != "locked":
                # 2026-12-18: unlocked-mode Cmd+F failed silently while the user was typing and pasted
                # search queries into the active chat. Unlocked GUI sending is disabled (fail-closed).
                raise SendError("not_locked", "电脑正在使用中（未锁屏），为防误发已拒绝发送，请锁屏后再点「发送微信」")
            mode = "locked"
            old_clip = get_clipboard()
            prev_app = "" if mode == "locked" else frontmost_bundle_id()
            tmp_png = None

            def cleanup_tmp():
                nonlocal tmp_png
                if tmp_png and os.path.exists(tmp_png):
                    try:
                        os.remove(tmp_png)
                    except OSError:
                        pass
                    tmp_png = None

            try:
                if mode == "locked":
                    w = wx_gui.main_window()
                else:
                    w = unlocked_main_window()

                win_id = w["id"]
                wx, wy, ww, wh = w["x"], w["y"], w["w"], w["h"]

                def do_click(rx, ry):
                    if mode == "locked":
                        wx_gui.lu("click", "--window-id", win_id, "--x", int(rx), "--y", int(ry), "--require-locked")
                    else:
                        cg_click(wx + rx, wy + ry)

                def do_key(k):
                    if mode == "locked":
                        wx_gui.lu("key", "--window-id", win_id, "--key", k, "--require-locked")
                    else:
                        cg_key(k)

                def do_capture(path):
                    if mode == "locked":
                        wx_gui.capture(w, path)
                    else:
                        unlocked_capture(win_id, path)

                verified_header = None
                last_observed = ""
                last_items = []
                used_query = None
                attempt_logs = []

                # Try up to 3 search queries (e.g. unique alias/id first, then remark, then nickname)
                for attempt_idx, query in enumerate(search_queries[:3]):
                    # 1. Clear any stray popup/search overlay & switch to Chats tab
                    try:
                        do_key("Escape")
                    except Exception:
                        pass
                    time.sleep(0.2)
                    try:
                        do_click(30, 119)
                    except Exception:
                        pass
                    time.sleep(0.55)

                    # 2. Open search bar & input query cleanly
                    do_key("cmd+f")
                    time.sleep(0.65)
                    do_key("cmd+a")
                    time.sleep(0.15)
                    if mode == "locked" and query.isascii():
                        wx_gui.lu("type", "--window-id", win_id, "--text", query, "--require-locked")
                    else:
                        set_clipboard_text(query)
                        time.sleep(0.08)
                        do_key("cmd+v")
                    time.sleep(1.35)
                    do_key("Return")
                    time.sleep(1.2)

                    # 3. Capture & verify active chat header via Apple Vision OCR
                    fd, tmp_png = tempfile.mkstemp(prefix="wx_verify_", suffix=".png", dir="/tmp")
                    os.close(fd)
                    os.chmod(tmp_png, 0o600)
                    do_capture(tmp_png)
                    if debug_save_path:
                        import shutil
                        os.makedirs(os.path.dirname(debug_save_path), exist_ok=True)
                        shutil.copy2(tmp_png, debug_save_path)
                        os.chmod(debug_save_path, 0o600)
                    observed, items = ocr_chat_header(tmp_png, ww, wh)
                    matched = header_matches(observed, verify_names, member_hints)
                    scale2_info = None
                    if not matched:
                        # 2026-12-21: Vision rev3 misread a narrow 1x header crop ("示例联系人" -> garbled ASCII);
                        # re-read the exact same header image at 2x scale before rejecting (still fail-closed).
                        obs2, items2 = ocr_chat_header(tmp_png, ww, wh, scale=2.0)
                        scale2_info = {"observed": obs2, "ocrItems": items2[:6]}
                        if header_matches(obs2, verify_names, member_hints):
                            observed, items, matched = obs2, items2, True
                        elif obs2:
                            observed, items = obs2, items2
                    cleanup_tmp()

                    last_observed = observed
                    last_items = items
                    log_entry = {"query": query, "observed": observed, "ocrItems": items[:6]}
                    if scale2_info:
                        log_entry["scale2"] = scale2_info
                    attempt_logs.append(log_entry)
                    if matched:
                        verified_header = observed
                        used_query = query
                        break

                    # Clear search/overlay before fallback attempt
                    try:
                        do_key("Escape")
                    except Exception:
                        pass
                    time.sleep(0.35)

                if not verified_header:
                    raise SendError(
                        "header_mismatch",
                        f"发前窗口核验未通过，已中止发送（期望「{display_name}」，实际识别到「{last_observed or '空'}」）",
                        detail={
                            "expected": verify_names,
                            "observed": last_observed,
                            "ocrItems": last_items[:8],
                            "attempts": attempt_logs,
                        },
                    )

                if dry_run:
                    return {
                        "ok": True,
                        "dryRun": True,
                        "mode": mode,
                        "usedQuery": used_query,
                        "verifiedHeader": verified_header,
                        "window": {"id": win_id, "w": ww, "h": wh},
                        "messageCount": len(messages),
                    }

                # 4. Click chat input box (safe whether right split panel is open or closed)
                input_x = max(340, min(460, int(ww * 0.35)))
                input_y = wh - 75
                do_click(input_x, input_y)
                time.sleep(0.25)

                # 5. Paste & send each message sequentially
                for idx, msg in enumerate(messages):
                    set_clipboard_text(msg)
                    time.sleep(0.08)
                    do_key("cmd+v")
                    time.sleep(0.25)
                    do_key("Return")
                    if idx + 1 < len(messages):
                        time.sleep(0.38)
                    else:
                        time.sleep(0.25)

                return {
                    "ok": True,
                    "dryRun": False,
                    "mode": mode,
                    "usedQuery": used_query,
                    "verifiedHeader": verified_header,
                    "sentCount": len(messages),
                }
            finally:
                cleanup_tmp()
                try:
                    set_clipboard(old_clip)
                except Exception:
                    pass
                if mode == "locked":
                    wx_gui.end()
                elif prev_app and prev_app != "com.tencent.xinWeChat":
                    try:
                        activate_bundle_id(prev_app)
                    except Exception:
                        pass
        finally:
            if caff is not None:
                try:
                    caff.terminate()
                    caff.wait(timeout=3)
                except Exception:
                    pass
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


if __name__ == "__main__":
    raw = sys.stdin.read()
    try:
        req = json.loads(raw)
        res = send_wechat(req)
        print(json.dumps(res, ensure_ascii=False))
    except SendError as e:
        print(json.dumps({"ok": False, "code": e.code, "error": str(e), "detail": e.detail}, ensure_ascii=False))
        sys.exit(2)
    except wx_gui.GuiError as e:
        print(json.dumps({"ok": False, "code": e.code, "error": str(e)}, ensure_ascii=False))
        sys.exit(2)
    except Exception as e:
        print(json.dumps({"ok": False, "code": "internal_error", "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        sys.exit(1)
