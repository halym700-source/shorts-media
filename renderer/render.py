#!/usr/bin/env python3
"""
Sahte sohbet (chat) Shorts videosu üretici — Çok Dilli TTS Seslendirmeli Sürüm.
Desteklenen diller: Danca (da), Norveççe (no), İspanyolca (es), İzlandaca (is), Türkçe (tr), İngilizce (en).
"""
import array
import asyncio
import glob
import json
import math
import os
import random
import re
import subprocess
import tempfile
import time
import urllib.request
import uuid
import wave
from functools import lru_cache
from pathlib import Path

import edge_tts
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
SS = 4

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/config/channels.json"))

VOICE_MAP = {
    "da": {"female": "da-DK-ChristelNeural", "male": "da-DK-JeppeNeural"},
    "no": {"female": "nb-NO-PernilleNeural", "male": "nb-NO-FinnNeural"},
    "es": {"female": "es-ES-ElviraNeural", "male": "es-ES-AlvaroNeural"},
    "is": {"female": "is-IS-GudrunNeural", "male": "is-IS-GunnarNeural"},
    "tr": {"female": "tr-TR-EmelNeural", "male": "tr-TR-AhmetNeural"},
    "en": {"female": "en-US-JennyNeural", "male": "en-US-GuyNeural"},
}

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

FONT_CANDIDATES = {
    "regular": ["NotoSans-Regular.ttf", "Poppins-Regular.ttf", "Inter-Regular.ttf", "DejaVuSans.ttf"],
    "bold": ["NotoSans-Bold.ttf", "Poppins-Bold.ttf", "Inter-Bold.ttf", "DejaVuSans-Bold.ttf"],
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


EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿⭐⭕⬛⬜⤴⤵©®‼⁉™ℹ]")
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


def clean_for_tts(text):
    cleaned = "".join(s for kind, s in tokenize(text) if kind == "t")
    return re.sub(r"\s+", " ", cleaned).strip()


class Fonts:
    def __init__(self, regular=None, bold=None):
        self.regular = find_font("regular", regular)
        self.bold = find_font("bold", bold) or self.regular
        self.emoji = find_font("emoji")
        if not self.regular:
            raise RuntimeError("Hiç font bulunamadı")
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
def draw_header(PW, HH, theme, fonts, name, small_avatar):
    S = 3
    big = Image.new("RGBA", (PW * S, HH * S), rgba(theme["panel_bg"]))
    d = ImageDraw.Draw(big)
    ic = rgba(theme["icon"])
    cy = HH // 2
    d.line([(58 * S, (cy - 17) * S), (40 * S, cy * S), (58 * S, (cy + 17) * S)], fill=ic, width=5 * S, joint="curve")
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


def norm_side(v):
    v = str(v or "").lower()
    return "me" if v in ("me", "out", "right", "ben", "sent") else "them"


async def _gen_single_tts(text, voice, out_mp3):
    comm = edge_tts.Communicate(text, voice, rate="+6%")
    await comm.save(str(out_mp3))


async def _gen_single_tts_with_retry(text, voice, out_mp3):
    for attempt in range(3):
        try:
            comm = edge_tts.Communicate(text, voice, rate="+6%")
            await comm.save(str(out_mp3))
            if out_mp3.exists() and out_mp3.stat().st_size > 200:
                return True
        except Exception:
            await asyncio.sleep(0.6 * (attempt + 1))
    return False


def synthesize_messages(msgs, channel, gender, tmp_dir):
    voices = VOICE_MAP.get(channel, VOICE_MAP["en"])
    them_gender = "female" if gender == "female" else "male"
    me_gender = "male" if them_gender == "female" else "female"
    voice_them = voices[them_gender]
    voice_me = voices[me_gender]

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    results = []
    for idx, m in enumerate(msgs):
        spoken = clean_for_tts(m["text"])
        if not spoken:
            spoken = "Hmm."
        mp3_path = tmp_dir / f"tts_{idx}.mp3"
        wav_path = tmp_dir / f"tts_{idx}.wav"
        voice = voice_them if m["side"] == "them" else voice_me
        dur = 1.6
        ok = loop.run_until_complete(_gen_single_tts_with_retry(spoken, voice, mp3_path))
        if ok:
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3_path), "-ar", "44100", "-ac", "1", str(wav_path)],
                    check=True,
                )
                with wave.open(str(wav_path), "rb") as w:
                    dur = max(1.1, w.getnframes() / float(w.getframerate()))
            except Exception:
                wav_path = None
        else:
            wav_path = None
        results.append({"wav": wav_path, "dur": dur})
        time.sleep(0.15)
    loop.close()
    return results


def build_schedule_with_tts(msgs, tts_list, min_duration, first_delay, typing):
    t = float(first_delay)
    items = []
    for i, (m, tts_info) in enumerate(zip(msgs, tts_list)):
        if t + tts_info["dur"] > 56.0 and i >= 3:
            break
        t_type = None
        if typing and m["side"] == "them":
            lead = 0.85 if i > 0 else min(1.0, first_delay - 0.35)
            if lead >= 0.45:
                t_type = t - lead
        items.append({
            "side": m["side"],
            "text": m["text"],
            "t_appear": t,
            "t_type": t_type,
            "wav": tts_info["wav"],
            "tts_dur": tts_info["dur"],
        })
        t += tts_info["dur"] + 0.45
    total_D = min(58.0, max(float(min_duration), t + 1.8))
    return items, total_D, len(msgs) - len(items)
def write_mixed_audio(path, D, items, use_sfx, sr=44100):
    n = int((D + 0.5) * sr)
    buf = array.array("h", [0]) * n
    for it in items:
        if use_sfx:
            f = 660 if it["side"] == "me" else 880
            start = int(it["t_appear"] * sr)
            for i in range(int(0.14 * sr)):
                if start + i >= n:
                    break
                tt = i / sr
                v = (math.sin(2 * math.pi * f * tt) * 0.8 + math.sin(2 * math.pi * f * 2 * tt) * 0.2) * math.exp(-tt * 30) * 0.22
                s = buf[start + i] + int(v * 32767)
                buf[start + i] = max(-32768, min(32767, s))
        if it.get("wav") and Path(it["wav"]).exists():
            with wave.open(str(it["wav"]), "rb") as w:
                frames = array.array("h", w.readframes(w.getnframes()))
            start = int((it["t_appear"] + 0.06) * sr)
            for i, sample in enumerate(frames):
                if start + i >= n:
                    break
                s = buf[start + i] + int(sample * 0.95)
                buf[start + i] = max(-32768, min(32767, s))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(buf.tobytes())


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


def download_if_url(url_or_path, dst_path):
    s = str(url_or_path or "").strip()
    if s.startswith("http://") or s.startswith("https://"):
        req = urllib.request.Request(s, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(dst_path, "wb") as f:
            f.write(resp.read())
        return str(dst_path)
    return s


def pick_background(bg_dir, D, mode, state, rng, explicit=None, bg_urls=None, tmp_dir=None):
    if bg_urls and isinstance(bg_urls, list) and len(bg_urls) > 0:
        url = rng.choice(bg_urls)
        dl_path = tmp_dir / f"bg_{uuid.uuid4().hex[:6]}.mp4"
        download_if_url(url, dl_path)
        length, has_audio = probe(dl_path)
        cur = state.setdefault("cursor", {})
        start = cur.get(url, 0.0)
        if start + D > length:
            start = 0.0
        cur[url] = start + D
        return dl_path, start, has_audio, length
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            p = Path(bg_dir) / explicit
        length, has_audio = probe(p)
        start = rng.uniform(0, max(0.0, length - D))
        return p, start, has_audio, length
    files = sorted(f for f in Path(bg_dir).glob("*") if f.suffix.lower() in VIDEO_EXT)
    if not files:
        raise RuntimeError(f"Arka plan videosu yok: {bg_dir}")
    infos = {str(f): probe(f) for f in files}
    cur = state.setdefault("cursor", {})
    pool = [f for f in files if cur.get(str(f), 0.0) + D <= infos[str(f)][0] + 0.01]
    if not pool:
        for f in files:
            cur[str(f)] = 0.0
    pool = [f for f in files if cur.get(str(f), 0.0) + D <= infos[str(f)][0] + 0.01]
    f = rng.choice(pool) if mode == "random_file" else pool[0]
    start = cur.get(str(f), 0.0)
    cur[str(f)] = start + D
    return f, start, infos[str(f)][1], infos[str(f)][0]


def pick_avatar(av_dir, state, rng, explicit=None, avatar_url=None, tmp_dir=None):
    if avatar_url:
        try:
            dl_path = tmp_dir / f"av_{uuid.uuid4().hex[:6]}.jpg"
            return download_if_url(avatar_url, dl_path)
        except Exception:
            return None
    if explicit:
        p = Path(explicit)
        return str(p if p.is_absolute() else Path(av_dir) / explicit)
    if not Path(av_dir).exists():
        return None
    files = sorted(str(f) for f in Path(av_dir).glob("*") if f.suffix.lower() in IMG_EXT)
    if not files:
        return None
    used = state.setdefault("avatars_used", {}).setdefault(str(av_dir), [])
    left = [f for f in files if f not in used] or files
    f = rng.choice(left)
    used.append(f)
    return f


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
    for k in ("duration", "theme", "first_delay", "typing_indicator", "sfx", "keep_bg_audio", "font_size", "subtitle", "background_mode"):
        if req.get(k) is not None:
            cfg[k] = req[k]

    seed = req.get("seed")
    rng = random.Random(seed if seed is not None else time.time_ns())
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

    tmp = Path(tempfile.mkdtemp(prefix="render_"))
    tts_list = synthesize_messages(raw_msgs, channel, req.get("gender"), tmp)

    first_delay = req.get("first_delay")
    if first_delay is None:
        lo, hi = cfg["first_delay"]
        first_delay = rng.uniform(lo, hi)
    items, D, dropped = build_schedule_with_tts(raw_msgs, tts_list, cfg["duration"], float(first_delay), cfg["typing_indicator"])

    state = load_state()
    bg_path, bg_start, bg_has_audio, _ = pick_background(
        cfg["background_dir"], D, cfg["background_mode"], state, rng, req.get("background"), req.get("background_urls"), tmp
    )
    av_path = pick_avatar(cfg["avatar_dir"], state, rng, req.get("avatar"), req.get("avatar_url"), tmp)

    PW, PH, TOP = cfg["panel"]["width"], cfg["panel"]["height"], cfg["panel"]["top"]
    HH = 118
    BOTTOM_PAD = 28
    VH = PH - HH
    M = 50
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

    scroll_keys = []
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

    audio_path = tmp / "mixed_audio.wav"
    write_mixed_audio(audio_path, D, items, bool(cfg["sfx"]))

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
        fc += ";[0:a]volume=0.18[ba];[ba][2:a]amix=inputs=2:duration=longest:dropout_transition=0,volume=2[a]"
        amap = "[a]"
    else:
        amap = "2:a"
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{bg_start:.3f}", "-t", f"{D:.3f}", "-i", str(bg_path),
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{OW}x{OH}", "-r", str(FPS), "-i", "-",
        "-i", str(audio_path),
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
        "duration": round(D, 2),
        "messages_used": len(items),
        "messages_dropped": dropped,
    }


DEFAULTS = {
    "duration": 30,
    "fps": 30,
    "theme": "dark",
    "first_delay": [2.5, 4.0],
    "typing_indicator": True,
    "sfx": True,
    "keep_bg_audio": False,
    "font_size": 34,
    "subtitle": "",
    "background_mode": "random_file",
    "background_dir": str(DATA_DIR / "backgrounds"),
    "avatar_dir": str(DATA_DIR / "avatars"),
    "panel": {"width": 780, "height": 920, "top": 230},
}


if __name__ == "__main__":
    import sys
    req = json.load(open(sys.argv[1])) if len(sys.argv) > 1 else json.load(sys.stdin)
    print(json.dumps(render(req), ensure_ascii=False, indent=2))
