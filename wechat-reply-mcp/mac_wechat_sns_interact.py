#!/usr/bin/env python3
"""mac_wechat_sns_interact.py — 锁屏下给别人的一条朋友圈点赞或评论（draft_sns_like / draft_sns_comment 点卡后由 server.mjs 调用）。

Mac 微信 4.x 朋友圈是独立窗口「朋友圈」（440×560 pt），实测标定：
  主窗口 发现(30,266) → 朋友圈(150,75) 打开/前置「朋友圈」窗口 → 顶部刷新(336,24) 回到最新
  → Home 回顶后逐次 Down（焦点逐条下移；PageDown 会跳过内容），OCR 找「<备注名>」一行 + 紧跟的正文片段 → 该条下方第一个时间行（「N分钟前」等）同一行右侧 (400, y) 是「••」
  → 点「••」弹出 layer 3 小浮层（约 181×37，左「赞」/「取消」，右「评论」）
  → 赞：点「赞」，再点「••」看浮层变成「取消」核验，或本地库 like_flag=1
  → 评论：点「评论」，动态下方出现输入框（占位「评论」）和「发送」→ 粘贴 → 核验 → 点「发送」→ 屏幕 / 本地库核验。
每一步核验不过就停（fail-closed）；只在锁屏下操作，结束必 locked-use end、恢复剪贴板。
dryRun=true：赞走到浮层出现为止，评论走到输入框出现为止，不点赞不粘贴（自测用，不需要点卡口令）。
"""
import json, os, re, sqlite3, subprocess, sys, tempfile, time, fcntl

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mac_wechat_send as ms  # type: ignore
from mac_wechat_send import SendError, wx_gui  # type: ignore
from mac_wechat_sns_reply import ocr, norm, name_ok, snippet_ok, PLAIN, SELF  # type: ignore

CAL = {
    "discover": (30, 266),
    "momentsTab": (150, 75),
    "chatsTab": (30, 119),
    "refresh": (336, 24),
    "dotsX": 400,
    "neutral": (120, 30),
    "focus": (12, 320),   # 左侧留白，点一下让列表拿到键盘焦点（Home / Down 才生效）
    "popoutOffsetX": 30,  # 内嵌「朋友圈」面板右上角「独立窗口」图标距面板右边缘的 logical pt
    "popoutY": 28,
}
TIME_RE = re.compile(r"(刚刚|\d+\s*分钟前|\d+\s*小时前|昨天|\d+\s*天前|\d{1,2}月\d{1,2}日)")


def find_popout_pt(png, win_w, scale):
    """在内嵌「朋友圈」的主窗口截图里定位右上角「独立窗口」按钮（弹出为独立「朋友圈」窗口）。"""
    try:
        from PIL import Image
        im = Image.open(png).convert("L")
        s = float(scale)
        w_px, h_px = im.size
        ys = [int(y * s) for y in (50, 80, 110, 140, 170) if int(y * s) < h_px]
        run = 0
        for x in range(int(450 * s), min(w_px, int(win_w * s)) - int(4 * s)):
            if all(im.getpixel((x, y)) >= 225 for y in ys):
                run += 1
                if run >= max(3, int(2 * s)):
                    edge_x = (x - run + 1) / s
                    return (int(round(edge_x - CAL["popoutOffsetX"])), CAL["popoutY"])
            else:
                run = 0
        if win_w < 900:
            return (int(round(win_w - CAL["popoutOffsetX"])), CAL["popoutY"])
    except Exception:
        pass
    return None


def feed_state(feed_tid):
    """读本地 sns.db 这条动态：(like_flag, [我的评论内容...])。"""
    p = os.path.join(PLAIN, "sns.db")
    try:
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=5)
        c.text_factory = bytes
        row = c.execute("select content from SnsTimeLine where tid=?", (int(feed_tid),)).fetchone()
        c.close()
    except Exception:
        return None, []
    if not row:
        return None, []
    x = row[0].decode("utf-8", "replace")
    m = re.search(r"<like_flag>(\d)</like_flag>", x)
    mine = []
    for blk in re.findall(r"<user_comment>(.*?)</user_comment>", x, re.S):
        g = lambda t: (re.search(r"<%s>(.*?)</%s>" % (t, t), blk, re.S) or [None, ""])[1]
        if g("username") == SELF and g("type") in ("", "2"):
            mine.append(g("content"))
    return (m.group(1) == "1") if m else None, mine


def newer_count(feed_tid):
    """本地 sns.db 里比这条新的动态条数（tid 随时间递增）。"""
    p = os.path.join(PLAIN, "sns.db")
    try:
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=5)
        n = c.execute("select count(*) from SnsTimeLine where tid>?", (int(feed_tid),)).fetchone()[0]
        c.close()
        return int(n)
    except Exception:
        return 0


def interact(req):
    dry = bool(req.get("dryRun"))
    if not dry:
        ms.verify_caller_gate(req)
    action = str(req.get("action") or "")
    name = str(req.get("displayName") or "").strip()
    summary = str(req.get("feedSummary") or "").strip()
    feed_tid = str(req.get("feedTid") or "").strip()
    message = str(req.get("message") or "").strip()
    if action not in ("like", "comment") or not (name and feed_tid):
        raise SendError("bad_request", "缺少目标动态信息")
    is_link = summary.startswith("[链接] ")
    match_text = summary[len("[链接] "):].strip() if is_link else summary
    if not match_text or (not is_link and summary.startswith("[")):
        raise SendError("no_text", "这条动态没有文字，没法在时间线里可靠定位，已拒绝")
    if action == "comment" and not dry and not message:
        raise SendError("bad_request", "缺少评论内容")
    if len(message) > 500:
        raise SendError("too_long", "朋友圈评论不超过 500 字")

    os.makedirs(ms.LOCK_DIR, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="wx_snsi_", dir="/tmp")
    os.chmod(tmpdir, 0o700)
    steps = []
    with open(ms.GUI_LOCK_PATH, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        caff = subprocess.Popen(["/usr/bin/caffeinate", "-d", "-t", "420"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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

            def popups():
                return [x for x in wx_gui.windows(wx_gui.wechat_pid()) if x["layer"] == 3 and x["h"] < 60 and 100 <= x["w"] <= 300]

            def click(win, x, y, screen=False):
                a = ["click", "--window-id", win["id"], "--x", int(x), "--y", int(y), "--require-locked"]
                if screen:
                    a.insert(3, "--screen")
                wx_gui.lu(*a)

            def key(win, k):
                wx_gui.lu("key", "--window-id", win["id"], "--key", k, "--require-locked")

            n = [0]

            def raw_shot(win):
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
                return out, scale

            def shot(win):
                out, scale = raw_shot(win)
                return ocr(out, scale)

            # 1. 打开 / 前置「朋友圈」窗口（主窗口内嵌「朋友圈」时，点工具栏右上角「独立窗口」弹出）
            mw = moments_win()
            for attempt in range(3):
                if mw:
                    break
                click(main, *CAL["discover"]); time.sleep(1.2)
                click(main, *CAL["momentsTab"]); time.sleep(2.5)
                mw = moments_win()
                if not mw:
                    out, scale = raw_shot(main)
                    left = ocr(out, scale, (0, 0, 320, 120))
                    if any("发现" in it["text"] for it in left) and any("朋友圈" in it["text"] for it in left):
                        pop_pt = find_popout_pt(out, main["w"], scale)
                        if pop_pt:
                            click(main, *pop_pt); time.sleep(2.0)
                            mw = moments_win()
                            if mw:
                                steps.append("popped_out")
            if not mw:
                raise SendError("no_moments_window", "没打开「朋友圈」窗口")
            click(mw, *CAL["neutral"]); time.sleep(0.6)
            click(mw, *CAL["refresh"]); time.sleep(3.0)
            mw = moments_win() or mw
            click(mw, *CAL["focus"]); time.sleep(0.5)
            key(mw, "Home"); time.sleep(1.0)   # 键盘焦点会停在上次的位置，Down 会先跳过去；Home 把焦点拉回第一条
            steps.append("moments")

            # 2. 翻页找到这条动态
            # 老动态（比如前一天的）上面可能压着 100+ 条，逐条 OCR 会超出 90 次上限：先按本地库里比它新的条数
            # 不截图快速 Down 跳过大约八成（留余量防止库里有时间线不显示的条目），再逐条 OCR
            newer = newer_count(feed_tid)
            skip = max(0, int(newer * 0.8) - 10)
            for _ in range(skip):
                key(mw, "Down"); time.sleep(0.4)
            if skip:
                time.sleep(0.8)
                steps.append("skip%d" % skip)
            target = None
            pending = None   # 上一屏已找到名字+正文、但时间行没露出来时，名字的 y
            for page in range(90):
                items = shot(mw)
                if pending is not None:
                    # 上一屏名字+正文在、时间行没露出：滚过后名字已出屏，时间行应是左栏最上面的一行
                    left = [jt for jt in items if jt["x"] <= 120 and jt["y"] > 40]
                    if left and TIME_RE.match(norm(left[0]["text"])) and left[0]["y"] + left[0]["h"] / 2 < mw["h"] - 5 \
                            and not any(name_ok(jt["text"], name) for jt in left):
                        target = (None, left[0])
                        break
                    pending = None
                # 纯链接卡片左侧有缩略图，标题右移约 60pt、y 偏移约 45pt，且头像里可能混入 OCR 文字
                max_dy = 85 if is_link else 60
                min_dx, max_dx = (-10, 100) if is_link else (-30, 30)
                body_limit = 8 if is_link else 4
                for i, it in enumerate(items):
                    if not name_ok(it["text"], name) or it["x"] > 120:
                        continue
                    matched = False
                    for jt in items[i + 1:i + 1 + body_limit]:
                        dy = jt["y"] - it["y"]
                        if dy > max_dy:
                            break
                        if dy >= 4 and min_dx <= jt["x"] - it["x"] <= max_dx and snippet_ok(jt["text"], match_text, 6):
                            matched = True
                            break
                    if not matched:
                        continue
                    tl = None
                    for jt in items[i + 1:]:
                        if jt["x"] <= 120 and TIME_RE.match(norm(jt["text"])):
                            tl = jt
                            break
                    if tl and tl["y"] + tl["h"] / 2 < mw["h"] - 5:
                        target = (it, tl)
                    else:
                        pending = it["y"]
                    break
                if target:
                    break
                # PageDown 一次滚动比可见高度还多，会跳过整条动态；Down 是把焦点移到下一条动态（先 Home 回顶），逐条走不漏
                key(mw, "Down"); time.sleep(0.8)
            if not target:
                raise SendError("feed_not_found", "朋友圈时间线里没找到「%s：%s」" % (name, summary[:12]))
            steps.append("found_feed")
            tl = target[1]
            dots = (CAL["dotsX"], tl["y"] + tl["h"] / 2)

            def open_popup():
                for attempt in range(3):
                    click(mw, *dots); time.sleep(0.9)
                    ps = popups()
                    if ps:
                        p = ps[0]
                        return p, shot(p)
                    click(mw, *CAL["neutral"]); time.sleep(0.6)
                raise SendError("no_popup", "点「••」没弹出赞 / 评论浮层")

            pop, pitems = open_popup()
            texts = [norm(i["text"]) for i in pitems]
            like_it = [i for i in pitems if norm(i["text"]).endswith("赞")]
            cancel_it = [i for i in pitems if "取消" in norm(i["text"])]
            cmt_it = [i for i in pitems if "评论" in norm(i["text"])]
            if not cmt_it or not (like_it or cancel_it):
                key(mw, "Escape")
                raise SendError("popup_mismatch", "浮层不是赞 / 评论", detail=texts)
            steps.append("popup")

            if action == "like":
                if cancel_it:
                    key(mw, "Escape")
                    return {"ok": True, "dryRun": dry, "already": True, "verified": "screen", "steps": steps}
                if dry:
                    key(mw, "Escape")
                    return {"ok": True, "dryRun": True, "steps": steps}
                b = like_it[0]
                click(mw, pop["x"] + b["x"] + b["w"] / 2, pop["y"] + pop["h"] / 2, screen=True); time.sleep(1.5)
                steps.append("like_click")
                # 核验：再点「••」看到「取消」
                ok_screen = False
                try:
                    pop2, p2 = open_popup()
                    ok_screen = any("取消" in norm(i["text"]) for i in p2)
                    key(mw, "Escape")
                except SendError:
                    pass
                ok_db = False
                if not ok_screen:
                    for _ in range(40):
                        if feed_state(feed_tid)[0]:
                            ok_db = True
                            break
                        time.sleep(2.0)
                if not (ok_screen or ok_db):
                    raise SendError("unverified", "点了赞，但屏幕和本地库都没看到点赞成功，请到手机上确认")
                return {"ok": True, "dryRun": False, "verified": "screen" if ok_screen else "db", "steps": steps}

            # 评论
            b = cmt_it[0]
            click(mw, pop["x"] + b["x"] + b["w"] / 2, pop["y"] + pop["h"] / 2, screen=True); time.sleep(1.2)
            items = shot(mw)
            send_btn = [i for i in items if norm(i["text"]) == "发送"]
            if not send_btn:
                key(mw, "Escape")
                raise SendError("comment_box_missing", "没出现评论输入框", detail=[i["text"] for i in items][-12:])
            steps.append("comment_box")
            if dry:
                key(mw, "Escape")
                return {"ok": True, "dryRun": True, "steps": steps}
            ms.set_clipboard_text(message); time.sleep(0.1)
            key(mw, "cmd+v"); time.sleep(0.7)
            items = shot(mw)
            send_btn = [i for i in items if norm(i["text"]) == "发送"]
            sb = send_btn[-1] if send_btn else None
            near = "".join(i["text"] for i in items if sb and sb["y"] - 120 <= i["y"] <= sb["y"] + 10 and norm(i["text"]) != "发送")
            if not sb or norm(message)[:6] not in norm(near):
                key(mw, "Escape")
                raise SendError("paste_unverified", "输入框里没看到要发的内容或没找到「发送」，已停止")
            click(mw, sb["x"] + sb["w"] / 2, sb["y"] + sb["h"] / 2); time.sleep(2.0)
            steps.append("sent_click")
            items = shot(mw)
            still = any(norm(i["text"]) == "发送" for i in items)
            on_screen = (not still) and any(norm(message)[:6] in norm(i["text"]) for i in items)
            in_db = False
            if not on_screen:
                for _ in range(30):
                    if any(norm(c) == norm(message) for c in feed_state(feed_tid)[1]):
                        in_db = True
                        break
                    time.sleep(2.0)
            if not (on_screen or in_db):
                raise SendError("unverified", "点了发送，但屏幕和本地库都没看到这条评论，请到手机上确认")
            return {"ok": True, "dryRun": False, "verified": "screen" if on_screen else "db", "steps": steps}
        finally:
            try:
                ms.set_clipboard(old_clip)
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
        res = interact(json.loads(sys.stdin.read()))
        print(json.dumps(res, ensure_ascii=False))
    except SendError as e:
        print(json.dumps({"ok": False, "code": e.code, "error": str(e), "detail": e.detail}, ensure_ascii=False)); sys.exit(2)
    except wx_gui.GuiError as e:
        print(json.dumps({"ok": False, "code": e.code, "error": str(e)}, ensure_ascii=False)); sys.exit(2)
    except Exception as e:
        print(json.dumps({"ok": False, "code": "internal_error", "error": "%s: %s" % (type(e).__name__, e)}, ensure_ascii=False)); sys.exit(1)
