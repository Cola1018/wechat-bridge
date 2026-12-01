#!/usr/bin/env python3
"""解电脑微信 4.x 的加密图片（.dat V2）成普通 jpg。

密钥在 wechat.config.json 的 imageKeyFile（默认 ~/.murmur/image_key.json，和数据库密钥放一起）：
  {"aes_key": "...16位...", "xor_key": 115, "uin": ..., "wxid": "wxid_xxx"}
没有这个文件或解不开时，用 --find-key 拿缩略图离线爆破一遍（约 1600 万次 md5，Mac 上几十秒）。

用法：
  wx_img.py <会话 username，如 wxid_xxx 或 12345@chatroom> [--since 分钟数，默认 60] [--out 目录]
  wx_img.py --file x.dat [--out 目录]
  wx_img.py --find-key
输出一行 JSON：{"ok":true,"images":[{"src":..,"jpg":..,"mtime":..}]}
"""
import argparse, glob, re, hashlib, json, os, struct, subprocess, sys, time

HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
KEYF = wxconf.path('imageKeyFile')
DBKEYS = wxconf.path('dbKeysFile')
XW = wxconf.path('wechatDataDir')
OUT = wxconf.path('imgOutDir')
MAGIC = b'\x07\x08V2\x08\x07'
HEADS = (b'wxgf', b'\x89PNG', b'GIF8')


def aes_ecb_dec(key, data):
    try:
        from Crypto.Cipher import AES
        return AES.new(key, AES.MODE_ECB).decrypt(data)
    except ImportError:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        return d.update(data) + d.finalize()


def account_dir():
    wxid = wxconf.wxid()
    c = [d for d in glob.glob(os.path.join(XW, wxid + '*')) if os.path.isdir(os.path.join(d, 'msg'))]
    # 目录名是「wxid_4位后缀」，算图片密钥要用去掉后缀的 wxid（wxid_xxx_1a2b → wxid_xxx）
    if re.match(r'.+_[0-9a-f]{4}$', wxid):
        wxid = wxid.rsplit('_', 1)[0]
    if not c:
        raise SystemExit(json.dumps({'ok': False, 'msg': '找不到微信账号目录'}, ensure_ascii=False))
    return wxid, c[0]


def load_key():
    k = json.load(open(KEYF))
    return k['aes_key'].encode(), int(k['xor_key'])


def dec(b, key, xor):
    if b[:6] != MAGIC:  # 老格式：整文件 XOR
        return bytes(c ^ xor for c in b)
    a, x = struct.unpack('<II', b[6:14])
    b = b[15:]
    al = (a // 16 + 1) * 16  # AES 段带 PKCS7 补齐
    head = aes_ecb_dec(key, b[:al])
    head = head[:-head[-1]]
    if x:
        return head + b[al:len(b) - x] + bytes(c ^ xor for c in b[len(b) - x:])
    return head + b[al:]


def ffmpeg():
    for p in (wxconf.path('ffmpeg'), '/opt/homebrew/bin/ffmpeg', '/usr/local/bin/ffmpeg'):
        if os.path.exists(p):
            return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def wxgf_streams(raw):
    """把 wxgf 拆成若干路 HEVC Annex-B 码流：每路以 VPS（00 00 00 01 40 01）开头，
    两路之间前一路结尾是下一路的 4 字节大端长度前缀，切掉它。"""
    vps = [m.start() for m in re.finditer(re.escape(b'\x00\x00\x00\x01\x40\x01'), raw)]
    if not vps:
        i = raw.find(b'\x00\x00\x00\x01')
        return [raw[i:]] if i >= 0 else []
    out = []
    for n, s in enumerate(vps):
        e = len(raw) if n + 1 == len(vps) else vps[n + 1]
        if n + 1 < len(vps) and e - 4 > s and struct.unpack('>I', raw[e - 4:e])[0] == \
                (vps[n + 2] - 4 if n + 2 < len(vps) else len(raw)) - e:
            e -= 4
        out.append(raw[s:e])
    return out


def to_jpg(raw, dst):
    """raw 是解出来的明文：jpg/png/gif 直接存；wxgf（微信自家 HEVC 封装）截出码流转 jpg。"""
    if raw[:3] == b'\xff\xd8\xff':
        ext = '.jpg'
    elif raw[:8] == b'\x89PNG\r\n\x1a\n':
        ext = '.png'
    elif raw[:3] == b'GIF':
        ext = '.gif'
    elif raw[:4] == b'wxgf':
        segs = wxgf_streams(raw)
        ff = ffmpeg()
        if not segs or not ff:
            open(dst + '.wxgf', 'wb').write(raw)
            return dst + '.wxgf'
        # 带透明通道的图（多见于 PNG 截图）是两路独立 HEVC：一路 gray 的 Alpha 蒙版 + 一路彩色画面，
        # 顺序不固定也不保证只有两路；跳过 gray 那路，取第一路彩色的，都判断不出来就取最大的那路。
        h, best = dst + '.hevc', None
        try:
            for seg in sorted(segs, key=len, reverse=True) if len(segs) > 1 else segs:
                open(h, 'wb').write(seg)
                r = subprocess.run([ff, '-y', '-hide_banner', '-i', h, '-frames:v', '1', '-q:v', '2', dst + '.jpg'],
                                   capture_output=True, text=True, errors='replace')
                if r.returncode != 0:
                    continue
                gray = re.search(r'Video: hevc[^\n]*\bgray', r.stderr)
                if not gray:
                    return dst + '.jpg'
                best = best or seg
            if best is None:
                return None
            open(h, 'wb').write(best)  # 只有 gray 的（理论上不会有）：退回最大那路
            r = subprocess.run([ff, '-y', '-loglevel', 'error', '-i', h, '-frames:v', '1', '-q:v', '2', dst + '.jpg'],
                               capture_output=True)
            return dst + '.jpg' if r.returncode == 0 else None
        finally:
            if os.path.exists(h):
                os.remove(h)
    else:
        ext = '.bin'
    open(dst + ext, 'wb').write(raw)
    return dst + ext


def find_key():
    """拿最近的缩略图爆破：xor 从 JPEG 结尾 FFD9 推出，uin 低 8 位 = xor，再试 2^24 个高位。"""
    wxid, acc = account_dir()
    thumbs = sorted(glob.glob(os.path.join(acc, 'msg/attach/*/*/Img/*_t.dat')), key=os.path.getmtime)[-20:]
    for t in reversed(thumbs):
        b = open(t, 'rb').read()
        if b[:6] != MAGIC:
            continue
        xor = b[-1] ^ 0xD9
        if b[-2] ^ xor != 0xFF:
            continue
        blk = b[15:31]
        W = wxid.encode()
        for hi in range(1 << 24):
            uin = (hi << 8) | xor
            k = hashlib.md5(str(uin).encode() + W).hexdigest()[:16].encode()
            h = aes_ecb_dec(k, blk)
            if h[:4] in HEADS or h[:3] == b'\xff\xd8\xff':
                json.dump({'aes_key': k.decode(), 'xor_key': xor, 'uin': uin, 'wxid': wxid,
                           'found_at': time.strftime('%Y-%m-%d %H:%M:%S')}, open(KEYF, 'w'))
                os.chmod(KEYF, 0o600)
                return {'ok': True, 'uin': uin, 'key_file': KEYF}
        break  # 同一账号所有图同一把钥匙，一张试不出就不用再试
    return {'ok': False, 'msg': '没爆出来（缩略图格式不对或算法变了）'}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('chat', nargs='?')
    ap.add_argument('--file')
    ap.add_argument('--since', type=float, default=60, help='只解最近 N 分钟落盘的图')
    ap.add_argument('--out', default=OUT)
    ap.add_argument('--thumb', action='store_true', help='连缩略图 _t.dat 也解')
    ap.add_argument('--find-key', action='store_true')
    a = ap.parse_args()

    if a.find_key:
        print(json.dumps(find_key(), ensure_ascii=False))
        return
    if not os.path.exists(KEYF):
        r = find_key()
        if not r['ok']:
            print(json.dumps(r, ensure_ascii=False)); sys.exit(1)
    key, xor = load_key()
    os.makedirs(a.out, exist_ok=True)

    if a.file:
        files = [a.file]
    elif a.chat:
        _, acc = account_dir()
        d = hashlib.md5(a.chat.encode()).hexdigest()
        cut = time.time() - a.since * 60
        files = [f for f in glob.glob(os.path.join(acc, 'msg/attach', d, '*/Img/*.dat'))
                 if os.path.getmtime(f) >= cut and (a.thumb or not f.endswith('_t.dat'))]
        # 原图还没下载时只有缩略图，那就用缩略图
        names = {os.path.basename(f)[:-4] for f in files}
        for t in glob.glob(os.path.join(acc, 'msg/attach', d, '*/Img/*_t.dat')):
            if os.path.getmtime(t) >= cut and os.path.basename(t)[:-6] not in names and t not in files:
                files.append(t)
        files.sort(key=os.path.getmtime)
    else:
        ap.error('要给会话 username 或 --file')

    out = []
    for f in files:
        try:
            raw = dec(open(f, 'rb').read(), key, xor)
            jpg = to_jpg(raw, os.path.join(a.out, os.path.basename(f)[:-4]))
            out.append({'src': f, 'jpg': jpg,
                        'mtime': time.strftime('%H:%M:%S', time.localtime(os.path.getmtime(f)))})
        except Exception as e:
            out.append({'src': f, 'error': '%s: %s' % (type(e).__name__, e)})
    print(json.dumps({'ok': True, 'images': out}, ensure_ascii=False))


if __name__ == '__main__':
    main()
