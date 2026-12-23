#!/usr/bin/env python3
"""mac_wechat_sns_reply.py — 锁屏下在 Mac 微信里回复一条朋友圈评论（draft_sns_reply 点卡后由 server.mjs 调用）。

Mac 微信 4.x 独立「朋友圈」窗口（440×560 pt）标定：
  前置「朋友圈」窗口（没有就从主窗口 发现(30,266) → 朋友圈(150,75) 打开），停在详情页先点返回(76,24)
  → 铃铛(372,24) 弹出「全部互动消息」浮层（layer 3，只能 screencapture -l 截）→ OCR 找「<备注名> / 评论片段」点开
  → 窗口内进入动态「详情」→ Tab 把焦点移进列表，再逐次 Down 滚动（End / PageDown / 滚动条在详情页都不动）
  → OCR 找到该评论点一下 → 底部出现「回复 <备注名>」输入框和「发送」→ 粘贴 → 点「发送」→ 屏幕 / sns.db 核验。
每一步核验不过就停（fail-closed）；只在锁屏下操作，结束必 locked-use end、恢复剪贴板、详情页点返回。
dryRun=true 时走到出现输入框为止，不粘贴不发送（标定 / 自测用，不需要点卡口令）。
"""
import json, os, re, sqlite3, subprocess, sys, tempfile, time, fcntl

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mac_wechat_send as ms  # type: ignore  (复用口令闸门、剪贴板、锁屏就绪判断)
from mac_wechat_send import SendError, wx_gui  # type: ignore

PLAIN = os.path.expanduser("~/.nia/wechat-db/plain")
SELF = None
try:
    import wxconf  # type: ignore
    SELF = wxconf.self_id()
    PLAIN = wxconf.plain_dir()
except Exception:
    pass

CAL = {
    # 主窗口（找不到「朋友圈」窗口时用来打开它）
    "discover": (30, 266),
    "momentsTab": (150, 75),
    # 「朋友圈」独立窗口 440×560 pt（2026-12-19 19:50 实测），窗口内 logical pt
    "bell": (372, 24),
    "back": (76, 24),
    "neutral": (200, 30),
}


def norm(s):
    t = ms.norm_title(s or "")
    # Vision OCR reads multiplication signs ("×") as ASCII "x" in Moments captions.
    return re.sub(r"[×✕✖]", "x", t)


def ocr(png, scale, rect=None):
    """整图或 rect=(x0,y0,x1,y1)（logical pt）区域做 Vision OCR，返回 [{text,x,y,w,h}]（logical pt，左上原点）。"""
    jxa = """
ObjC.import("Foundation"); ObjC.import("Vision"); ObjC.import("CoreImage"); ObjC.import("AppKit");
var ci = $.CIImage.imageWithContentsOfURL($.NSURL.fileURLWithPath(%s));
var W = ci.extent.size.width, H = ci.extent.size.height, s = %f;
var r = %s; var x0 = r ? r[0]*s : 0, y0 = r ? r[1]*s : 0, x1 = r ? Math.min(r[2]*s, W) : W, y1 = r ? Math.min(r[3]*s, H) : H;
var cw = x1 - x0, ch = y1 - y0, cy = H - y1;
var img = ci.imageByCroppingToRect($.CGRectMake(x0, cy, cw, ch)).imageByApplyingTransform($.CGAffineTransformMakeTranslation(-x0, -cy));
var req = $.VNRecognizeTextRequest.alloc.init; req.setRecognitionLevel(0); req.setUsesLanguageCorrection(false);
req.setRecognitionLanguages($(["zh-Hans", "en-US"]));
$.VNImageRequestHandler.alloc.initWithCIImageOptions(img, $({})).performRequestsError($([req]), null);
var obs = req.results ? req.results.js : [];
JSON.stringify(obs.map(function(o){ var b = o.boundingBox; return {
  text: o.topCandidates(1).objectAtIndex(0).string.js,
  x: (x0 + b.origin.x*cw)/s, y: (y0 + (1-b.origin.y-b.size.height)*ch)/s, w: b.size.width*cw/s, h: b.size.height*ch/s}; }));
""" % (json.dumps(png), scale, json.dumps(list(rect)) if rect else "null")
    p = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa], capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise SendError("ocr_failed", "OCR 失败: %s" % (p.stderr or "").strip()[:200])
    items = json.loads(p.stdout.strip() or "[]")
    items.sort(key=lambda it: (round(it["y"]), it["x"]))
    return items


def snippet_ok(line, comment, n=6):
    """OCR 行文本（可能带「回复 <昵称>：」前缀、末尾截断…）是否就是这条评论。"""
    t = norm(re.sub(r"^回复\s*\S{1,40}?[:：]", "", line or ""))
    t = re.sub(r"(\.{2,}|…+)$", "", t)
    c = norm(comment)
    if not t or not c:
        return False
    k = min(n, len(c), len(t))
    return k >= min(3, len(c)) and c[:k] == t[:k]


def name_ok(text, name):
    a, b = norm(text), norm(name)
    return bool(a) and bool(b) and (a == b or (len(b) >= 3 and a.startswith(b) and len(a) <= len(b) + 2))


def join_ocr_lines(items):
    """按基线 y 聚类成行（容差 6pt），行内按 x 从左到右拼接，避免 OCR 同行 boxes 因 round(y) 抖动乱序。"""
    lines = []
    for it in sorted(items, key=lambda x: (x["y"], x["x"])):
        if lines and abs(it["y"] - lines[-1][0]) <= 6:
            lines[-1][1].append(it)
        else:
            lines.append([it["y"], [it]])
    out = []
    for _, row in lines:
        row.sort(key=lambda x: x["x"])
        out.append("".join(i["text"] for i in row))
    return "".join(out)


def paste_matches(items, message):
    """核验输入框 OCR 文本是否包含待发内容（fail-closed，同时容忍中英边界单个 OCR 差异）。"""
    non_btn = [i for i in items if norm(i["text"]) != "发送"]
    body = norm(join_ocr_lines(non_btn))
    msg = norm(message)
    if not body or not msg:
        return False, body
    head = msg[:min(6, len(msg))]
    if head in body:
        return True, body
    tail_clean = re.sub(r"[?？。！!.,，~～]+$", "", msg)
    if len(msg) >= 8 and len(tail_clean) >= 6 and msg[:4] in body and tail_clean[-3:] in body:
        return True, body
    return False, body


def save_fail_debug(payload):
    """把失败时的本机 OCR 诊断写入 0700 状态目录（0600，覆盖写）。"""
    try:
        os.makedirs(ms.LOCK_DIR, mode=0o700, exist_ok=True)
        path = os.path.join(ms.LOCK_DIR, "last-sns-reply-fail.json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def find_comment(items, name, comment):
    """在 OCR 结果里找「名字一行 + 下方紧跟评论片段」，返回 (name_item, text_item)，取最下面一处。"""
    hit = None
    for i, it in enumerate(items):
        if not name_ok(it["text"], name):
            continue
        for jt in items[i + 1:i + 6]:
            if 8 <= jt["y"] - it["y"] <= 45 and abs(jt["x"] - it["x"]) <= 40 and snippet_ok(jt["text"], comment):
                hit = (it, jt)
                break
    return hit


def sns_has_my_reply(feed_tid, chat_id, message, since):
    p = os.path.join(PLAIN, "sns.db")
    try:
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=5)
        c.text_factory = bytes
        tid = int(feed_tid)
        row = None
        low = tid & 0x7FFFFFFFFFFFFFFF
        for k in (tid, low, low - (1 << 63)):
            row = c.execute("select content from SnsTimeLine where tid=?", (k,)).fetchone()
            if row:
                break
        c.close()
    except Exception:
        return False
    if not row:
        return False
    x = row[0].decode("utf-8", "replace")
    for blk in re.findall(r"<user_comment>(.*?)</user_comment>", x, re.S):
        g = lambda t: (re.search(r"<%s>(.*?)</%s>" % (t, t), blk, re.S) or [None, ""])[1]
        if g("username") == SELF and g("ref_username") == chat_id and norm(g("content")) == norm(message):
            try:
                if int(g("create_time") or 0) >= since - 120:
                    return True
            except ValueError:
                pass
    return False


def reply_sns(req):
    dry = bool(req.get("dryRun"))
    if not dry:
        ms.verify_caller_gate(req)
    chat_id = str(req.get("chatId") or "").strip()
    name = str(req.get("displayName") or "").strip()
    comment = str(req.get("commentText") or "").strip()
    summary = str(req.get("feedSummary") or "").strip()
    feed_tid = str(req.get("feedTid") or "").strip()
    message = str(req.get("message") or "").strip()
    if not (chat_id and name and comment and feed_tid) or (not dry and not message):
        raise SendError("bad_request", "缺少目标评论信息或回复内容")
    if len(message) > 500:
        raise SendError("too_long", "朋友圈回复不超过 500 字")

    os.makedirs(ms.LOCK_DIR, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="wx_sns_", dir="/tmp")
    os.chmod(tmpdir, 0o700)
    steps = []
    with open(ms.GUI_LOCK_PATH, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        caff = subprocess.Popen(["/usr/bin/caffeinate", "-d", "-t", "300"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        old_clip = ms.get_clipboard()
        started = int(time.time())
        mw = None
        try:
            state, _ = ms.wait_locked_use_ready()
            if state != "locked":
                raise SendError("not_locked", "电脑正在使用中（未锁屏），为防误操作已拒绝，请锁屏后再点")
            main = wx_gui.main_window()

            def moments_win():
                ws = [x for x in wx_gui.windows(wx_gui.wechat_pid()) if x["layer"] == 0 and x["name"] == "朋友圈"]
                return ws[0] if ws else None

            def big_popovers():
                return [x for x in wx_gui.windows(wx_gui.wechat_pid()) if x["layer"] == 3 and x["w"] >= 250 and x["h"] >= 250]

            def click(win, x, y, screen=False):
                a = ["click", "--window-id", win["id"], "--x", int(x), "--y", int(y), "--require-locked"]
                if screen:
                    a.insert(3, "--screen")
                wx_gui.lu(*a)

            def key(win, k):
                wx_gui.lu("key", "--window-id", win["id"], "--key", k, "--require-locked")

            n = [0]

            def shot(win, rect=None):
                n[0] += 1
                out = os.path.join(tmpdir, "s%02d.png" % n[0])
                wx_gui.lu("exec", "--require-locked", "--", "/usr/sbin/screencapture", "-x", "-o", "-l", str(win["id"]), out, check=False)
                if not os.path.exists(out):
                    raise SendError("capture_failed", "截图失败")
                scale = 2.0
                try:
                    o = subprocess.run(["/usr/bin/sips", "-g", "pixelWidth", out], capture_output=True, text=True, timeout=10).stdout
                    scale = int(re.search(r"pixelWidth:\s*(\d+)", o).group(1)) / float(win["w"])
                except Exception:
                    pass
                return ocr(out, scale, rect)

            def is_detail(items):
                return any(norm(i["text"]) == "详情" for i in items if i["y"] < 40)

            # 1. 打开 / 前置「朋友圈」窗口，停在详情页就先返回时间线
            mw = moments_win()
            for attempt in range(3):
                if mw:
                    break
                click(main, *CAL["discover"]); time.sleep(1.2)
                click(main, *CAL["momentsTab"]); time.sleep(2.5)
                mw = moments_win()
            if not mw:
                raise SendError("no_moments_window", "没打开「朋友圈」窗口")
            wh = mw["h"]
            for p in big_popovers():
                key(mw, "Escape"); time.sleep(0.5)
                break
            click(mw, *CAL["neutral"]); time.sleep(0.6)
            for _ in range(3):
                if not is_detail(shot(mw, (0, 0, mw["w"], 40))):
                    break
                click(mw, *CAL["back"]); time.sleep(1.5)
            steps.append("timeline")

            # 2. 铃铛 → 全部互动消息浮层（layer 3）
            pops = []
            for attempt in range(3):
                click(mw, *CAL["neutral"]); time.sleep(0.6)
                click(mw, *CAL["bell"]); time.sleep(2.5)
                pops = big_popovers()
                if pops:
                    break
            if not pops:
                raise SendError("no_popover", "没打开朋友圈「互动消息」列表")
            pop = pops[0]
            items = shot(pop)
            if not any("互动消息" in it["text"] for it in items):
                key(mw, "Escape")
                raise SendError("popover_mismatch", "浮层不是「互动消息」列表")
            hit = find_comment(items, name, comment)
            if not hit:
                key(mw, "Escape")
                raise SendError("comment_not_in_list", "互动消息列表顶部没找到「%s：%s」" % (name, comment[:12]),
                                detail=[it["text"] for it in items][:20])
            it = hit[1]
            click(mw, pop["x"] + it["x"] + min(40, it["w"] / 2), pop["y"] + it["y"] + it["h"] / 2, screen=True); time.sleep(2.5)
            mw = moments_win() or mw
            steps.append("opened_feed")

            # 3. 详情页核验动态
            items = shot(mw)
            if not is_detail(items):
                raise SendError("detail_not_open", "没进入动态详情页")
            if summary and not summary.startswith("[") and not any(snippet_ok(i["text"], summary, 5) for i in items):
                raise SendError("feed_mismatch", "详情页不是「%s」这条动态" % summary[:12])

            # 4. 翻到这条评论：12-19 实测详情页 End / PageDown / 滚动条都不动，Tab 把焦点移进列表后 Down 才会滚
            target = None
            tabbed = False
            for _ in range(14):
                hit = find_comment(items, name, comment)
                if hit and hit[1]["y"] + hit[1]["h"] < wh - 6:
                    target = hit[1]
                    break
                if not tabbed:
                    key(mw, "Tab"); time.sleep(0.4)
                    tabbed = True
                key(mw, "Down"); time.sleep(0.8)
                items = shot(mw)
            if not target:
                raise SendError("comment_not_found", "详情页里没找到「%s：%s」" % (name, comment[:12]))

            # 5. 点评论，核验底部出现「回复 <名字>」输入框
            box = False
            bottom = (0, max(0, wh - 220), mw["w"], wh)
            for attempt in range(3):
                click(mw, target["x"] + min(target["w"] * 0.75, 150), target["y"] + target["h"] / 2); time.sleep(1.2)
                items = shot(mw, bottom)
                ph = [i for i in items if norm(i["text"]).startswith(norm("回复"))]
                if any(name_ok(re.sub(r"^回复\s*", "", i["text"]), name) for i in ph) and any(norm(i["text"]) == "发送" for i in items):
                    box = True
                    break
                hit = find_comment(shot(mw), name, comment)
                if hit:
                    target = hit[1]
            if not box:
                key(mw, "Escape")
                raise SendError("reply_box_mismatch", "没出现「回复 %s」输入框" % name, detail=[i["text"] for i in items])
            steps.append("reply_box")
            if dry:
                key(mw, "Escape")
                return {"ok": True, "dryRun": True, "steps": steps}

            # 6. 粘贴并点「发送」（留足剪贴板生效时间；若输入框仍空且占位符还在，点一次占位符重试一次，绝不重复粘贴）
            paste_items = items
            send_btn = []
            body = ""
            ok_paste = False
            for paste_try in range(2):
                if paste_try == 1:
                    ph_now = [
                        i for i in paste_items
                        if norm(i["text"]).startswith(norm("回复"))
                        and name_ok(re.sub(r"^回复\s*", "", i["text"]), name)
                    ]
                    has_partial = bool(norm(message)[:3]) and norm(message)[:3] in body
                    if not (send_btn and ph_now and not has_partial):
                        break
                    p0 = ph_now[-1]
                    click(mw, p0["x"] + min(40, p0["w"] / 2), p0["y"] + p0["h"] / 2); time.sleep(0.4)
                ms.set_clipboard_text(message); time.sleep(0.25)
                key(mw, "cmd+v"); time.sleep(0.9)
                paste_items = shot(mw, bottom)
                send_btn = [i for i in paste_items if norm(i["text"]) == "发送"]
                ok_paste, body = paste_matches(paste_items, message)
                if send_btn and ok_paste:
                    break
            if not send_btn or not ok_paste:
                ocr_summary = " | ".join(i["text"] for i in paste_items)
                save_fail_debug({
                    "ts": int(time.time()),
                    "steps": steps,
                    "sendBtnFound": bool(send_btn),
                    "pasteOk": ok_paste,
                    "messageNorm": norm(message),
                    "bodyNorm": body,
                    "bottomRect": list(bottom),
                    "items": paste_items,
                })
                key(mw, "Escape")
                raise SendError(
                    "paste_unverified",
                    "输入框里没看到要发的内容或没找到「发送」，已停止（send=%s, pasteOk=%s, ocr=%s）"
                    % (bool(send_btn), ok_paste, ocr_summary[-120:]),
                    detail=[i["text"] for i in paste_items][:20],
                )
            b = send_btn[-1]
            click(mw, b["x"] + b["w"] / 2, b["y"] + b["h"] / 2); time.sleep(2.0)
            steps.append("sent_click")

            # 7. 核验：输入框收起且屏幕上出现我的回复 / 本地库里有我回他的评论
            items = shot(mw)
            still = any(norm(i["text"]) == "发送" for i in items)
            on_screen = (not still) and any(norm(message)[:8] in norm(i["text"]) for i in items)
            in_db = False
            if not on_screen:
                for _ in range(30):
                    if sns_has_my_reply(feed_tid, chat_id, message, started):
                        in_db = True
                        break
                    time.sleep(2.0)
            if not (on_screen or in_db):
                raise SendError("unverified", "点了发送，但屏幕和本地库都没看到这条回复，请到手机上确认")
            return {"ok": True, "dryRun": False, "verified": "screen" if on_screen else "db", "steps": steps}
        finally:
            try:
                ms.set_clipboard(old_clip)
            except Exception:
                pass
            try:
                if mw:
                    wx_gui.lu("click", "--window-id", mw["id"], "--x", CAL["back"][0], "--y", CAL["back"][1], "--require-locked", check=False)
            except Exception:
                pass
            wx_gui.end()
            try:
                caff.terminate()
            except Exception:
                pass
            if not req.get("keepShots"):
                subprocess.run(["/bin/rm", "-rf", tmpdir])
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


if __name__ == "__main__":
    try:
        res = reply_sns(json.loads(sys.stdin.read()))
        print(json.dumps(res, ensure_ascii=False))
    except SendError as e:
        print(json.dumps({"ok": False, "code": e.code, "error": str(e), "detail": e.detail}, ensure_ascii=False)); sys.exit(2)
    except wx_gui.GuiError as e:
        print(json.dumps({"ok": False, "code": e.code, "error": str(e)}, ensure_ascii=False)); sys.exit(2)
    except Exception as e:
        print(json.dumps({"ok": False, "code": "internal_error", "error": "%s: %s" % (type(e).__name__, e)}, ensure_ascii=False)); sys.exit(1)
