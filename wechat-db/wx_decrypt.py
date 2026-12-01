#!/usr/bin/env python3
"""wx_decrypt.py — 用 Murmur 提取的密钥独立解密微信 4.x 本地数据库。
只依赖 macOS 自带的 CommonCrypto（ctypes），不依赖 Murmur。

用法：
  python3 wx_decrypt.py <db_storage_root> <output_dir> [db1 db2 ...]
  不指定 db 则解密全部。

密钥来源：wechat.config.json 的 dbKeysFile（默认 ~/.murmur/decrypted_keys.json）
"""
import ctypes, ctypes.util, hashlib, hmac, json, os, struct, sys

PAGE = 4096
KEY_SZ = 32
SALT_SZ = 16
IV_SZ = 16
HMAC_SZ = 64
RESERVE = 80  # IV(16) + HMAC(64)
HDR = b'SQLite format 3\x00'

cc = ctypes.CDLL(ctypes.util.find_library('System'))
kCCDecrypt, kCCAlgorithmAES, kCCSuccess = 1, 0, 0


def aes_cbc_decrypt(key, iv, data):
    out = ctypes.create_string_buffer(len(data))
    moved = ctypes.c_size_t(0)
    r = cc.CCCrypt(kCCDecrypt, kCCAlgorithmAES, 0, key, len(key), iv, data, len(data),
                   out, len(data), ctypes.byref(moved))
    if r != kCCSuccess:
        raise RuntimeError('CCCrypt failed %d' % r)
    return out.raw[:moved.value]


def decrypt_db(src, dst, key_hex):
    key = bytes.fromhex(key_hex)
    buf = open(src, 'rb').read()
    if buf[:16] == HDR:
        raise RuntimeError('source is already plaintext SQLite')
    salt = buf[:SALT_SZ]
    mac_salt = bytes(b ^ 0x3a for b in salt)
    mac_key = hashlib.pbkdf2_hmac('sha512', key, mac_salt, 2, KEY_SZ)
    n = len(buf) // PAGE
    out = bytearray()
    bad = 0
    for i in range(n):
        page = buf[i * PAGE:(i + 1) * PAGE]
        off = SALT_SZ if i == 0 else 0
        content = page[off:PAGE - RESERVE]
        iv = page[PAGE - RESERVE:PAGE - RESERVE + IV_SZ]
        tag = page[PAGE - HMAC_SZ:PAGE]
        h = hmac.new(mac_key, page[off:PAGE - HMAC_SZ] + struct.pack('<I', i + 1), hashlib.sha512).digest()
        if h != tag:
            bad += 1
            if i == 0:
                raise RuntimeError('HMAC mismatch on page 1: wrong key')
        plain = aes_cbc_decrypt(key, iv, content)
        if i == 0:
            out += HDR + plain + page[PAGE - RESERVE:]
        else:
            out += plain + page[PAGE - RESERVE:]
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    open(dst, 'wb').write(bytes(out))
    return n, bad


def main():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import wxconf
    keys_path = wxconf.path('dbKeysFile')
    keys_data = json.load(open(keys_path))
    keys = keys_data['keys_by_db']

    root = sys.argv[1] if len(sys.argv) > 1 else None
    outdir = sys.argv[2] if len(sys.argv) > 2 else None
    targets = sys.argv[3:] if len(sys.argv) > 3 else list(keys.keys())

    if not root:
        # Auto-detect
        base = wxconf.path('wechatDataDir')
        wxid = wxconf.get('wxid') or keys_data.get('wxid', '')
        root = os.path.join(base, wxid, 'db_storage')
    if not outdir:
        outdir = '/tmp/wx_decrypted'

    os.makedirs(outdir, exist_ok=True)
    ok, fail = 0, 0
    for rel in targets:
        src = os.path.join(root, rel)
        dst = os.path.join(outdir, os.path.basename(rel))
        try:
            n, bad = decrypt_db(src, dst, keys[rel])
            print(json.dumps({'db': rel, 'pages': n, 'hmac_fail': bad}))
            ok += 1
        except Exception as e:
            print(json.dumps({'db': rel, 'error': str(e)}), file=sys.stderr)
            fail += 1
    print(f'done: {ok} ok, {fail} fail', file=sys.stderr)


if __name__ == '__main__':
    main()
