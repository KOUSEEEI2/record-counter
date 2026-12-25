#!/usr/bin/env python3
"""ジャケット画像を回転させて液晶に映す
  output = spi   1.54型 240x240（ST7789）
  output = hdmi  HDMI でつなぐ液晶（4型 720x720 など。デスクトップなしの画面に直接描く）
ペッパーズゴースト（液晶を上向きに寝かせ、45度の透明板に映して宙に浮かせる）用。

counter.py が自動で使います（config.ini の [display] enabled = yes のとき）。
  再生を検出     → 黒いレコードが回り始める（まだ何の盤か分からない）
  盤が分かった   → そのジャケットが宙に浮いてくるくる回る（下に 面 と 何回目か）
                  style = picture / label にすると、ジャケットの柄のレコード盤が回る
  面が終わって+1 → 止まって「+1」と通算回数を数秒表示
  しばらく無音   → 最後の盤を止めて暗く表示し、sleep_minutes 後に消す

ジャケット画像:
  1. covers/manual/ に「アルバム名.jpg」（または「アーティスト - アルバム名.jpg」）を
     置けば、それを優先して使う（自分で撮った写真など）。png も可。
  2. なければ MusicBrainz + Cover Art Archive（無料・登録不要）から自動で取ってきて
     covers/ に保存する。見つからない盤は数日おきに調べ直す。

単体で試す:
  python3 display.py test             液晶に色→回転の見本を出す（配線の確認）
  python3 display.py test 画像.jpg    その画像を回して液晶に出す
  python3 display.py preview [画像.jpg] 出力.gif   液晶なしで見た目を GIF にする
"""
import configparser
import hashlib
import json
import math
import mmap
import os
import queue
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from io import BytesIO

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
COVERS = os.path.join(HERE, "covers")
SIZE = 240
RETRY_DAYS = 3

DEFAULTS = {
    "enabled": "no",
    "output": "spi",          # spi = 1.54型 ST7789 / hdmi = HDMI の液晶（4型 720x720 など）
    "fb": "/dev/fb0",         # hdmi のときの描き先
    "style": "float",         # float = ジャケットが宙でくるくる回る / picture = ジャケット柄のレコード盤 / label = 盤のラベルに
    "rpm": "33.3",            # picture / label のときの回転数
    "float_seconds": "6",     # float のとき1回転にかける秒数
    "mirror": "lr",           # ペッパーズゴーストは鏡に映すので左右反転（lr）。上下が逆なら ud、両方なら both、普通の液晶なら none
    "fps": "12",
    "sleep_minutes": "10",
    "spi_bus": "0", "spi_device": "0", "spi_hz": "40000000", "spi_mode": "0",
    "dc_pin": "24", "rst_pin": "25",
    "rotate": "0",            # 0/1/2/3 = 0/90/180/270度（ケースへの付け方で）
    "invert": "yes",          # 色が反転して見えたら no
}


def log(*a):
    print(time.strftime("%H:%M:%S"), "[液晶]", *a, flush=True)


def _font(px, bold=True):
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, px)
    try:
        return ImageFont.load_default(px)
    except TypeError:
        return ImageFont.load_default()


# ---------------------------------------------------------------- 絵を作る
def _circle_mask(r, size=SIZE, blur=0.8):
    m = Image.new("L", (size * 4, size * 4), 0)
    c = size * 2
    ImageDraw.Draw(m).ellipse((c - r * 4, c - r * 4, c + r * 4, c + r * 4), fill=255)
    m = m.resize((size, size), Image.LANCZOS)
    return m.filter(ImageFilter.GaussianBlur(blur)) if blur else m


def _px(v, size):
    """240 の画面で決めた長さを、今の画面の大きさに直す"""
    return round(v * size / SIZE)


def _square(img, px):
    """真ん中を正方形に切り抜いて px にする"""
    img = img.convert("RGB")
    w, h = img.size
    s = min(w, h)
    img = img.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
    return img.resize((px, px), Image.LANCZOS)


def _grooves(draw, c, r0, r1, alpha, step=3):
    for r in range(r0, r1, step):
        draw.ellipse((c - r, c - r, c + r, c + r), outline=(0, 0, 0, alpha), width=1)


def make_disc(cover, style="picture", size=SIZE):
    """回す前の円盤（RGBA）。cover=None なら真っ黒なレコード"""
    c, R = size / 2, size / 2 - 1
    disc = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    if cover is not None and style == "picture":
        face = _square(cover, size).convert("RGBA")
        disc.paste(face, (0, 0), _circle_mask(R, size))
        ov = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        _grooves(d, c, _px(78, size), int(R) - 3, 34, step=_px(3, size))                 # 溝のすじ
        d.ellipse((c - R, c - R, c + R, c + R), outline=(10, 10, 10, 255), width=_px(3, size))   # 縁
        r = _px(76, size)
        d.ellipse((c - r, c - r, c + r, c + r), outline=(0, 0, 0, 60), width=_px(2, size))  # 曲間
        disc = Image.alpha_composite(disc, ov)
    else:
        vinyl = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(vinyl)
        d.ellipse((c - R, c - R, c + R, c + R), fill=(18, 18, 20, 255))
        step = _px(3, size)
        for r in range(_px(64, size), int(R) - 3, step):
            g = 30 if (r // step) % 2 else 24
            d.ellipse((c - r, c - r, c + r, c + r), outline=(g, g, g + 2, 255), width=1)
        disc.paste(vinyl, (0, 0), _circle_mask(R, size))
        lr = _px(62, size)
        if cover is not None:                              # ラベルにジャケット
            lab = _square(cover, lr * 2).convert("RGBA")
        else:                                              # まだ何の盤か分からない
            lab = Image.new("RGBA", (lr * 2, lr * 2), (232, 220, 196, 255))
            ld = ImageDraw.Draw(lab)
            e = _px(14, size)
            ld.ellipse((e, e, lr * 2 - e, lr * 2 - e), outline=(170, 70, 50, 255), width=_px(2, size))
            f = _font(_px(30, size))
            ld.text((lr, lr - _px(22, size)), "?", font=f, fill=(150, 60, 40, 255), anchor="mm")
        m = _circle_mask(lr, lr * 2, 0.6)
        disc.paste(lab, (int(c - lr), int(c - lr)), m)
    d = ImageDraw.Draw(disc)
    r = _px(9, size)
    d.ellipse((c - r, c - r, c + r, c + r), outline=(0, 0, 0, 90), width=_px(2, size))   # センター穴のまわり
    r = _px(4, size)
    d.ellipse((c - r, c - r, c + r, c + r), fill=(8, 8, 8, 255))           # センター穴
    return disc


def _gloss(size=SIZE):
    """回らない光の反射（これがあると回っているのがよく分かる）"""
    g = Image.new("L", (size, size), 0)
    e = _px(4, size)
    d = ImageDraw.Draw(g)
    d.pieslice((e, e, size - e, size - e), 200, 235, fill=70)
    d.pieslice((e, e, size - e, size - e), 20, 55, fill=45)
    g = g.filter(ImageFilter.GaussianBlur(_px(10, size)))
    hole = _circle_mask(_px(14, size), size, blur=_px(4, size))
    g = Image.composite(Image.new("L", g.size, 0), g, hole)
    ov = Image.new("RGBA", (size, size), (255, 255, 255, 0))
    ov.putalpha(Image.composite(g, Image.new("L", g.size, 0), _circle_mask(size / 2 - _px(3, size), size)))
    return ov


GLOSS = {}


def _badge(img, text):
    """下にくっきり読める小さな札（例: A  12）"""
    size = img.width
    d = ImageDraw.Draw(img)
    f = _font(_px(17, size))
    w = d.textlength(text, font=f)
    pad, h = _px(10, size), _px(24, size)
    x0, y0 = (size - w) / 2 - pad, size - _px(30, size)
    d.rounded_rectangle((x0, y0, x0 + w + 2 * pad, y0 + h), h // 2, fill=(16, 14, 12, 215))
    d.text((size / 2, y0 + h // 2), text, font=f, fill=(246, 232, 200), anchor="mm")


class Frames:
    """n 枚の絵。大きい画面では作るのに時間がかかるので、使うときに1枚ずつ作る"""

    def __init__(self, n, make):
        self.n, self.make = n, make

    def __len__(self):
        return self.n

    def __getitem__(self, i):
        if not 0 <= i < self.n:
            raise IndexError(i)
        return self.make(i)


def frames(disc, n, badge=None, dim=1.0):
    """1回転を n 枚の絵にする（時計回り）"""
    size = disc.width
    if size not in GLOSS:
        GLOSS[size] = _gloss(size)

    def make(i):
        img = Image.new("RGBA", (size, size), (0, 0, 0, 255))
        rot = disc.rotate(-360.0 * i / n, resample=Image.BICUBIC)
        img = Image.alpha_composite(img, rot)
        img = Image.alpha_composite(img, GLOSS[size])
        img = img.convert("RGB")
        if dim < 1:
            img = Image.eval(img, lambda v: int(v * dim))
        if badge:
            _badge(img, badge)
        return img
    return Frames(n, make)


def _perspective(src_pts, dst_pts):
    """dst の点 → src の点 に写す PIL 用の係数"""
    A, B = [], []
    for (x, y), (u, v) in zip(dst_pts, src_pts):
        A.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); B.append(u)
        A.append([0, 0, 0, x, y, 1, -v * x, -v * y]); B.append(v)
    return np.linalg.solve(np.array(A, float), np.array(B, float)).tolist()


FLOAT_PX = 150          # 宙に浮くジャケットの大きさ（240 のうち）
FLOAT_CY = 102          # その中心の高さ
FLOAT_PX_BIG, FLOAT_CY_BIG = 168, 104   # 大きい画面では、ジャケットをもう少し大きく（240 に直した値）


def float_frames(cover, n, badge=None, dim=1.0, size=SIZE):
    """ジャケットが縦の軸でくるっと回る（裏側は暗く左右反転）。下にうっすら映り込み"""
    px, cy0 = (FLOAT_PX, FLOAT_CY) if size == SIZE else (FLOAT_PX_BIG, FLOAT_CY_BIG)
    s = _px(px, size)
    if cover is None:
        cover = Image.new("RGB", (s, s), (24, 24, 26))
        d = ImageDraw.Draw(cover)
        e = _px(3, size)
        d.rectangle((e, e, s - 1 - e, s - 1 - e), outline=(120, 110, 95), width=_px(2, size))
        d.text((s / 2, s / 2), "?", font=_font(_px(64, size)), fill=(200, 180, 140), anchor="mm")
    face = _square(cover, s).convert("RGBA")
    ImageDraw.Draw(face).rectangle((0, 0, s - 1, s - 1), outline=(255, 255, 255, 70), width=_px(1, size))
    back = Image.eval(face.transpose(Image.FLIP_LEFT_RIGHT).convert("RGB"), lambda v: int(v * 0.35)).convert("RGBA")
    cx, cy, f = size / 2, cy0 * size / SIZE, 3.2 * s          # f: 遠近感（大きいほど控えめ）

    def make(i):
        a = 2 * math.pi * i / n
        ca, sa = math.cos(a), math.sin(a)
        src = back if ca < 0 else face
        pts = []
        for x in (-s / 2, s / 2):                     # 左端・右端を回して、遠い方を小さく
            X, Z = x * ca, x * sa
            k = f / (f + Z)
            pts.append((cx + X * k, s / 2 * k))
        (xl, hl), (xr, hr) = pts
        if ca < 0:
            (xl, hl), (xr, hr) = (xr, hr), (xl, hl)
        img = Image.new("RGBA", (size, size), (0, 0, 0, 255))
        if abs(xr - xl) > 1.5:
            dst = [(xl, cy - hl), (xr, cy - hr), (xr, cy + hr), (xl, cy + hl)]
            co = _perspective([(0, 0), (s, 0), (s, s), (0, s)], dst)
            layer = src.transform((size, size), Image.PERSPECTIVE, co, Image.BICUBIC)
            # 下の映り込み（上下反転してだんだん消える）
            refl = layer.transpose(Image.FLIP_TOP_BOTTOM)
            off = int(2 * cy + max(hl, hr)) - size + _px(6, size)
            refl = refl.transform((size, size), Image.AFFINE, (1, 0, 0, 0, 1, -off), Image.BICUBIC)
            top = int(cy + max(hl, hr)) + _px(6, size)
            fade = Image.new("L", (size, size), 0)
            fd = ImageDraw.Draw(fade)
            for y in range(top, min(size, top + _px(24, size))):
                fd.line((0, y, size, y), fill=int(50 * (1 - (y - top) / _px(24, size))))
            refl.putalpha(Image.fromarray((np.asarray(refl.getchannel("A"), np.uint16)
                                           * np.asarray(fade, np.uint16) // 255).astype(np.uint8)))
            img = Image.alpha_composite(img, refl)
            img = Image.alpha_composite(img, layer)
        img = img.convert("RGB")
        if dim < 1:
            img = Image.eval(img, lambda v: int(v * dim))
        if badge:
            _badge(img, badge)
        return img
    return Frames(n, make)


class Look:
    """設定（style・回転の速さ）に合わせて絵を作る係"""

    def __init__(self, o, size=SIZE):
        self.size = size
        self.style = o["style"]
        fps = max(2.0, float(o["fps"]))
        if self.style == "float":
            self.n = max(12, round(float(o["float_seconds"]) * fps))
        else:
            self.n = max(6, round(60.0 / float(o["rpm"]) * fps))   # 1回転の枚数

    def spin(self, cover, badge=None):
        if self.style == "float":
            return float_frames(cover, self.n, badge, size=self.size)
        return frames(make_disc(cover, self.style, self.size), self.n, badge)

    def still(self, cover, badge=None, dim=1.0):
        if self.style == "float":
            return float_frames(cover, 1, badge, dim, self.size)[0]
        return frames(make_disc(cover, self.style, self.size), 1, badge, dim)[0]

    def listening(self):
        return frames(make_disc(None, size=self.size), max(6, round(self.n if self.style != "float" else self.n * 0.3)))

    def counted(self, cover, n, label):
        return counted_frame(self.still(cover, dim=0.35), n, label)


def counted_frame(img, n, label):
    img = img.copy()
    size = img.width
    d = ImageDraw.Draw(img)
    d.text((size / 2, size / 2 - _px(22, size)), "+1", font=_font(_px(78, size)), fill=(255, 214, 120), anchor="mm")
    d.text((size / 2, size / 2 + _px(42, size)), f"{label}  #{n}", font=_font(_px(26, size)), fill=(246, 232, 200), anchor="mm")
    return img


def orient(img, mirror):
    """ペッパーズゴーストは鏡像になるので、液晶に送る前に反転しておく"""
    if mirror in ("lr", "both"):
        img = img.transpose(Image.FLIP_LEFT_RIGHT)
    if mirror in ("ud", "both"):
        img = img.transpose(Image.FLIP_TOP_BOTTOM)
    return img


def rgb565(img):
    a = np.asarray(img.convert("RGB"), dtype=np.uint16)
    v = ((a[..., 0] >> 3) << 11) | ((a[..., 1] >> 2) << 5) | (a[..., 2] >> 3)
    return v.astype(">u2").tobytes()


# ---------------------------------------------------------------- 液晶
class ST7789:
    """1.54型 240x240 の ST7789 を spidev で直接動かす（速いので回転が滑らか）"""
    size = SIZE

    def __init__(self, o):
        import spidev
        from gpiozero import DigitalOutputDevice
        self.spi = spidev.SpiDev()
        self.spi.open(int(o["spi_bus"]), int(o["spi_device"]))
        self.spi.max_speed_hz = int(o["spi_hz"])
        self.spi.mode = int(o["spi_mode"])
        self.dc = DigitalOutputDevice(int(o["dc_pin"]))
        rst = int(o["rst_pin"])
        self.rst = DigitalOutputDevice(rst, initial_value=True) if rst >= 0 else None
        rot = int(o["rotate"]) % 4
        self.xoff, self.yoff = [(0, 0), (0, 0), (0, 80), (80, 0)][rot]
        if self.rst:
            self.rst.off(); time.sleep(0.05); self.rst.on(); time.sleep(0.15)
        self.cmd(0x01); time.sleep(0.15)                 # ソフトリセット
        self.cmd(0x11); time.sleep(0.12)                 # スリープ解除
        self.cmd(0x3A, 0x55)                              # 16bit カラー
        self.cmd(0x36, [0x00, 0x60, 0xC0, 0xA0][rot])     # 向き
        self.cmd(0x21 if o["invert"].lower() in ("yes", "1", "true", "on") else 0x20)
        self.cmd(0x13)
        self.cmd(0x29); time.sleep(0.05)                 # 表示オン

    def cmd(self, c, *data):
        self.dc.off()
        self.spi.writebytes([c])
        if data:
            self.dc.on()
            self.spi.writebytes(list(data))

    def show(self, buf):
        x0, y0 = self.xoff, self.yoff
        x1, y1 = x0 + SIZE - 1, y0 + SIZE - 1
        self.cmd(0x2A, x0 >> 8, x0 & 255, x1 >> 8, x1 & 255)
        self.cmd(0x2B, y0 >> 8, y0 & 255, y1 >> 8, y1 & 255)
        self.cmd(0x2C)
        self.dc.on()
        self.spi.writebytes2(buf)

    encode = staticmethod(rgb565)


class Framebuffer:
    """HDMI の液晶。Linux のフレームバッファ（/dev/fb0）に直接描く。
    画面の大きさと色の並びは Pi に聞くので、720x720 以外の液晶でも真ん中に正方形で映る"""

    def __init__(self, o):
        import fcntl
        self.rot = int(o["rotate"]) % 4
        self.f = open(o["fb"], "r+b", buffering=0)
        var = bytearray(160)                              # struct fb_var_screeninfo
        fcntl.ioctl(self.f, 0x4600, var)
        fix = bytearray(80)                               # struct fb_fix_screeninfo
        fcntl.ioctl(self.f, 0x4602, fix)
        v = struct.unpack_from("=20I", var)
        # line_length の位置は、前にある unsigned long の大きさ（32/64bit OS）で変わる
        line = struct.unpack_from("=I", fix, 16 + struct.calcsize("L") + 4 * 4 + 2 * 3 + 2)[0]
        self._setup(v[0], v[1], v[4], v[5], v[6], [(v[8], v[9]), (v[11], v[12]), (v[14], v[15])], line)

    def _setup(self, w, h, xoff, yoff, bpp, rgb, line):
        if bpp not in (16, 32):
            raise RuntimeError(f"この画面の色数（{bpp}bit）には対応していません")
        self.w, self.h, self.bpp, self.rgb, self.line = w, h, bpp, rgb, line
        self.size = min(w, h)
        self.x0 = (xoff + (w - self.size) // 2) * bpp // 8
        self.y0 = yoff + (h - self.size) // 2
        self.mm = mmap.mmap(self.f.fileno(), line * (yoff + h))
        fb = np.frombuffer(self.mm, np.uint8).reshape(yoff + h, line)
        self.view = fb[self.y0:self.y0 + self.size, self.x0:self.x0 + self.size * bpp // 8]
        fb[yoff:, xoff * bpp // 8:(xoff + w) * bpp // 8] = 0      # 起動時の文字などを消す

    def encode(self, img):
        a = np.asarray(img.convert("RGB"))
        if self.rot:
            a = np.rot90(a, -self.rot)
        t = np.uint16 if self.bpp == 16 else np.uint32
        out = np.zeros(a.shape[:2], t)
        for ch, (off, bits) in enumerate(self.rgb):
            out |= (a[..., ch] >> (8 - bits)).astype(t) << t(off)
        return out.view(np.uint8).reshape(self.size, -1)

    def show(self, buf):
        self.view[:] = buf


def open_lcd(o):
    kind = o["output"].lower()
    if kind == "hdmi":
        return Framebuffer(o)
    if kind != "spi":
        raise RuntimeError(f"[display] output は spi か hdmi です: {kind}")
    return ST7789(o)


class GifSink:
    """液晶の代わりに GIF に書き出す（見た目の確認用）"""

    def __init__(self, size=SIZE):
        self.size = size
        self.imgs = []

    def show_img(self, img):
        self.imgs.append(img.copy())

    def save(self, path, fps):
        self.imgs[0].save(path, save_all=True, append_images=self.imgs[1:],
                          duration=int(1000 / fps), loop=0, optimize=True)


# ---------------------------------------------------------------- ジャケット画像
def _norm(s):
    s = (s or "").lower().replace("’", "'").replace("‘", "'")
    return re.sub(r"[\s\\/:*?\"<>|]+", " ", s).strip()


class Covers:
    def __init__(self, contact="", big=False):
        self.big = big                                    # 大きい画面では 500px の画像を使う
        self.ua = "RecordPlayCounter/1.2" + (f" ( {contact} )" if contact else "")
        os.makedirs(os.path.join(COVERS, "manual"), exist_ok=True)

    def manual(self, title, artist):
        want = {_norm(title), _norm(f"{artist} - {title}")}
        d = os.path.join(COVERS, "manual")
        for f in sorted(os.listdir(d)):
            base, ext = os.path.splitext(f)
            if ext.lower() in (".jpg", ".jpeg", ".png", ".webp") and _norm(base) in want:
                return os.path.join(d, f)
        return None

    def _key(self, rid, title, artist):
        h = hashlib.sha1(f"{title}|{artist}".encode()).hexdigest()[:8]
        return os.path.join(COVERS, f"{rid}-{h}")

    def cached(self, rid, title, artist):
        """→ (画像のパス or None, もう調べる必要がないか)"""
        p = self.manual(title, artist)
        if p:
            return p, True
        k = self._key(rid, title, artist)
        if self.big and os.path.exists(k + "-500.jpg"):
            return k + "-500.jpg", True
        small = k + ".jpg" if os.path.exists(k + ".jpg") else None
        if small and not self.big:
            return small, True
        if (title or "").startswith("未登録") or not title:
            return None, True
        if os.path.exists(k + ".none") and time.time() - os.path.getmtime(k + ".none") < RETRY_DAYS * 86400:
            return small, True
        return small, False                               # 大きい画像が来るまで小さいので映す

    def _get(self, url, accept="application/json"):
        req = urllib.request.Request(url, headers={"User-Agent": self.ua, "Accept": accept})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read()

    def fetch(self, rid, title, artist):
        """MusicBrainz でアルバムを探し、Cover Art Archive の表ジャケットを保存"""
        k = self._key(rid, title, artist)
        path = k + ("-500.jpg" if self.big else ".jpg")
        t, a = title.replace('"', ""), (artist or "").replace('"', "")
        q = f'releasegroup:"{t}"' + (f' AND artist:"{a}"' if a else "")
        try:
            data = json.loads(self._get("https://musicbrainz.org/ws/2/release-group?fmt=json&limit=10&query="
                                        + urllib.parse.quote(q)))
            groups = [g for g in data.get("release-groups") or [] if g.get("score", 0) >= 80]
            groups.sort(key=lambda g: (g.get("primary-type") != "Album", bool(g.get("secondary-types")),
                                       -g.get("score", 0)))
            for g in groups[:4]:
                time.sleep(1.1)                           # MusicBrainz は1秒に1回まで
                try:
                    img = self._get(f"https://coverartarchive.org/release-group/{g['id']}/front-{500 if self.big else 250}",
                                    accept="image/*")
                except urllib.error.HTTPError as e:
                    if e.code == 404:
                        continue
                    raise
                Image.open(BytesIO(img)).convert("RGB").save(path, quality=92)
                log(f"ジャケットを取得: {artist} / {title}")
                return path
            open(k + ".none", "w").close()
            log(f"ジャケットが見つかりません: {artist} / {title}（covers/manual/ に置けば使います）")
        except Exception as e:
            log("ジャケットを取れませんでした（あとでやり直します）:", e)
        return None


# ---------------------------------------------------------------- 表示の本体
class Display:
    def __init__(self, o, contact="", sink=None):
        self.o = o
        self.fps = max(2.0, float(o["fps"]))
        self.mirror = o["mirror"].lower()
        self.sleep_s = float(o["sleep_minutes"]) * 60
        self.sink = sink if sink is not None else open_lcd(o)
        self.size = self.sink.size
        self.look = Look(o, self.size)
        self.covers = Covers(contact, big=self.size > SIZE)
        self.lock = threading.Lock()
        self.state = ("blank",)
        self.ver = 0
        self.cover_cache = {}
        self.jobs = queue.Queue()
        threading.Thread(target=self._cover_worker, daemon=True).start()
        threading.Thread(target=self._loop, daemon=True).start()

    # counter.py から呼ぶ
    def listening(self):
        self._set(("listening",))

    def playing(self, rid, title, artist, label, n):
        self._set(("playing", rid, title, artist, label, n))

    def counted(self, rid, title, artist, label, n):
        self._set(("counted", rid, title, artist, label, n, time.time()))

    def idle(self):
        with self.lock:
            st = self.state
        if st[0] in ("playing", "counted"):
            self._set(("idle",) + st[1:6] + (time.time(),))
        else:
            self._set(("blank",))

    # 中身
    def _set(self, st):
        with self.lock:
            self.state = st
            self.ver += 1
        if st[0] in ("playing", "counted"):
            rid, title, artist = st[1:4]
            path, done = self.covers.cached(rid, title, artist)
            if not done:
                self.jobs.put((rid, title, artist))

    def _cover_worker(self):
        while True:
            rid, title, artist = self.jobs.get()
            if self.covers.cached(rid, title, artist)[1]:
                continue
            if self.covers.fetch(rid, title, artist):
                with self.lock:
                    self.ver += 1                         # 画像が来たので絵を作り直す

    def _cover(self, rid, title, artist):
        path = self.covers.cached(rid, title, artist)[0]
        if path and path not in self.cover_cache:
            try:
                img = Image.open(path)
                img.load()
            except Exception as e:
                log("画像を開けません:", path, e)
                img = None
            if len(self.cover_cache) > 8:
                self.cover_cache.clear()
            self.cover_cache[path] = img
        return self.cover_cache.get(path)

    def _build(self, st):
        """状態 → (表示する絵のリスト, 回すか)"""
        kind = st[0]
        if kind == "blank":
            return [Image.new("RGB", (self.size, self.size))], False
        if kind == "listening":
            return self.look.listening(), True
        cover = self._cover(*st[1:4])
        label, n = st[4], st[5]
        if kind == "playing":
            return self.look.spin(cover, badge=f"{label}   #{n}"), True
        if kind == "counted":
            return [self.look.counted(cover, n, label)], False
        return [self.look.still(cover, badge=f"{label}   #{n}", dim=0.45)], False      # idle

    def _show(self, imgs, bufs, i):
        if isinstance(self.sink, GifSink):
            self.sink.show_img(imgs[i])
            return
        if bufs[i] is None:                               # 大きい画面は1周目に作りながら映し、2周目からは使い回す
            bufs[i] = self.sink.encode(orient(imgs[i], self.mirror))
        self.sink.show(bufs[i])

    def _loop(self):
        ver, imgs, bufs, spin, i = -1, [], [], False, 0
        shown_static = None
        while True:
            with self.lock:
                st, v = self.state, self.ver
            # 時間で切り替わるもの
            if st[0] == "counted" and time.time() - st[6] > 8:
                self._set(("idle",) + st[1:6] + (time.time(),))
                continue
            if st[0] == "idle" and time.time() - st[6] > self.sleep_s:
                self._set(("blank",))
                continue
            if v != ver:
                ver = v
                try:
                    imgs, spin = self._build(st)
                except Exception as e:
                    log("絵を作れませんでした:", e)
                    imgs, spin = [Image.new("RGB", (self.size, self.size))], False
                if self.size > SIZE or isinstance(self.sink, GifSink):
                    bufs = [None] * len(imgs)
                else:
                    bufs = [self.sink.encode(orient(x, self.mirror)) for x in imgs]
                i, shown_static, t_turn = 0, None, time.time()
            t0 = time.time()
            if spin:
                if self.size > SIZE:                      # 絵づくりが間に合わないときはコマを飛ばし、回る速さを保つ
                    i = int((t0 - t_turn) * self.fps)
                try:
                    self._show(imgs, bufs, i % len(imgs))
                except Exception as e:
                    log("液晶に送れません:", e)
                    time.sleep(2)
                i += 1
                time.sleep(max(0.0, 1.0 / self.fps - (time.time() - t0)))
            else:
                if shown_static != ver:
                    try:
                        self._show(imgs, bufs, 0)
                    except Exception as e:
                        log("液晶に送れません:", e)
                    shown_static = ver
                time.sleep(0.2)


class _Off:
    """液晶を使わないとき（何もしない）"""

    def __getattr__(self, name):
        return lambda *a, **k: None


def options(cfg):
    o = dict(DEFAULTS)
    if cfg is not None and cfg.has_section("display"):
        o.update({k: v.strip() for k, v in cfg["display"].items()})
    return o


def start(cfg):
    """counter.py から呼ぶ。使わない設定・失敗したときは何もしない物を返す"""
    o = options(cfg)
    if o["enabled"].lower() not in ("yes", "1", "true", "on"):
        return _Off()
    try:
        contact = cfg["musicbrainz"]["contact"].strip() if cfg.has_section("musicbrainz") else ""
        d = Display(o, contact)
        log("液晶を使います")
        return d
    except Exception as e:
        log("液晶を使えません（カウントはそのまま続けます）:", e)
        return _Off()


# ---------------------------------------------------------------- 単体で試す
def _sample_cover():
    """見本のジャケット（架空の絵）"""
    img = Image.new("RGB", (300, 300), (226, 98, 52))
    d = ImageDraw.Draw(img)
    for i, col in enumerate([(246, 196, 70), (40, 120, 130), (24, 40, 64)]):
        d.rectangle((0, 120 + i * 60, 300, 180 + i * 60), fill=col)
    d.ellipse((60, 20, 240, 200), fill=(250, 236, 200))
    d.ellipse((105, 65, 195, 155), fill=(226, 98, 52))
    d.text((150, 270), "SPIN LOG", font=_font(30), fill=(250, 236, 200), anchor="mm")
    return img


def _cli():
    cfg = configparser.ConfigParser()
    cfg.read(os.path.join(HERE, "config.ini"), encoding="utf-8")
    o = options(cfg)
    args = sys.argv[1:]
    if not args or args[0] not in ("test", "preview"):
        print(__doc__)
        return
    cover = Image.open(args[1]) if len(args) > (2 if args[0] == "preview" else 1) else _sample_cover()
    fps = float(o["fps"])
    if args[0] == "preview":
        out = args[-1]
        look = Look(o, 720 if o["output"].lower() == "hdmi" else SIZE)
        imgs = list(look.listening()) * 2 + list(look.spin(cover, badge="A   #12")) * 2
        imgs += [look.counted(cover, 13, "A")] * int(fps * 2)
        sink = GifSink(look.size)
        for im in imgs:
            sink.show_img(im)
        sink.save(out, fps)
        print(f"{out} に書き出しました（{len(imgs)}枚）")
        return
    lcd = open_lcd(o)
    if isinstance(lcd, Framebuffer):
        print(f"画面: {lcd.w}x{lcd.h} {lcd.bpp}bit（4型なら 720x720 と出れば OK）")
    print("赤 → 緑 → 青 の順に全面が光れば配線OK（色が違えば invert / 順番が違えば…下の注意）")
    for col in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
        lcd.show(lcd.encode(Image.new("RGB", (lcd.size, lcd.size), col)))
        time.sleep(1)
    print("回転の見本を出します（Ctrl+C で終了）")
    print("絵を作っています…（大きい画面では少しかかります）")
    bufs = [lcd.encode(orient(x, o["mirror"].lower())) for x in Look(o, lcd.size).spin(cover, badge="A   #12")]
    n = len(bufs)
    i, t = 0, time.time()
    try:
        while True:
            t0 = time.time()
            lcd.show(bufs[i % n])
            i += 1
            if i % (n * 5) == 0:
                print(f"{i / (time.time() - t):.1f} コマ/秒")
            time.sleep(max(0.0, 1.0 / fps - (time.time() - t0)))
    except KeyboardInterrupt:
        lcd.show(lcd.encode(Image.new("RGB", (lcd.size, lcd.size))))


if __name__ == "__main__":
    _cli()
