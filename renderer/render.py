#!/usr/bin/env python3
"""
Sahte sohbet (chat) Shorts videosu üretici.

- Uzun arka plan videosundan istenen süre kadar parça keser (her seferinde bir önceki
  videoda kullanılmamış kısım).
- Üstüne telefon sohbet paneli basar: üstte küçük profil resmi + isim, ortada büyük
  profil resmi + isim, 3-5 sn sonra mesajlar tek tek gelir (yazıyor... animasyonu, kaydırma,
  bildirim sesi).
- Çıktı: 1080x1920, 30 fps, H.264 mp4.

Sadece Python standart kütüphanesi + Pillow + ffmpeg gerekir.
"""
import array
import glob
import json
import math
import os
import random
import re
import subprocess
import tempfile
import time
import uuid
import wave
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
SS = 4  # anti-alias için süper örnekleme katsayısı

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/config/channels.json"))

THEMES = {
    "dark": {
        "panel_bg": (16, 16, 20),
        "text": (255, 255, 255),
        "subtext": (160, 160, 170),
        "bubble_in": (44, 44, 50),
        "bubble_in_text": (255, 255, 255),
        "bubble_out": (70, 105, 245),
        "bubble_out_text": (255, 255, 255),
        "accent": (150, 110, 255),
        "icon": (255, 255, 255),
    },
    "light": {
        "panel_bg": (255, 255, 255),
        "text": (20, 20, 24),
        "subtext": (110, 110, 120),
        "bubble_in": (239, 239, 241),
        "bubble_in_text": (20, 20, 24),
        "bubble_out": (70, 105, 245),
        "bubble_out_text": (255, 255, 255),
        "accent": (150, 110, 255),
        "icon": (20, 20, 24),
    },
}

# --------------------------------------------------------------------------- fontlar
FONT_CANDIDATES = {
    "regular": [
        "NotoSans-Regular.ttf",
        "Poppins-Regular.ttf",
        "Inter-Regular.ttf",
        "DejaVuSans.ttf",
    ],
    "bold": [
        "NotoSans-Bold.ttf",
        "Poppins-Bold.ttf",
        "Inter-Bold.ttf",
        "DejaVuSans-Bold.ttf",
    ],
    "emoji": ["NotoColorEmoji.ttf"],
}


@lru_cache(maxsize=None)
def find_font(kind, override=None):
    if override and Path(override).exists():
        return override
    for name in FONT_CANDIDATES[kind]:
        hits = glob.glob(f"/usr/share/fonts/**/{name}", recursive=True)
        if hits:
            return hits[0]
    return None


@lru_cache(maxsize=256)
def get_font(path, size):
    return ImageFont.truetype(path, size)


EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿⭐⭕⬛⬜⤴⤵©®‼⁉™ℹ]"
)
SKIP_CHARS = {"️", "‍"}


def tokenize(text):
    out, buf = [], ""
    for ch in text:
        if ch in SKIP_CHARS or "\U0001F3FB" <= ch <= "\U0001F3FF":
            continue
        if EMOJI_RE.match(ch):
            if buf:
                out.append(("t", buf))
                buf = ""
            out.append(("e", ch))
        else:
            buf += ch
    if buf:
        out.append(("t", buf))
    return out


class Fonts:
    def __init__(self, regular=None, bold=None):
        self.regular = find_font("regular", regular)
        self.bold = find_font("bold", bold) or self.regular
        self.emoji = find_font("emoji")
        if not self.regular:
            raise RuntimeError("Hiç font bulunamadı (Noto Sans kurun veya channels.json'da font_regular verin)")
        self._emoji_cache = {}

    def path(self, bold):
        return self.bold if bold else self.regular

    def emoji_img(self, ch, size):
        key = (ch, size)
        if key in self._emoji_cache:
            return self._emoji_cache[key]
        img = None
        if self.emoji:
            try:
                ef = ImageFont.truetype(self.emoji, 109)
                tmp = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
                ImageDraw.Draw(tmp).text((10, 10), ch, font=ef, embedded_color=True)
                bbox = tmp.getbbox()
                if bbox:
                    tmp = tmp.crop(bbox)
                    s = size * 1.05 / max(tmp.size)
                    img = tmp.resize((max(1, int(tmp.width * s)), max(1, int(tmp.height * s))), Image.LANCZOS)
            except Exception:
                img = None
        self._emoji_cache[key] = img
        return img

    def width(self, text, size, bold=False):
        f = get_font(self.path(bold), size)
        total = 0.0
        for kind, s in tokenize(text):
            total += f.getlength(s) if kind == "t" else size * 1.15
        return total

    def draw(self, img, x, cy, text, size, fill, bold=False):
        """Metni (x, cy-ortalı) çizer; emojiyi renkli yapıştırır. Genişliği döndürür."""
        f = get_font(self.path(bold), size)
        d = ImageDraw.Draw(img)
        cx = x
        for kind, s in tokenize(text):
            if kind == "t":
                d.text((cx, cy), s, font=f, fill=fill, anchor="lm")
                cx += f.getlength(s)
            else:
                e = self.emoji_img(s, size)
                if e is not None:
                    img.alpha_composite(e, (int(cx), int(cy - e.height / 2)))
                cx += size * 1.15
        return cx - x

    def wrap(self, text, size, max_w, bold=False):
        lines = []
        for para in str(text).split("\n"):
            cur = ""
            for word in para.split(" "):
                trial = (cur + " " + word).strip()
                if self.width(trial, size, bold) <= max_w or not cur:
                    cur = trial
                else:
                    lines.append(cur)
                    cur = word
            lines.append(cur)
        return lines or [""]

    def truncate(self, text, size, max_w, bold=False):
        if self.width(text, size, bold) <= max_w:
            return text
        while text and self.width(text + "…", size, bold) > max_w:
            text = text[:-1]
        return text + "…"


# --------------------------------------------------------------------------- çizim yardımcıları
def rgba(c, a=255):
    return (c[0], c[1], c[2], a)


def aa_mask_round_rect(w, h, radius):
    big = Image.new("L", (w * SS, h * SS), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), radius * SS, fill=255)
    return big.resize((w, h), Image.LANCZOS)


def aa_mask_circle(d):
    big = Image.new("L", (d * SS, d * SS), 0)
    ImageDraw.Draw(big).ellipse((0, 0, d * SS - 1, d * SS - 1), fill=255)
    return big.resize((d, d), Image.LANCZOS)


def placeholder_avatar(d, rng):
    """Dosya yoksa varsayılan 'siluet' profil resmi."""
    hue = rng.random()
    import colorsys

    c1 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb(hue, 0.35, 0.95))
    c2 = tuple(int(v * 255) for v in colorsys.hsv_to_rgb(hue, 0.55, 0.65))
    big = d * SS
    grad = Image.new("RGB", (big, big))
    gd = ImageDraw.Draw(grad)
    for y in range(big):
        t = y / big
        gd.line([(0, y), (big, y)], fill=tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3)))
    sil = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sil)
    r = int(big * 0.17)
    sd.ellipse((big // 2 - r, int(big * 0.22), big // 2 + r, int(big * 0.22) + 2 * r), fill=(255, 255, 255, 215))
    sd.ellipse((int(big * 0.17), int(big * 0.58), int(big * 0.83), int(big * 1.25)), fill=(255, 255, 255, 215))
    grad = grad.convert("RGBA")
    grad.alpha_composite(sil)
    return grad.resize((d, d), Image.LANCZOS)


def circle_avatar(path, d, rng):
    if path:
        im = Image.open(path).convert("RGB")
        s = min(im.size)
        im = im.crop(((im.width - s) // 2, (im.height - s) // 2, (im.width + s) // 2, (im.height + s) // 2))
        im = im.resize((d, d), Image.LANCZOS).convert("RGBA")
    else:
        im = placeholder_avatar(d, rng)
    im.putalpha(aa_mask_circle(d))
    return im


def paste_clipped(dst, src, x, y):
    """alpha_composite ama hedef sınırlarının dışına taşmaya izin verir."""
    x, y = int(x), int(y)
    sx0, sy0 = max(0, -x), max(0, -y)
    sx1, sy1 = min(src.width, dst.width - x), min(src.height, dst.height - y)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    dst.alpha_composite(src.crop((sx0, sy0, sx1, sy1)), (x + sx0, y + sy0))


def scale_alpha(img, k):
    if k >= 0.999:
        return img
    out = img.copy()
    a = out.getchannel("A").point(lambda v: int(v * k))
    out.putalpha(a)
    return out


def ease_out(x):
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


# --------------------------------------------------------------------------- panel parçaları
def draw_header(PW, HH, theme, fonts, name, small_avatar):
    S = 3
    big = Image.new("RGBA", (PW * S, HH * S), rgba(theme["panel_bg"]))
    d = ImageDraw.Draw(big)
    ic = rgba(theme["icon"])
    cy = HH // 2
    # geri oku
    d.line([(58 * S, (cy - 17) * S), (40 * S, cy * S), (58 * S, (cy + 17) * S)], fill=ic, width=5 * S, joint="curve")
    # sağ ikonlar: telefon, kamera, bilgi
    xi = PW - 34 - 42
    d.ellipse((xi * S, (cy - 21) * S, (xi + 42) * S, (cy + 21) * S), outline=ic, width=4 * S)
    d.line([((xi + 21) * S, (cy - 3) * S), ((xi + 21) * S, (cy + 10) * S)], fill=ic, width=4 * S)
    d.ellipse(((xi + 19) * S, (cy - 11) * S, (xi + 23) * S, (cy - 7) * S), fill=ic)
    xc = xi - 78
    d.rounded_rectangle((xc * S, (cy - 15) * S, (xc + 32) * S, (cy + 15) * S), 7 * S, outline=ic, width=4 * S)
    d.polygon([((xc + 37) * S, (cy - 6) * S), ((xc + 50) * S, (cy - 13) * S), ((xc + 50) * S, (cy + 13) * S), ((xc + 37) * S, (cy + 6) * S)], fill=ic)
    xp = xc - 82
    cxp, cyp, r = xp + 40, cy - 14, 30
    d.arc(((cxp - r) * S, (cyp - r) * S, (cxp + r) * S, (cyp + r) * S), 90, 180, fill=ic, width=9 * S)
    for ang in (90, 180):
        px = cxp + r * math.cos(math.radians(ang))
        py = cyp + r * math.sin(math.radians(ang))
        d.ellipse(((px - 7) * S, (py - 7) * S, (px + 7) * S, (py + 7) * S), fill=ic)
    header = big.resize((PW, HH), Image.LANCZOS)
    # küçük profil resmi + isim
    av = 66
    header.alpha_composite(small_avatar.resize((av, av), Image.LANCZOS), (84, cy - av // 2))
    max_name_w = (xp - 20) - (84 + av + 18)
    nm = fonts.truncate(name, 33, max_name_w, bold=True)
    fonts.draw(header, 84 + av + 18, cy, nm, 33, rgba(theme["text"]), bold=True)
    return header


def draw_big_profile(PW, theme, fonts, name, avatar_path, rng, subtitle=""):
    block_h = 440
    img = Image.new("RGBA", (PW, block_h), (0, 0, 0, 0))
    D_out = 270
    ring_w, gap = 6, 8
    big = Image.new("RGBA", (D_out * SS, D_out * SS), (0, 0, 0, 0))
    ImageDraw.Draw(big).ellipse((0, 0, D_out * SS - 1, D_out * SS - 1), outline=rgba(theme["accent"]), width=ring_w * SS)
    ring = big.resize((D_out, D_out), Image.LANCZOS)
    d_av = D_out - 2 * (ring_w + gap)
    ring.alpha_composite(circle_avatar(avatar_path, d_av, rng), (ring_w + gap, ring_w + gap))
    img.alpha_composite(ring, ((PW - D_out) // 2, 36))
    nm = fonts.truncate(name, 46, PW - 80, bold=True)
    w = fonts.width(nm, 46, True)
    fonts.draw(img, (PW - w) / 2, 36 + D_out + 52, nm, 46, rgba(theme["text"]), bold=True)
    if subtitle:
        sw = fonts.width(subtitle, 28)
        fonts.draw(img, (PW - sw) / 2, 36 + D_out + 100, subtitle, 28, rgba(theme["subtext"]))
    return img


def draw_bubble_layer(PW, theme, fonts, side, text, size, small_avatar, pad_side=34):
    pad_x, pad_y, line_h = 28, 20, int(size * 1.32)
    avatar_d = 52
    left_reserve = (avatar_d + 14) if side == "them" else 0
    max_bw = int(PW * 0.64)
    lines = fonts.wrap(text, size, max_bw - 2 * pad_x)
    tw = max(fonts.width(l, size) for l in lines)
    bw = int(max(96, tw + 2 * pad_x))
    bh = len(lines) * line_h + 2 * pad_y
    radius = min(bh // 2, 36)
    fill = theme["bubble_in"] if side == "them" else theme["bubble_out"]
    tcol = theme["bubble_in_text"] if side == "them" else theme["bubble_out_text"]
    layer = Image.new("RGBA", (PW, bh), (0, 0, 0, 0))
    bx = pad_side + left_reserve if side == "them" else PW - pad_side - bw
    bubble = Image.new("RGBA", (bw, bh), rgba(fill))
    bubble.putalpha(aa_mask_round_rect(bw, bh, radius))
    layer.alpha_composite(bubble, (bx, 0))
    for i, line in enumerate(lines):
        fonts.draw(layer, bx + pad_x, pad_y + line_h * i + line_h // 2, line, size, rgba(tcol))
    if side == "them":
        layer.alpha_composite(small_avatar.resize((avatar_d, avatar_d), Image.LANCZOS), (pad_side, max(0, bh - avatar_d)))
    return layer


def draw_typing_layer(PW, theme, phase, side="them", pad_side=34):
    bw, bh = 128, 70
    layer = Image.new("RGBA", (PW, bh), (0, 0, 0, 0))
    bx = pad_side + 52 + 14
    b = Image.new("RGBA", (bw, bh), rgba(theme["bubble_in"]))
    b.putalpha(aa_mask_round_rect(bw, bh, bh // 2))
    layer.alpha_composite(b, (bx, 0))
    for k in range(3):
        a = 0.35 + 0.65 * max(0.0, math.sin(2 * math.pi * (phase - k * 0.18)))
        dot = Image.new("RGBA", (16 * SS, 16 * SS), (0, 0, 0, 0))
        ImageDraw.Draw(dot).ellipse((0, 0, 16 * SS - 1, 16 * SS - 1), fill=rgba(theme["subtext"], int(255 * a)))
        layer.alpha_composite(dot.resize((16, 16), Image.LANCZOS), (bx + 28 + k * 26 - 8 + 4, bh // 2 - 8))
    return layer


# --------------------------------------------------------------------------- zamanlama
def make_schedule(msgs, D, first_delay, typing, rng, tail=2.0, min_gap=1.3):
    n = len(msgs)
    weights = [1.0 + len(m["text"]) / 22.0 for m in msgs]
    while True:
        G = D - first_delay - tail
        if n == 1:
            gaps = []
            break
        wsum = sum(weights[: n - 1])
        gaps = [G * weights[i] / wsum for i in range(n - 1)]
        if min(gaps) >= min_gap or n <= 2:
            break
        n -= 1
    appear = [first_delay]
    for g in gaps:
        appear.append(appear[-1] + g)
    items = []
    for i in range(n):
        m = msgs[i]
        prev_gap = gaps[i - 1] if i > 0 else first_delay
        t_type = None
        if typing and m["side"] == "them":
            lead = min(1.0, prev_gap - 0.35)
            if lead >= 0.5:
                t_type = appear[i] - lead
        items.append({"side": m["side"], "text": m["text"], "t_appear": appear[i], "t_type": t_type})
    return items, len(msgs) - n


def norm_side(v):
    v = str(v or "").lower()
    return "me" if v in ("me", "out", "right", "ben", "sent") else "them"


# --------------------------------------------------------------------------- ses
def write_sfx(path, D, events, sr=44100):
    n = int((D + 0.5) * sr)
    buf = array.array("h", [0]) * n
    for t, side in events:
        f = 660 if side == "me" else 880
        start = int(t * sr)
        for i in range(int(0.16 * sr)):
            if start + i >= n:
                break
            tt = i / sr
            v = math.sin(2 * math.pi * f * tt) * 0.8 + math.sin(2 * math.pi * f * 2 * tt) * 0.2
            v *= math.exp(-tt * 28) * 0.30
            s = buf[start + i] + int(v * 32767)
            buf[start + i] = max(-32768, min(32767, s))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(buf.tobytes())


# --------------------------------------------------------------------------- seslendirme (TTS)
# Edge neural sesleri: ücretsiz, anahtarsız (edge-tts paketi). Listede olmayan kanal -> sessiz (sadece bildirim sesi).
VOICES = {
    "da": {"female": ["da-DK-ChristelNeural"], "male": ["da-DK-JeppeNeural"]},
    "no": {"female": ["nb-NO-PernilleNeural", "nb-NO-IselinNeural"], "male": ["nb-NO-FinnNeural"]},
    "is": {"female": ["is-IS-GudrunNeural"], "male": ["is-IS-GunnarNeural"]},
    "es": {"female": ["es-ES-ElviraNeural", "es-ES-XimenaNeural"], "male": ["es-ES-AlvaroNeural"]},
}


def clean_tts(text):
    out = []
    for kind, s in tokenize(str(text)):
        if kind == "t":
            out.append(s)
    t = re.sub(r"\s+", " ", "".join(out)).strip()
    return t or "."


def voice_spec(channel, gender, age, rng, avoid=None):
    table = VOICES.get(channel)
    if not table:
        return None
    g = gender if gender in ("female", "male") else rng.choice(["female", "male"])
    names = table[g]
    pool = [n for n in names if n != avoid] or names
    name = rng.choice(pool)
    rate, pitch = rng.uniform(-3, 5), rng.uniform(-3, 3)
    if age:
        if age < 25:
            rate += 6; pitch += 2
        elif age > 50:
            rate -= 4; pitch -= 3
    if avoid == name:  # aynı ses iki karakterde: ayır
        pitch += 6 if pitch < 0 else -6
        rate += 3
    return {"voice": name, "gender": g, "rate": f"{rate:+.0f}%", "pitch": f"{pitch:+.0f}Hz"}


def cast_voices(channel, gender, age, rng):
    them = voice_spec(channel, gender, age, rng)
    if them is None:
        return None
    me = voice_spec(channel, rng.choice(["female", "male"]), rng.randint(19, 38), rng, avoid=them["voice"])
    return {"them": them, "me": me}


def _fake_tts(text, path):
    sr = 22050
    dur = 0.065 * len(text) + 0.4
    n = int(dur * sr)
    buf = array.array("h", [0]) * n
    for i in range(n):
        env = 0.5 + 0.5 * math.sin(2 * math.pi * 3.2 * i / sr)
        buf[i] = int(9000 * env * math.sin(2 * math.pi * 180 * i / sr))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(buf.tobytes())


def synth(text, spec, path):
    if os.environ.get("TTS_PROVIDER") == "fake":
        _fake_tts(text, path)
        return
    import asyncio
    import edge_tts

    async def go():
        await edge_tts.Communicate(text, spec["voice"], rate=spec["rate"], pitch=spec["pitch"]).save(str(path))

    last = None
    for attempt in range(4):
        try:
            asyncio.run(go())
            if Path(path).exists() and Path(path).stat().st_size > 1000:
                return
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"TTS başarısız ({spec['voice']}): {last}")


def make_voiced_schedule(msgs, durs, first_delay, typing, rng, max_total, tail=1.6):
    items, t, prev_end = [], first_delay, None
    for i, m in enumerate(msgs):
        gap = None
        if i > 0:
            gap = rng.uniform(1.2, 1.7) if m["side"] == "them" else rng.uniform(0.55, 0.95)
            t = prev_end + gap
        end = t + 0.18 + durs[i]
        if i >= 2 and end + tail > max_total:
            break
        t_type = None
        if typing and m["side"] == "them" and gap is not None:
            lead = min(1.0, gap - 0.25)
            if lead >= 0.5:
                t_type = t - lead
        items.append({"side": m["side"], "text": m["text"], "t_appear": t, "t_type": t_type, "t_voice": t + 0.18, "dur": durs[i]})
        prev_end = end
    return items, len(msgs) - len(items), prev_end + tail


def build_audio(tmp, D, items, sfx_path, out_path):
    """Sesler + bildirim sesi: bildirim, konuşma üstünde otomatik kısılır (sidechain)."""
    ins = []
    fl = []
    vk = [it for it in items if it.get("voice_file")]
    for k, it in enumerate(vk):
        ins += ["-i", str(it["voice_file"])]
        ms = int(it["t_voice"] * 1000)
        fl.append(f"[{k}:a]aresample=44100,aformat=channel_layouts=mono,adelay={ms}|{ms}[a{k}]")
    n = len(vk)
    ins += ["-i", str(sfx_path)]
    fl.append("".join(f"[a{k}]" for k in range(n)) + f"amix=inputs={n}:normalize=0:dropout_transition=0,loudnorm=I=-15:TP=-1.5:LRA=9,apad=whole_dur={D:.3f}[v]")
    fl.append("[v]asplit=2[vA][vB]")
    fl.append(f"[{n}:a]volume=0.5[s0]")
    fl.append("[s0][vB]sidechaincompress=threshold=0.01:ratio=12:attack=3:release=350[sd]")
    fl.append(f"[vA][sd]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.95,atrim=0:{D:.3f}[out]")
    cmd = ["ffmpeg", "-y", "-loglevel", "error"] + ins + ["-filter_complex", ";".join(fl), "-map", "[out]", "-ar", "44100", "-ac", "1", str(out_path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("ses karışımı hata verdi: " + r.stderr[-600:])


# --------------------------------------------------------------------------- arka plan & avatar seçimi
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    j = json.loads(out)
    has_audio = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
    return float(j["format"]["duration"]), has_audio


def load_state():
    p = DATA_DIR / "state.json"
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return {"cursor": {}, "avatars_used": {}}


def save_state(st):
    (DATA_DIR / "state.json").write_text(json.dumps(st, indent=2, ensure_ascii=False))


def pick_background(bg_dir, D, mode, state, rng, explicit=None):
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            p = Path(bg_dir) / explicit
        length, has_audio = probe(p)
        start = rng.uniform(0, max(0.0, length - D))
        return p, start, has_audio, length
    files = sorted(f for f in Path(bg_dir).glob("*") if f.suffix.lower() in VIDEO_EXT)
    if not files:
        raise RuntimeError(f"Arka plan videosu yok: {bg_dir} klasörüne mp4 koyun")
    infos = {str(f): probe(f) for f in files}
    cur = state.setdefault("cursor", {})

    def eligible():
        return [f for f in files if cur.get(str(f), 0.0) + D <= infos[str(f)][0] + 0.01]

    pool = eligible()
    if not pool:  # hepsi tükendi -> başa sar
        for f in files:
            cur[str(f)] = 0.0
        pool = eligible()
    if not pool:
        raise RuntimeError(f"Arka plan videoları istenen süreden ({D}s) kısa: {bg_dir}")
    f = rng.choice(pool) if mode == "random_file" else pool[0]
    start = cur.get(str(f), 0.0)
    if mode == "random_start":
        start = rng.uniform(0, infos[str(f)][0] - D)
    else:
        cur[str(f)] = start + D
    return f, start, infos[str(f)][1], infos[str(f)][0]


def pick_avatar(av_dir, state, rng, explicit=None):
    if explicit:
        p = Path(explicit)
        return str(p if p.is_absolute() else Path(av_dir) / explicit)
    if not Path(av_dir).exists():
        return None
    files = sorted(str(f) for f in Path(av_dir).glob("*") if f.suffix.lower() in IMG_EXT)
    if not files:
        return None
    used = state.setdefault("avatars_used", {}).setdefault(str(av_dir), [])
    left = [f for f in files if f not in used]
    if not left:
        used.clear()
        left = files
    f = rng.choice(left)
    used.append(f)
    return f



# --------------------------------------------------------------------------- URL'den indirme (n8n Cloud için)
import hashlib
import urllib.request
from urllib.parse import urlparse

CACHE_DIR = DATA_DIR / "cache"
MAX_DOWNLOAD = 3 * 1024 * 1024 * 1024  # 3 GB


def cache_path(url, dest_dir, allowed_ext, default_ext):
    ext = Path(urlparse(url).path).suffix.lower()
    if ext not in allowed_ext:
        ext = default_ext
    return Path(dest_dir) / (hashlib.sha1(url.encode()).hexdigest()[:16] + ext)


def download(url, dest_dir, allowed_ext, default_ext):
    """Doğrudan indirme linkini cache'e indirir (aynı link ikinci kez indirilmez)."""
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError(f"Geçersiz link: {url[:80]}")
    dest = cache_path(url, dest_dir, allowed_ext, default_ext)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (shorts-factory)"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as fh:
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"Bu link doğrudan dosya indirmiyor (HTML sayfası döndü): {url[:80]}")
        total = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOWNLOAD:
                tmp.unlink(missing_ok=True)
                raise ValueError("Dosya çok büyük")
            fh.write(chunk)
    tmp.replace(dest)
    return dest


def pick_background_url(urls, D, state, rng):
    """URL listesinden sıradaki kullanılmamış parçayı seçer; sadece gerekeni indirir."""
    cur = state.setdefault("cursor", {})
    order = [u for u in urls if u]
    rng.shuffle(order)
    if not order:
        raise RuntimeError("background_urls boş")
    for _ in range(2):
        for u in order:
            p = download(u, CACHE_DIR / "backgrounds", VIDEO_EXT, ".mp4")
            length, has_audio = probe(p)
            c = cur.get(str(p), 0.0)
            if c + D <= length + 0.01:
                cur[str(p)] = c + D
                return p, c, has_audio, length
        for u in order:  # hepsi tükendi -> başa sar
            cur[str(CACHE_DIR / "backgrounds" / (hashlib.sha1(u.encode()).hexdigest()[:16] + (Path(urlparse(u).path).suffix.lower() if Path(urlparse(u).path).suffix.lower() in VIDEO_EXT else ".mp4")))] = 0.0
    raise RuntimeError(f"Arka plan videoları istenen süreden ({D}s) kısa")


def fetch_avatar(url):
    p = download(url, CACHE_DIR / "avatars", IMG_EXT, ".jpg")
    with Image.open(p) as im:
        im.verify()
    return str(p)


# --------------------------------------------------------------------------- ana render
def deep_merge(a, b):
    out = dict(a)
    for k, v in (b or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def load_config():
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return {"defaults": {}, "channels": {}}


def render(req, out_dir=None, state_lock=None):
    cfgfile = load_config()
    channel = req.get("channel") or "default"
    cfg = deep_merge(deep_merge(DEFAULTS, cfgfile.get("defaults", {})), cfgfile.get("channels", {}).get(channel, {}))
    for k in ("duration", "max_duration", "voice", "theme", "first_delay", "typing_indicator", "sfx", "keep_bg_audio", "font_size", "subtitle", "background_mode"):
        if req.get(k) is not None:
            cfg[k] = req[k]

    seed = req.get("seed")
    rng = random.Random(seed if seed is not None else time.time_ns())
    D = float(cfg["duration"])
    FPS = int(cfg["fps"])
    theme = THEMES.get(cfg["theme"], THEMES["dark"])
    fonts = Fonts(cfg.get("font_regular"), cfg.get("font_bold"))
    out_dir = Path(out_dir or DATA_DIR / "output")
    out_dir.mkdir(parents=True, exist_ok=True)

    name = req.get("contact_name") or "Hayatım"
    raw_msgs = [{"side": norm_side(m.get("from") or m.get("side")), "text": str(m.get("text", "")).strip()} for m in req.get("messages", [])]
    raw_msgs = [m for m in raw_msgs if m["text"]]
    if not raw_msgs:
        raise ValueError("messages boş")

    state = load_state()
    bg_dir = cfg["background_dir"]
    tmp = Path(tempfile.mkdtemp(prefix="render_"))
    av_path = None
    if req.get("avatar_url"):
        try:
            av_path = fetch_avatar(req["avatar_url"])
        except Exception as e:  # noqa: BLE001
            print("[avatar] indirilemedi, yedek kullanılıyor:", e, flush=True)
    if av_path is None:
        av_path = pick_avatar(cfg["avatar_dir"], state, rng, req.get("avatar"))

    first_delay = req.get("first_delay")
    if first_delay is None:
        lo, hi = cfg["first_delay"]
        first_delay = rng.uniform(lo, hi)
    voices = cast_voices(channel, req.get("gender"), req.get("age"), rng) if cfg.get("voice", True) else None
    voiced = False
    if voices:
        try:
            durs = []
            for i, m in enumerate(raw_msgs):
                f = tmp / f"v{i}.mp3"
                synth(clean_tts(m["text"]), voices[m["side"]], f)
                m["voice_file"] = f
                durs.append(probe(f)[0])
            items, dropped, D_new = make_voiced_schedule(raw_msgs, durs, float(first_delay), cfg["typing_indicator"], rng, float(cfg.get("max_duration", 58)))
            for it, m in zip(items, raw_msgs):
                it["voice_file"] = m["voice_file"]
            D = max(D, D_new)
            D = min(D, float(cfg.get("max_duration", 58)))
            voiced = True
        except Exception as e:  # noqa: BLE001
            print("[tts] seslendirme yapılamadı, sessiz devam ediliyor:", e, flush=True)
            voiced = False
    if not voiced:
        items, dropped = make_schedule(raw_msgs, D, float(first_delay), cfg["typing_indicator"], rng)
    if req.get("background_urls"):
        bg_path, bg_start, bg_has_audio, bg_len = pick_background_url(req["background_urls"], D, state, rng)
    else:
        bg_path, bg_start, bg_has_audio, bg_len = pick_background(bg_dir, D, cfg["background_mode"], state, rng, req.get("background"))

    # ------- panel ölçüleri
    PW, PH, TOP = cfg["panel"]["width"], cfg["panel"]["height"], cfg["panel"]["top"]
    HH = 118
    BOTTOM_PAD = 28
    VH = PH - HH
    M = 50  # gölge payı
    OW, OH = PW + 2 * M, PH + 2 * M
    size = int(cfg["font_size"])

    small_av = circle_avatar(av_path, 140, rng)
    header = draw_header(PW, HH, theme, fonts, name, small_av)
    big_profile = draw_big_profile(PW, theme, fonts, name, av_path, rng, cfg.get("subtitle", ""))

    y = big_profile.height + 6
    prev_side = None
    for it in items:
        it["layer"] = draw_bubble_layer(PW, theme, fonts, it["side"], it["text"], size, small_av)
        y += 0 if prev_side is None else (9 if prev_side == it["side"] else 20)
        it["y"] = y
        it["h"] = it["layer"].height
        y += it["h"]
        prev_side = it["side"]

    # kaydırma anahtar kareleri
    scroll_keys = []  # (t, from, to)
    target = 0.0

    def scroll_at(t):
        val = 0.0
        for tk, a, b in scroll_keys:
            if t >= tk:
                val = a + (b - a) * ease_out((t - tk) / 0.45)
        return val

    for it in items:
        need = max(0.0, it["y"] + it["h"] + BOTTOM_PAD - VH)
        t_show = it["t_type"] if it["t_type"] is not None else it["t_appear"]
        if need > target + 0.5:
            scroll_keys.append((t_show, scroll_at(t_show), need))
            target = need

    panel_mask = aa_mask_round_rect(PW, PH, 60)
    shadow = Image.new("RGBA", (OW, OH), (0, 0, 0, 0))
    sh = Image.new("RGBA", (PW, PH), (0, 0, 0, 150))
    sh.putalpha(ImageChops.multiply(panel_mask, sh.getchannel("A")))
    shadow.alpha_composite(sh, (M, M + 14))
    shadow = shadow.filter(ImageFilter.GaussianBlur(22))

    typing_cache = {}

    def typing_layer(phase_idx):
        if phase_idx not in typing_cache:
            typing_cache[phase_idx] = draw_typing_layer(PW, theme, phase_idx / 12.0)
        return typing_cache[phase_idx]

    # ------- ses
    sfx_path = tmp / "sfx.wav"
    write_sfx(sfx_path, D, [(it["t_appear"], it["side"]) for it in items] if cfg["sfx"] else [])
    if voiced:
        audio_path = tmp / "audio.wav"
        build_audio(tmp, D, items, sfx_path, audio_path)
        sfx_path = audio_path

    # ------- ffmpeg
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_name = f"{channel}_{stamp}_{uuid.uuid4().hex[:6]}.mp4"
    out_path = out_dir / out_name
    ox, oy = (W - OW) // 2, TOP - M
    use_bg_audio = bool(cfg["keep_bg_audio"] and bg_has_audio)
    fc = (
        f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1[bg];"
        f"[bg][1:v]overlay={ox}:{oy}:format=auto:shortest=1[v]"
    )
    if use_bg_audio:
        fc += ";[0:a]volume=0.25[ba];[ba][2:a]amix=inputs=2:duration=longest:dropout_transition=0,volume=2[a]"
        amap = "[a]"
    else:
        amap = "2:a"
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{bg_start:.3f}", "-t", f"{D:.3f}", "-i", str(bg_path),
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{OW}x{OH}", "-r", str(FPS), "-i", "-",
        "-i", str(sfx_path),
        "-filter_complex", fc, "-map", "[v]", "-map", amap, "-t", f"{D:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out_path),
    ]
    errlog = open(tmp / "ffmpeg.log", "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=errlog)

    panel_bg = rgba(theme["panel_bg"])
    N = int(round(D * FPS))
    last_key, last_bytes = None, None
    try:
        for fi in range(N):
            t = fi / FPS
            off = scroll_at(t)
            states = []
            for it in items:
                ta, tt = it["t_appear"], it["t_type"]
                if t >= ta:
                    p = ease_out((t - ta) / 0.28)
                    states.append(("m", round(p, 3)))
                elif tt is not None and t >= tt:
                    states.append(("t", int(((t * 1.4) % 1) * 12)))
                else:
                    states.append(None)
            key = (round(off, 2), tuple(states))
            if key == last_key:
                proc.stdin.write(last_bytes)
                continue
            content = Image.new("RGBA", (PW, VH), panel_bg)
            paste_clipped(content, big_profile, 0, -off)
            for it, st in zip(items, states):
                if st is None:
                    continue
                if st[0] == "m":
                    p = st[1]
                    layer = scale_alpha(it["layer"], p)
                    paste_clipped(content, layer, 0, it["y"] - off + (1 - p) * 26)
                else:
                    paste_clipped(content, typing_layer(st[1]), 0, it["y"] - off)
            panel = Image.new("RGBA", (PW, PH), panel_bg)
            panel.alpha_composite(content, (0, HH))
            panel.alpha_composite(header, (0, 0))
            panel.putalpha(panel_mask)
            frame = shadow.copy()
            frame.alpha_composite(panel, (M, M))
            last_bytes = frame.tobytes()
            last_key = key
            proc.stdin.write(last_bytes)
        proc.stdin.close()
        rc = proc.wait()
    except BrokenPipeError:
        rc = proc.wait()
    errlog.close()
    if rc != 0:
        raise RuntimeError("ffmpeg hata verdi: " + (tmp / "ffmpeg.log").read_text()[-800:])

    if state_lock is None:
        save_state(state)
    else:
        with state_lock:
            save_state(state)

    for f in tmp.glob("*"):
        f.unlink()
    tmp.rmdir()
    return {
        "ok": True,
        "file": out_name,
        "path": str(out_path),
        "channel": channel,
        "background": str(bg_path),
        "background_start": round(bg_start, 2),
        "avatar": av_path,
        "voiced": voiced,
        "duration": D,
        "messages_used": len(items),
        "messages_dropped": dropped,
        "first_message_at": round(items[0]["t_appear"], 2),
    }


DEFAULTS = {
    "duration": 30,
    "fps": 30,
    "theme": "dark",
    "first_delay": [0.2, 0.4],
    "max_duration": 58,
    "voice": True,
    "typing_indicator": True,
    "sfx": True,
    "keep_bg_audio": False,
    "font_size": 34,
    "subtitle": "",
    "background_mode": "random_file",  # random_file | random_start | first_file
    "background_dir": str(DATA_DIR / "backgrounds"),
    "avatar_dir": str(DATA_DIR / "avatars"),
    "panel": {"width": 780, "height": 920, "top": 230},
}


if __name__ == "__main__":
    import sys

    req = json.load(open(sys.argv[1])) if len(sys.argv) > 1 else json.load(sys.stdin)
    print(json.dumps(render(req), ensure_ascii=False, indent=2))
