"""
PULSE - Android player (library, lyrics, visuals, wallpaper)
------------------------------------------------------------
Built with Kivy and packaged as an APK by buildozer (see buildozer.spec).

Audio decoding on Android uses the phone's built-in media codec
(MediaExtractor + MediaCodec through pyjnius). WAV files are read with
Python's standard wave module.
"""

import os
import math
import time
import re
import bisect
import colorsys
import random
import threading
import json
import wave
import urllib.parse
import urllib.request
import numpy as np

from kivy.app import App
from kivy.clock import Clock
from kivy.core.audio import SoundLoader
from kivy.core.window import Window
from kivy.graphics import Color, Rectangle, Line, Ellipse, PushMatrix, PopMatrix, Rotate
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.image import Image
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.gridlayout import GridLayout
from kivy.uix.scrollview import ScrollView
from kivy.uix.slider import Slider
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget
from kivy.uix.filechooser import FileChooserListView


Window.clearcolor = (0.02, 0.02, 0.05, 1)

# ----- Settings -----
ANDROID_MUSIC_ROOTS = ["/storage/emulated/0/Music", "/storage/emulated/0/Download",
                       "/storage/emulated/0/Documents", "/storage/emulated/0/Pictures"]
PICTURE_ROOT = "/storage/emulated/0/Pictures"
AUDIO_EXTS = (".mp3", ".wav")
IMAGE_FILTERS = ["*.jpg", "*.JPG", "*.jpeg", "*.JPEG", "*.png", "*.PNG"]
SKIP_DIRS = {"android", "appdata", "windows", "program files", "program files (x86)",
             "node_modules", "$recycle.bin", "system volume information", "dcim"}
COVER_NAMES = ["cover.jpg", "cover.png", "folder.jpg", "folder.png",
               "album.jpg", "album.png"]

THEMES = [("NEON", 0.0, 1.0), ("SUNSET", 0.06, 1.0),
          ("OCEAN", 0.52, 0.9), ("MONO", 0.0, 0.0)]
STYLES = ["FULL", "BARS", "PARTICLES"]
SCENES = ["STYLE", "VOCAL", "INSTRUMENTAL", "SHOOTING STAR", "ORBIT", "SOLAR SYSTEM"]
REPEAT_NAMES = ["REPEAT OFF", "REPEAT ONE", "REPEAT ALL"]
SLEEP_OPTIONS = [0, 15, 30, 60]

TIME_TAG = re.compile(r"\[(\d+):(\d{1,2}(?:\.\d+)?)\]")
SKIP_SECONDS = 10
LYRICS_API = "https://lrclib.net/api/search"

# Set in PulseApp.build(): the app's private storage folder on the phone.
DATA_DIR = None
SCAN_ROOTS = []


def data_path(name):
    return os.path.join(DATA_DIR or ".", name)


# ----- Audio decoding -----

def write_wav(path, samples, rate):
    """Save mono float samples as a 16-bit WAV file."""
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())


def decode_wav(path):
    with wave.open(path, "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError("Only 16-bit WAV files are supported on Android.")
    data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data, rate


def decode_with_android_codec(path):
    """Decode MP3 (or any format Android plays) to 16-bit PCM using MediaCodec."""
    from jnius import autoclass, jarray

    MediaExtractor = autoclass("android.media.MediaExtractor")
    MediaCodec = autoclass("android.media.MediaCodec")
    BufferInfo = autoclass("android.media.MediaCodec$BufferInfo")

    extractor = MediaExtractor()
    extractor.setDataSource(path)

    track = -1
    fmt = None
    for i in range(extractor.getTrackCount()):
        f = extractor.getTrackFormat(i)
        if f.getString("mime").startswith("audio/"):
            track, fmt = i, f
            break
    if track < 0:
        raise RuntimeError("No audio track found in this file.")

    extractor.selectTrack(track)
    mime = fmt.getString("mime")
    rate = fmt.getInteger("sample-rate")
    channels = fmt.getInteger("channel-count")

    codec = MediaCodec.createDecoderByType(mime)
    codec.configure(fmt, None, None, 0)
    codec.start()

    info = BufferInfo()
    chunks = []
    input_done = False
    output_done = False
    while not output_done:
        if not input_done:
            in_idx = codec.dequeueInputBuffer(10000)
            if in_idx >= 0:
                buf = codec.getInputBuffer(in_idx)
                size = extractor.readSampleData(buf, 0)
                if size < 0:
                    codec.queueInputBuffer(in_idx, 0, 0, 0, 4)  # end of stream
                    input_done = True
                else:
                    codec.queueInputBuffer(in_idx, 0, size, extractor.getSampleTime(), 0)
                    extractor.advance()

        out_idx = codec.dequeueOutputBuffer(info, 10000)
        if out_idx >= 0:
            if info.size > 0:
                obuf = codec.getOutputBuffer(out_idx)
                obuf.position(info.offset)
                raw = jarray("b")(info.size)
                obuf.get(raw)
                chunks.append(np.array(raw, dtype=np.int8).tobytes())
            codec.releaseOutputBuffer(out_idx, False)
            if info.flags & 4:  # end of stream
                output_done = True

    codec.stop()
    codec.release()
    extractor.release()

    pcm = np.frombuffer(b"".join(chunks), dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm[: len(pcm) - len(pcm) % channels].reshape(-1, channels).mean(axis=1)
    return pcm, rate


def decode_audio(path):
    """Return (mono float samples, sample rate) for a song."""
    if path.lower().endswith(".wav"):
        try:
            return decode_wav(path)
        except Exception:
            pass
    return decode_with_android_codec(path)


# ----- Library and lyrics helpers -----

def scan_library(roots):
    tracks = []
    seen = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs
                       if not d.startswith(".") and d.lower() not in SKIP_DIRS]
            for name in files:
                base, ext = os.path.splitext(name)
                if ext.lower() not in AUDIO_EXTS:
                    continue
                audio = os.path.join(folder, name)
                if audio in seen:
                    continue
                seen.add(audio)
                lrc = os.path.join(folder, base + ".lrc")
                tracks.append({
                    "path": audio,
                    "title": base,
                    "lrc": lrc if os.path.exists(lrc) else None,
                })
    tracks.sort(key=lambda t: t["title"].lower())
    return tracks


def parse_lrc_text(text):
    lines = []
    for raw in text.splitlines():
        tags = TIME_TAG.findall(raw)
        if not tags:
            continue
        line = TIME_TAG.sub("", raw).strip()
        for mins, secs in tags:
            lines.append((int(mins) * 60 + float(secs), line))
    lines.sort(key=lambda x: x[0])
    return lines


def parse_lrc_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse_lrc_text(f.read())
    except OSError:
        return []


def lrc_stamp(seconds):
    m = int(seconds // 60)
    s = seconds - m * 60
    return "[%02d:%05.2f]" % (m, s)


def fetch_synced_lyrics(title, duration):
    query = title.replace("_", " ").strip()
    url = LYRICS_API + "?" + urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(url, headers={"User-Agent": "PULSE-player/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            results = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    best = None
    for item in results or []:
        synced = item.get("syncedLyrics")
        if not synced:
            continue
        item_len = item.get("duration") or 0
        if duration and item_len and abs(item_len - duration) <= 5:
            return synced
        if best is None:
            best = synced
    return best


def find_cover(folder):
    for name in COVER_NAMES:
        path = os.path.join(folder, name)
        if os.path.exists(path):
            return path
    return None


def load_favs():
    try:
        with open(data_path("pulse_favs.json"), encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def save_favs(favs):
    try:
        with open(data_path("pulse_favs.json"), "w", encoding="utf-8") as f:
            json.dump(sorted(favs), f)
    except OSError:
        pass


def load_saved_wallpaper():
    try:
        with open(data_path("pulse_wallpaper.txt"), encoding="utf-8") as f:
            path = f.read().strip()
        return path if path and os.path.exists(path) else None
    except OSError:
        return None


def save_wallpaper(path):
    try:
        with open(data_path("pulse_wallpaper.txt"), "w", encoding="utf-8") as f:
            f.write(path or "")
    except OSError:
        pass


def fmt_time(seconds):
    seconds = max(0, int(seconds))
    return "%02d:%02d" % (seconds // 60, seconds % 60)


def remove_quietly(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


# ----- Background -----

class Backdrop(Widget):
    """Full-window background: a gradient by default, or the chosen image."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.image = Image(allow_stretch=True, keep_ratio=False, size_hint=(None, None))
        self.image_shown = False
        self.bind(pos=self.redraw, size=self.redraw)
        self.redraw()

    def set_image(self, path):
        if path and os.path.exists(path):
            self.image.source = path
            if not self.image_shown:
                self.add_widget(self.image)
                self.image_shown = True
        else:
            if self.image_shown:
                self.remove_widget(self.image)
                self.image_shown = False
        self.redraw()

    def redraw(self, *args):
        self.canvas.before.clear()
        self.canvas.after.clear()
        self.image.pos = self.pos
        self.image.size = self.size
        if self.image_shown:
            with self.canvas.after:
                Color(0.0, 0.0, 0.02, 0.45)
                Rectangle(pos=self.pos, size=self.size)
            return
        top = (0.14, 0.05, 0.26)
        bottom = (0.02, 0.03, 0.09)
        bands = 60
        h = self.height / bands
        with self.canvas.before:
            for i in range(bands):
                t = i / float(bands - 1)
                Color(top[0] + (bottom[0] - top[0]) * t,
                      top[1] + (bottom[1] - top[1]) * t,
                      top[2] + (bottom[2] - top[2]) * t, 1)
                Rectangle(pos=(self.x, self.top - (i + 1) * h),
                          size=(self.width, h + 1))


# ----- Visualizer and audio -----

class Visualizer(Widget):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.samples = None
        self.sample_rate = 0
        self.sound = None
        self.orig_path = None
        self.seg_path = None
        self.sound_offset = 0.0
        self.needs_reload = False
        self.started_at = 0.0
        self.paused_at = 0.0
        self.is_playing = False
        self.bars = np.zeros(48, dtype=np.float32)
        self.smooth_bass = 0.0
        self.hue = 0.72
        self.energy = 0.0
        self.volume = 0.8
        self.theme = 0
        self.style = 0
        self.scene = 0
        self.stars = []
        self.last_t = time.time()
        self.song_title = "No track loaded"
        Clock.schedule_interval(self.update_visuals, 1 / 30)

    def set_track(self, path, samples, sample_rate, sound):
        if self.sound:
            self.sound.stop()
        remove_quietly(self.seg_path)
        self.seg_path = None
        self.samples = samples
        self.sample_rate = sample_rate
        self.sound = sound
        self.orig_path = path
        self.sound_offset = 0.0
        self.needs_reload = False
        self.song_title = os.path.basename(path)
        self.bars[:] = 0
        self.smooth_bass = 0
        self.paused_at = 0
        self.started_at = time.time()
        self.is_playing = False
        self.stars = []
        self.set_volume(self.volume)
        self.draw_frame()

    def set_volume(self, value):
        self.volume = value
        if self.sound:
            try:
                self.sound.volume = value
            except Exception:
                pass

    def duration(self):
        if self.samples is None or self.sample_rate <= 0:
            return 0.0
        return len(self.samples) / float(self.sample_rate)

    def current_position(self):
        if self.is_playing:
            return max(0.0, time.time() - self.started_at)
        return self.paused_at

    def _load_from(self, seconds):
        """Make the playable sound start at `seconds` into the song."""
        seconds = max(0.0, min(seconds, self.duration()))
        if self.sound:
            self.sound.stop()

        if seconds < 0.05:
            new_sound = SoundLoader.load(self.orig_path)
            new_path = None
        else:
            start = int(seconds * self.sample_rate)
            new_path = data_path("pulse_seg_%d.wav" % time.time_ns())
            write_wav(new_path, self.samples[start:], self.sample_rate)
            new_sound = SoundLoader.load(new_path)

        if new_sound is None:
            raise RuntimeError("Could not load the playback copy.")

        old_path = self.seg_path
        self.sound = new_sound
        self.seg_path = new_path
        self.sound_offset = seconds
        self.set_volume(self.volume)
        remove_quietly(old_path)

    def seek_to(self, seconds):
        """Jump to a position in the song, whether playing or paused."""
        if not self.sound:
            return
        seconds = max(0.0, min(seconds, self.duration()))
        was_playing = self.is_playing
        if was_playing:
            self.sound.stop()
            self.is_playing = False
        self.paused_at = seconds
        self.needs_reload = True
        if was_playing:
            self.play()
        else:
            self.draw_frame()

    def play(self):
        if not self.sound:
            return
        try:
            if self.needs_reload:
                self._load_from(self.paused_at)
                self.needs_reload = False
            self.sound.play()
        except Exception as exc:
            App.get_running_app().set_status("Playback error: " + str(exc))
            return
        self.set_volume(self.volume)
        self.started_at = time.time() - self.paused_at
        self.is_playing = True

    def pause(self):
        if self.sound and self.is_playing:
            self.paused_at = self.current_position()
            self.sound.stop()
            self.is_playing = False

    def stop(self):
        if self.sound:
            self.sound.stop()
        self.is_playing = False
        self.paused_at = 0
        self.needs_reload = True
        self.bars[:] = 0
        self.draw_frame()

    def finish(self):
        if self.sound:
            self.sound.stop()
        self.is_playing = False
        self.paused_at = 0
        self.needs_reload = True
        self.bars[:] = 0
        self.smooth_bass = 0
        App.get_running_app().track_finished()

    def analyze(self):
        if self.samples is None or self.sample_rate <= 0:
            return
        pos = self.current_position()
        center = int(pos * self.sample_rate)
        size = 4096
        start = max(0, center - size // 2)
        end = min(len(self.samples), start + size)
        chunk = self.samples[start:end]
        if len(chunk) < size:
            chunk = np.pad(chunk, (0, size - len(chunk)))
        windowed = chunk * np.hanning(size)
        spectrum = np.abs(np.fft.rfft(windowed))
        if spectrum.size < 4:
            return
        max_bin = len(spectrum) - 1
        edges = np.geomspace(2, max_bin, 49).astype(int)
        values = []
        for i in range(48):
            a = max(1, edges[i])
            b = max(a + 1, edges[i + 1])
            band = spectrum[a:min(b, len(spectrum))]
            values.append(float(np.sqrt(np.mean(band * band))) if len(band) else 0.0)
        values = np.asarray(values, dtype=np.float32)
        peak = max(float(np.max(values)), 1e-6)
        values = np.log1p(values / peak * 8.0) / np.log(9.0)
        self.bars = self.bars * 0.68 + values * 0.32
        bass = float(np.mean(self.bars[:8]))
        mids = float(np.mean(self.bars[8:30]))
        highs = float(np.mean(self.bars[30:]))
        target_hue = (0.78 * bass + 0.48 * mids + 0.53 * highs) % 1.0
        self.hue = (self.hue * 0.94) + (target_hue * 0.06)
        self.smooth_bass = self.smooth_bass * 0.72 + bass * 0.28
        self.energy = float(np.mean(self.bars))

    # ----- Drawing -----

    def draw_frame(self):
        self.canvas.clear()
        w, h = self.size
        if w <= 1 or h <= 1:
            return
        _name, shift, sat_mult = THEMES[self.theme]

        def col(hh, s, v, a):
            return self.hsv(hh + shift, s * sat_mult, v, a)

        with self.canvas:
            if self.scene == 0:
                self._draw_style(w, h, col)
            elif self.scene == 1:
                self._draw_vocal(w, h, col)
            elif self.scene == 2:
                self._draw_instrumental(w, h, col)
            elif self.scene == 3:
                self._draw_shooting(w, h, col)
            elif self.scene == 4:
                self._draw_orbit(w, h, col)
            elif self.scene == 5:
                self._draw_solar(w, h, col)

    def _draw_style(self, w, h, col):
        show_rings = self.style == 0
        show_bars = self.style in (0, 1)
        show_particles = self.style in (0, 2)
        cx, cy = self.x + w * 0.5, self.y + h * 0.46
        pulse = self.smooth_bass
        hue = self.hue

        if show_rings:
            for ring in range(4):
                radius = min(w, h) * (0.12 + ring * 0.075 + pulse * 0.035)
                Color(*col(hue + ring * 0.055, 0.72, 0.7 - ring * 0.09, 0.16))
                Line(circle=(cx, cy, radius), width=1.0)

        count = len(self.bars)
        if show_bars:
            base_radius = min(w, h) * 0.19
            for i, value in enumerate(self.bars):
                angle = math.pi * (0.08 + 0.84 * i / max(1, count - 1))
                length = dp(8) + value * min(w, h) * 0.23
                x1 = cx + math.cos(angle) * base_radius
                y1 = cy + math.sin(angle) * base_radius
                x2 = cx + math.cos(angle) * (base_radius + length)
                y2 = cy + math.sin(angle) * (base_radius + length)
                Color(*col(hue + i / count * 0.22, 0.78, 0.95, 0.9))
                Line(points=(x1, y1, x2, y2), width=dp(2.0))

        if show_particles:
            for i in range(24):
                phase = time.time() * (0.35 + pulse * 1.8) + i * (math.tau / 24)
                orbit = min(w, h) * (0.31 + 0.045 * math.sin(phase * 1.7) + pulse * 0.06)
                px = cx + math.cos(phase) * orbit
                py = cy + math.sin(phase) * orbit * 0.62
                radius = dp(1.5) + pulse * dp(4) + (i % 3) * dp(0.5)
                Color(*col(hue + i * 0.018, 0.65, 1.0, 0.55 + pulse * 0.4))
                Ellipse(pos=(px - radius, py - radius), size=(radius * 2, radius * 2))

        core = min(w, h) * (0.035 + pulse * 0.035)
        Color(*col(hue + 0.04, 0.6, 1.0, 0.18))
        Ellipse(pos=(cx - core * 1.8, cy - core * 1.8), size=(core * 3.6, core * 3.6))
        Color(*col(hue, 0.35, 1.0, 0.95))
        Ellipse(pos=(cx - core, cy - core), size=(core * 2, core * 2))

        if show_bars:
            strip_y = self.y + h * 0.09
            strip_w = w * 0.82
            left = self.x + (w - strip_w) / 2
            for i, value in enumerate(self.bars):
                x = left + i * strip_w / count
                bh = dp(3) + value * h * 0.065
                Color(*col(hue + i / count * 0.2, 0.75, 0.95, 0.8))
                Line(points=(x, strip_y - bh / 2, x, strip_y + bh / 2), width=dp(2))

    def _draw_vocal(self, w, h, col):
        cx, cy = self.x + w * 0.5, self.y + h * 0.46
        m = min(w, h)
        mids = float(np.mean(self.bars[8:30]))
        base = m * 0.2
        pts = []
        for i in range(64):
            a = 2 * math.pi * i / 64
            ripple = float(self.bars[8 + int(i * 22 / 64)])
            r = base + m * (0.04 + ripple * 0.12 + mids * 0.08)
            pts += [cx + math.cos(a) * r, cy + math.sin(a) * r * 0.8]
        Color(*col(self.hue + 0.1, 0.5, 1.0, 0.15))
        Line(points=pts, close=True, width=dp(8))
        Color(*col(self.hue + 0.1, 0.7, 1.0, 0.95))
        Line(points=pts, close=True, width=dp(2))
        glow = base * (0.5 + mids * 0.6)
        Color(*col(self.hue + 0.05, 0.5, 1.0, 0.25))
        Ellipse(pos=(cx - glow * 1.6, cy - glow * 1.6), size=(glow * 3.2, glow * 3.2))
        Color(*col(self.hue, 0.3, 1.0, 0.95))
        Ellipse(pos=(cx - glow * 0.5, cy - glow * 0.5), size=(glow, glow))

    def _draw_instrumental(self, w, h, col):
        cx, cy = self.x + w * 0.5, self.y + h * 0.46
        m = min(w, h)
        bass = float(np.mean(self.bars[:8]))
        highs = float(np.mean(self.bars[30:]))
        n = 32
        r0 = m * 0.08
        for i in range(n):
            a = 2 * math.pi * i / n + time.time() * 0.1
            band = float(self.bars[i * 48 // n])
            extra = bass * 0.15 if i % 2 == 0 else highs * 0.1
            length = m * (0.05 + band * 0.25 + extra)
            x1 = cx + math.cos(a) * r0
            y1 = cy + math.sin(a) * r0
            x2 = cx + math.cos(a) * (r0 + length)
            y2 = cy + math.sin(a) * (r0 + length)
            Color(*col(self.hue + i / n * 0.3, 0.8, 1.0, 0.85))
            Line(points=[x1, y1, x2, y2], width=dp(2.5))
        for k in range(24):
            ang = k * 2.399963
            rr = m * (0.3 + 0.2 * ((k * 37) % 10) / 10.0)
            px = cx + math.cos(ang) * rr
            py = cy + math.sin(ang) * rr * 0.7
            size = dp(1.5) + highs * dp(3)
            Color(*col(self.hue + k * 0.03, 0.4, 1.0, 0.5 + highs * 0.5))
            Ellipse(pos=(px - size, py - size), size=(size * 2, size * 2))
        core = m * (0.04 + bass * 0.05)
        Color(*col(self.hue + 0.04, 0.6, 1.0, 0.25))
        Ellipse(pos=(cx - core * 1.8, cy - core * 1.8), size=(core * 3.6, core * 3.6))
        Color(*col(self.hue, 0.35, 1.0, 0.95))
        Ellipse(pos=(cx - core, cy - core), size=(core * 2, core * 2))

    def _draw_shooting(self, w, h, col):
        now = time.time()
        dt = min(0.1, now - self.last_t)
        self.last_t = now
        if random.random() < 0.03 + float(self.energy) * 0.35:
            angle = math.radians(-35 + random.uniform(-8, 8))
            speed = min(w, h) * random.uniform(0.6, 1.2)
            self.stars.append({
                "x": self.x + random.uniform(0, w),
                "y": self.y + h * random.uniform(0.6, 1.0),
                "vx": math.cos(angle) * speed,
                "vy": math.sin(angle) * speed,
                "life": 1.0,
                "hue": self.hue + random.uniform(-0.05, 0.05),
            })
        alive = []
        for s in self.stars:
            s["x"] += s["vx"] * dt
            s["y"] += s["vy"] * dt
            s["life"] -= dt * 0.6
            on_screen = (self.x - 50 < s["x"] < self.x + w + 50 and
                         self.y - 50 < s["y"] < self.y + h + 50)
            if s["life"] > 0 and on_screen:
                alive.append(s)
        self.stars = alive[-60:]
        for s in self.stars:
            x2 = s["x"] - s["vx"] * 0.12
            y2 = s["y"] - s["vy"] * 0.12
            Color(*col(s["hue"], 0.5, 1.0, s["life"] * 0.9))
            Line(points=[s["x"], s["y"], x2, y2], width=dp(2))
            Color(*col(s["hue"], 0.3, 1.0, s["life"]))
            Ellipse(pos=(s["x"] - dp(2), s["y"] - dp(2)), size=(dp(4), dp(4)))

    def _draw_orbit(self, w, h, col):
        cx, cy = self.x + w * 0.5, self.y + h * 0.46
        m = min(w, h)
        t = time.time()
        bass = float(np.mean(self.bars[:8]))
        core = m * (0.04 + bass * 0.05)
        Color(*col(self.hue + 0.04, 0.6, 1.0, 0.25))
        Ellipse(pos=(cx - core * 1.8, cy - core * 1.8), size=(core * 3.6, core * 3.6))
        Color(*col(self.hue, 0.35, 1.0, 0.95))
        Ellipse(pos=(cx - core, cy - core), size=(core * 2, core * 2))

        rings = [(0.14, 0.9, 8), (0.24, 0.6, 12), (0.34, 0.4, 16)]
        for ring_i, (r, speed, n) in enumerate(rings):
            rr = m * (r + bass * 0.03 * (ring_i + 1))
            direction = 1 if ring_i % 2 == 0 else -1
            path = []
            for j in range(48):
                a = 2 * math.pi * j / 48
                path += [cx + math.cos(a) * rr, cy + math.sin(a) * rr * 0.6]
            Color(*col(self.hue + ring_i * 0.08, 0.5, 0.8, 0.2))
            Line(points=path, close=True, width=1.0)
            for k in range(n):
                a = t * speed * (1 + bass * 2) * direction + k * 2 * math.pi / n
                px = cx + math.cos(a) * rr
                py = cy + math.sin(a) * rr * 0.6
                dr = dp(2) + float(self.bars[(k * 5 + ring_i * 7) % 48]) * dp(4)
                Color(*col(self.hue + ring_i * 0.1 + k / n * 0.2, 0.7, 1.0, 0.9))
                Ellipse(pos=(px - dr, py - dr), size=(2 * dr, 2 * dr))

    def _draw_solar(self, w, h, col):
        cx, cy = self.x + w * 0.5, self.y + h * 0.46
        m = min(w, h)
        t = time.time()
        bass = float(np.mean(self.bars[:8]))
        planets = [(0.13, 0.8, 0, 12), (0.2, 0.55, 12, 24),
                   (0.28, 0.4, 24, 36), (0.37, 0.28, 36, 48)]

        PushMatrix()
        Rotate(angle=-25, origin=(cx, cy))

        core = m * (0.04 + bass * 0.03)
        Color(*col(self.hue + 0.04, 0.6, 1.0, 0.25))
        Ellipse(pos=(cx - core * 2, cy - core * 2), size=(core * 4, core * 4))
        Color(*col(self.hue, 0.35, 1.0, 0.95))
        Ellipse(pos=(cx - core, cy - core), size=(core * 2, core * 2))

        for idx, (r, speed, lo, hi) in enumerate(planets):
            energy = float(np.mean(self.bars[lo:hi]))
            rx = m * r
            ry = rx * 0.45
            path = []
            for j in range(48):
                a = 2 * math.pi * j / 48
                path += [cx + math.cos(a) * rx, cy + math.sin(a) * ry]
            Color(*col(self.hue + idx * 0.1, 0.4, 1.0, 0.25))
            Line(points=path, close=True, width=1.0)
            a = t * speed * (0.5 + energy * 2) + idx
            px = cx + math.cos(a) * rx
            py = cy + math.sin(a) * ry
            pr = dp(3) + energy * dp(6) + idx * dp(0.5)
            Color(*col(self.hue + idx * 0.12, 0.7, 1.0, 0.95))
            Ellipse(pos=(px - pr, py - pr), size=(pr * 2, pr * 2))

        PopMatrix()

    @staticmethod
    def hsv(h, s, v, a=1.0):
        r, g, b = colorsys.hsv_to_rgb(h % 1.0, max(0, min(1, s)), max(0, min(1, v)))
        return (r, g, b, a)

    def update_visuals(self, dt):
        if self.is_playing:
            if self.current_position() >= self.duration():
                self.finish()
            else:
                self.analyze()
        self.draw_frame()


# ----- App -----

class PulseApp(App):
    def build(self):
        global DATA_DIR, SCAN_ROOTS
        DATA_DIR = self.user_data_dir
        os.makedirs(DATA_DIR, exist_ok=True)
        SCAN_ROOTS = [p for p in ANDROID_MUSIC_ROOTS if os.path.isdir(p)] or [DATA_DIR]

        self.title = "PULSE"
        self.library = None
        self.current_track = None
        self.queue = []
        self.queue_index = -1
        self.shuffle_on = False
        self.repeat_mode = 0
        self.sleep_index = 0
        self.sleep_event = None
        self.favs = load_favs()
        self.lyric_times = []
        self.lyric_texts = []
        self.seeking = False

        self._ask_permissions()

        root = FloatLayout()
        self.backdrop = Backdrop(size_hint=(1, 1))
        root.add_widget(self.backdrop)

        content = BoxLayout(orientation="vertical", padding=dp(10), spacing=dp(6),
                            size_hint=(1, 1))

        header = BoxLayout(size_hint_y=None, height=dp(44))
        header.add_widget(Label(text="[b]P U L S E[/b]", markup=True, font_size="22sp",
                                color=(0.85, 0.8, 1, 1), halign="left"))
        content.add_widget(header)

        self.visualizer = Visualizer()
        content.add_widget(self.visualizer)

        self.art = Image(size_hint_y=None, height=0, allow_stretch=True, keep_ratio=True)
        content.add_widget(self.art)

        self.track_label = Label(text="No track loaded", size_hint_y=None,
                                 height=dp(26), font_size="13sp",
                                 color=(0.9, 0.92, 1, 1), shorten=True)
        content.add_widget(self.track_label)

        self.lyric_now = Label(text="", size_hint_y=None, height=dp(56),
                               font_size="20sp", color=(1, 1, 1, 1),
                               halign="center", valign="middle")
        self.lyric_now.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        content.add_widget(self.lyric_now)

        self.lyric_next = Label(text="", size_hint_y=None, height=dp(30),
                                font_size="14sp", color=(0.7, 0.7, 0.85, 1),
                                halign="center", valign="middle")
        self.lyric_next.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))
        content.add_widget(self.lyric_next)

        seek_row = BoxLayout(size_hint_y=None, height=dp(34), spacing=dp(6))
        self.time_now = Label(text="00:00", size_hint_x=None, width=dp(52),
                              font_size="12sp", color=(0.9, 0.92, 1, 1))
        self.seek_slider = Slider(min=0, max=1000, value=0)
        self.seek_slider.bind(on_touch_down=self._seek_touch_down,
                              on_touch_up=self._seek_touch_up)
        self.time_total = Label(text="00:00", size_hint_x=None, width=dp(52),
                                font_size="12sp", color=(0.9, 0.92, 1, 1))
        seek_row.add_widget(self.time_now)
        seek_row.add_widget(self.seek_slider)
        seek_row.add_widget(self.time_total)
        content.add_widget(seek_row)

        vol_row = BoxLayout(size_hint_y=None, height=dp(34), spacing=dp(6))
        vol_row.add_widget(Label(text="VOLUME", size_hint_x=None, width=dp(70),
                                 font_size="11sp", color=(0.9, 0.92, 1, 1)))
        self.volume_slider = Slider(min=0, max=1, value=0.8)
        self.volume_slider.bind(value=lambda inst, v: self.visualizer.set_volume(v))
        vol_row.add_widget(self.volume_slider)
        content.add_widget(vol_row)

        skip_row = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(6))
        self.add_button(skip_row, "PREV", self.prev_track)
        self.add_button(skip_row, "<< -10s", lambda: self.skip(-SKIP_SECONDS))
        self.add_button(skip_row, "+10s >>", lambda: self.skip(SKIP_SECONDS))
        self.add_button(skip_row, "NEXT", self.next_track)
        content.add_widget(skip_row)

        transport = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(6))
        self.add_button(transport, "LIBRARY", self.open_library)
        self.add_button(transport, "PLAY", self.play_track)
        self.add_button(transport, "PAUSE", self.pause_track)
        self.add_button(transport, "STOP", self.stop_track)
        content.add_widget(transport)

        mode_row = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(6))
        self.shuffle_btn = self.add_button(mode_row, "SHUFFLE OFF", self.toggle_shuffle)
        self.repeat_btn = self.add_button(mode_row, REPEAT_NAMES[0], self.cycle_repeat)
        self.theme_btn = self.add_button(mode_row, "THEME: " + THEMES[0][0], self.cycle_theme)
        self.style_btn = self.add_button(mode_row, "STYLE: " + STYLES[0], self.cycle_style)
        self.scene_btn = self.add_button(mode_row, "SCENE: " + SCENES[0], self.cycle_scene)
        content.add_widget(mode_row)

        tools_row = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(6))
        self.add_button(tools_row, "LYRICS", self.fetch_lyrics_now)
        self.add_button(tools_row, "SYNC", self.open_sync)
        self.sleep_btn = self.add_button(tools_row, "SLEEP OFF", self.cycle_sleep)
        self.add_button(tools_row, "SNAP", self.snapshot)
        self.add_button(tools_row, "WALLPAPER", self.open_wallpaper)
        content.add_widget(tools_row)

        self.status = Label(text="Scanning your phone for music...", size_hint_y=None,
                            height=dp(26), font_size="11sp",
                            color=(0.7, 0.85, 1, 1))
        content.add_widget(self.status)

        root.add_widget(content)
        self.backdrop.set_image(load_saved_wallpaper())

        Clock.schedule_interval(self.update_track_info, 0.25)
        Clock.schedule_interval(self.update_lyrics, 0.1)
        threading.Thread(target=self._scan, daemon=True).start()
        return root

    def _ask_permissions(self):
        try:
            from android.permissions import request_permissions, Permission
            request_permissions([Permission.READ_EXTERNAL_STORAGE,
                                 Permission.WRITE_EXTERNAL_STORAGE])
        except ImportError:
            pass

    def _scan(self):
        tracks = scan_library(SCAN_ROOTS)
        Clock.schedule_once(lambda dt: self._scan_done(tracks))

    def _scan_done(self, tracks):
        self.library = tracks
        with_lyrics = sum(1 for t in tracks if t["lrc"])
        self.set_status("Library ready: %d songs, %d with lyrics. Press LIBRARY."
                        % (len(tracks), with_lyrics))

    def add_button(self, parent, title, callback):
        button = Button(text=title, font_size="11sp",
                        background_normal="", background_color=(0.22, 0.16, 0.36, 0.95),
                        color=(0.95, 0.93, 1, 1))
        button.bind(on_release=lambda *_: callback())
        parent.add_widget(button)
        return button

    def set_status(self, message):
        self.status.text = message

    # ----- Modes -----

    def toggle_shuffle(self):
        self.shuffle_on = not self.shuffle_on
        self.shuffle_btn.text = "SHUFFLE ON" if self.shuffle_on else "SHUFFLE OFF"
        self.set_status("Shuffle " + ("on." if self.shuffle_on else "off."))

    def cycle_repeat(self):
        self.repeat_mode = (self.repeat_mode + 1) % len(REPEAT_NAMES)
        self.repeat_btn.text = REPEAT_NAMES[self.repeat_mode]
        self.set_status(REPEAT_NAMES[self.repeat_mode].capitalize() + ".")

    def cycle_theme(self):
        self.visualizer.theme = (self.visualizer.theme + 1) % len(THEMES)
        name = THEMES[self.visualizer.theme][0]
        self.theme_btn.text = "THEME: " + name
        self.visualizer.draw_frame()
        self.set_status("Theme: " + name.lower() + ".")

    def cycle_style(self):
        self.visualizer.style = (self.visualizer.style + 1) % len(STYLES)
        name = STYLES[self.visualizer.style]
        self.style_btn.text = "STYLE: " + name
        self.visualizer.draw_frame()
        if self.visualizer.scene != 0:
            self.set_status("Style: " + name.lower() + ". Set SCENE to STYLE to see it.")
        else:
            self.set_status("Visualizer style: " + name.lower() + ".")

    def cycle_scene(self):
        self.visualizer.scene = (self.visualizer.scene + 1) % len(SCENES)
        name = SCENES[self.visualizer.scene]
        self.scene_btn.text = "SCENE: " + name
        self.visualizer.stars = []
        self.visualizer.draw_frame()
        self.set_status("Scene: " + name.lower() + ".")

    def cycle_sleep(self):
        self.sleep_index = (self.sleep_index + 1) % len(SLEEP_OPTIONS)
        if self.sleep_event:
            self.sleep_event.cancel()
            self.sleep_event = None
        minutes = SLEEP_OPTIONS[self.sleep_index]
        if minutes:
            self.sleep_event = Clock.schedule_once(self._sleep_fire, minutes * 60)
            self.sleep_btn.text = "SLEEP %dm" % minutes
            self.set_status("Playback will pause in %d minutes." % minutes)
        else:
            self.sleep_btn.text = "SLEEP OFF"
            self.set_status("Sleep timer off.")

    def _sleep_fire(self, dt):
        self.sleep_event = None
        self.sleep_index = 0
        self.sleep_btn.text = "SLEEP OFF"
        self.visualizer.pause()
        self.set_status("Sleep timer ended. Paused.")

    # ----- Snapshot -----

    def snapshot(self):
        try:
            folder = data_path("pulse_snaps")
            os.makedirs(folder, exist_ok=True)
            name = time.strftime("pulse_%Y%m%d_%H%M%S.png")
            Window.export_to_png(os.path.join(folder, name))
            self.set_status("Screenshot saved in PULSE's storage folder.")
        except Exception as exc:
            self.set_status("Could not save screenshot: " + str(exc))

    # ----- Wallpaper -----

    def open_wallpaper(self):
        start = PICTURE_ROOT if os.path.isdir(PICTURE_ROOT) else (DATA_DIR or ".")
        chooser = FileChooserListView(path=start, filters=IMAGE_FILTERS,
                                      size_hint=(1, 1))
        layout = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(6))
        layout.add_widget(chooser)
        buttons = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(6))
        popup = Popup(title="Choose a wallpaper (JPG or PNG)",
                      content=layout, size_hint=(0.94, 0.9))
        cancel = Button(text="CANCEL")
        default = Button(text="DEFAULT")
        use = Button(text="USE THIS")
        buttons.add_widget(cancel)
        buttons.add_widget(default)
        buttons.add_widget(use)
        layout.add_widget(buttons)

        def use_selected(*_):
            if not chooser.selection:
                self.set_status("Pick an image file first.")
                return
            path = chooser.selection[0]
            self.backdrop.set_image(path)
            save_wallpaper(path)
            popup.dismiss()
            self.set_status("Wallpaper set.")

        def use_default(*_):
            self.backdrop.set_image(None)
            save_wallpaper("")
            popup.dismiss()
            self.set_status("Back to the default gradient.")

        cancel.bind(on_release=popup.dismiss)
        default.bind(on_release=use_default)
        use.bind(on_release=use_selected)
        popup.open()

    # ----- Seek bar and skipping -----

    def _seek_touch_down(self, slider, touch):
        if slider.collide_point(*touch.pos):
            self.seeking = True
        return False

    def _seek_touch_up(self, slider, touch):
        if self.seeking and slider.collide_point(*touch.pos):
            self.seeking = False
            total = self.visualizer.duration()
            if total > 0:
                self.visualizer.seek_to(slider.value / slider.max * total)
                self.update_lyrics(0)
        else:
            self.seeking = False
        return False

    def skip(self, delta):
        if not self.visualizer.sound:
            self.set_status("Pick a song from the LIBRARY first.")
            return
        self.visualizer.seek_to(self.visualizer.current_position() + delta)
        self.update_lyrics(0)
        self.set_status("Jumped to %s." % fmt_time(self.visualizer.current_position()))

    # ----- Queue -----

    def step(self, direction):
        n = len(self.queue)
        if n == 0:
            return False
        if self.shuffle_on and n > 1:
            choices = [i for i in range(n) if i != self.queue_index]
            new = random.choice(choices)
        else:
            new = self.queue_index + direction
            if new < 0 or new >= n:
                if self.repeat_mode == 2:
                    new %= n
                else:
                    return False
        self.play_queue_index(new)
        return True

    def play_queue_index(self, index):
        self.queue_index = index
        self.load_track(self.queue[index], autoplay=True)

    def next_track(self):
        if not self.queue:
            self.set_status("Pick a song from the LIBRARY first.")
        elif not self.step(1):
            self.set_status("End of the list.")

    def prev_track(self):
        if not self.queue:
            self.set_status("Pick a song from the LIBRARY first.")
        elif not self.step(-1):
            self.set_status("Start of the list.")

    def track_finished(self):
        if self.repeat_mode == 1:
            self.visualizer.seek_to(0)
            self.visualizer.play()
            self.set_status("Repeating this song.")
            return
        if self.step(1):
            return
        self.set_status("Finished. Press PLAY to replay.")

    # ----- Library -----

    def open_library(self):
        if self.library is None:
            self.set_status("Still scanning your phone. Try again in a moment.")
            return
        if not self.library:
            self.set_status("No MP3 or WAV files found in Music, Download or Documents.")
            return

        state = {"favs_only": False}

        search = TextInput(hint_text="Type to filter songs", multiline=False,
                           size_hint_y=None, height=dp(46))
        filter_btn = Button(text="SHOW: ALL SONGS", size_hint_y=None, height=dp(40),
                            font_size="12sp", background_normal="",
                            background_color=(0.22, 0.16, 0.36, 0.95))
        listbox = GridLayout(cols=1, size_hint_y=None, spacing=dp(4))
        listbox.bind(minimum_height=listbox.setter("height"))
        scroll = ScrollView(size_hint=(1, 1), do_scroll_x=False, do_scroll_y=True,
                            scroll_type=["bars", "content"], bar_width=dp(16),
                            bar_color=(0.6, 0.5, 1, 0.9),
                            bar_inactive_color=(0.6, 0.5, 1, 0.4))
        scroll.add_widget(listbox)

        layout = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(6))
        layout.add_widget(search)
        layout.add_widget(filter_btn)
        layout.add_widget(scroll)

        popup = Popup(title="Library (%d songs)" % len(self.library),
                      content=layout, size_hint=(0.94, 0.9))

        def toggle_filter(*_):
            state["favs_only"] = not state["favs_only"]
            filter_btn.text = "SHOW: FAVOURITES" if state["favs_only"] else "SHOW: ALL SONGS"
            fill()

        def toggle_fav(path):
            if path in self.favs:
                self.favs.discard(path)
            else:
                self.favs.add(path)
            save_favs(self.favs)
            fill()

        def fill(*_):
            listbox.clear_widgets()
            query = search.text.strip().lower()
            base = [t for t in self.library
                    if not state["favs_only"] or t["path"] in self.favs]
            shown = [t for t in base if query in t["title"].lower()]
            if not shown:
                listbox.add_widget(Label(text="No songs match.",
                                         size_hint_y=None, height=dp(40)))
            for i, track in enumerate(shown[:300]):
                row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(4))
                label = track["title"] + ("   [LRC]" if track["lrc"] else "")
                item = Button(text=label, font_size="13sp", halign="left",
                              background_normal="",
                              background_color=(0.16, 0.13, 0.27, 1))
                item.bind(on_release=lambda _b, idx=i, lst=shown:
                          self.play_from_list(lst, idx, popup))
                is_fav = track["path"] in self.favs
                star = Button(text="FAV" if is_fav else "+ FAV", size_hint_x=None,
                              width=dp(78), font_size="11sp", background_normal="",
                              background_color=(0.55, 0.42, 0.1, 1) if is_fav
                              else (0.16, 0.13, 0.27, 1))
                star.bind(on_release=lambda _b, p=track["path"]: toggle_fav(p))
                row.add_widget(item)
                row.add_widget(star)
                listbox.add_widget(row)

        search.bind(text=fill)
        filter_btn.bind(on_release=toggle_filter)
        fill()
        popup.open()

    def play_from_list(self, lst, index, popup):
        self.queue = list(lst)
        self.queue_index = index
        self.load_track(lst[index], popup=popup, autoplay=True)

    def load_track(self, track, popup=None, autoplay=False):
        try:
            self.set_status("Loading and analyzing audio...")
            samples, rate = decode_audio(track["path"])
            sound = SoundLoader.load(track["path"])
            if sound is None:
                raise RuntimeError("This phone could not open the file.")

            self.current_track = track
            self.visualizer.set_track(track["path"], samples, rate, sound)
            self.track_label.text = track["title"]
            self.seek_slider.value = 0
            self.time_total.text = fmt_time(self.visualizer.duration())
            self.time_now.text = "00:00"
            self._show_art(track["path"])

            self.lyric_times, self.lyric_texts = [], []
            self.lyric_now.text = ""
            self.lyric_next.text = ""

            if track["lrc"]:
                self._apply_lrc_lines(parse_lrc_file(track["lrc"]))
                self.set_status("Lyrics are synced.")
            else:
                self.set_status("Looking up lyrics online...")
                self.fetch_lyrics_now()

            if popup:
                popup.dismiss()
            if autoplay:
                self.visualizer.play()
        except Exception as exc:
            self.set_status("Could not load file: " + str(exc))

    def _show_art(self, audio_path):
        cover = find_cover(os.path.dirname(audio_path))
        if cover:
            self.art.source = cover
            self.art.height = dp(110)
        else:
            self.art.source = ""
            self.art.height = 0

    # ----- Lyrics -----

    def _apply_lrc_lines(self, lines):
        self.lyric_times = [t for t, _ in lines]
        self.lyric_texts = [x for _, x in lines]
        self.update_lyrics(0)

    def fetch_lyrics_now(self):
        track = self.current_track
        if not track:
            self.set_status("Pick a song from the LIBRARY first.")
            return
        self.set_status("Looking up synced lyrics online...")
        duration = self.visualizer.duration()
        threading.Thread(target=self._lyrics_worker,
                         args=(track, duration), daemon=True).start()

    def _lyrics_worker(self, track, duration):
        lrc_text = fetch_synced_lyrics(track["title"], duration)
        if not lrc_text:
            Clock.schedule_once(lambda dt: self.set_status(
                "No synced lyrics found online. Use SYNC to time your own."))
            return
        lrc_path = os.path.splitext(track["path"])[0] + ".lrc"
        try:
            with open(lrc_path, "w", encoding="utf-8") as f:
                f.write(lrc_text)
            track["lrc"] = lrc_path
            saved = True
        except OSError:
            saved = False
        lines = parse_lrc_text(lrc_text)

        def apply(dt):
            if self.current_track is track:
                self._apply_lrc_lines(lines)
                self.set_status("Synced lyrics found and saved." if saved
                                else "Lyrics found, but could not save the .lrc file.")
        Clock.schedule_once(apply)

    def open_sync(self):
        track = self.current_track
        if not track:
            self.set_status("Pick a song from the LIBRARY first.")
            return

        state = {"lines": [], "stamps": [], "index": 0}

        layout = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(8))
        popup = Popup(title="Sync lyrics: " + track["title"],
                      content=layout, size_hint=(0.94, 0.94))

        text_in = TextInput(hint_text="Paste your lyrics here, one line per lyric",
                            multiline=True, size_hint_y=0.35)
        prompt = Label(text="Paste lyrics, then press START. Tap TAP as each line begins.",
                       font_size="16sp", halign="center", valign="middle",
                       color=(1, 1, 1, 1))
        prompt.bind(size=lambda w, s: setattr(w, "text_size", (s[0], None)))

        def show():
            i = state["index"]
            if i < len(state["lines"]):
                prompt.text = "NOW: " + state["lines"][i]
            else:
                prompt.text = "All lines timed. Press SAVE."

        def start(*_):
            lines = [l.strip() for l in text_in.text.splitlines() if l.strip()]
            if not lines:
                prompt.text = "Paste some lyrics first."
                return
            state["lines"] = lines
            state["stamps"] = []
            state["index"] = 0
            self.visualizer.seek_to(0)
            self.visualizer.play()
            show()

        def tap(*_):
            if state["index"] >= len(state["lines"]):
                return
            state["stamps"].append(self.visualizer.current_position())
            state["index"] += 1
            show()

        def undo(*_):
            if state["stamps"]:
                state["stamps"].pop()
                state["index"] -= 1
                show()

        def play_pause(*_):
            if self.visualizer.is_playing:
                self.visualizer.pause()
            else:
                self.visualizer.play()

        def save(*_):
            if not state["stamps"]:
                prompt.text = "Tap at least one line before saving."
                return
            n = len(state["stamps"])
            body = "\n".join(lrc_stamp(t) + line for t, line in
                             zip(state["stamps"], state["lines"][:n])) + "\n"
            lrc_path = os.path.splitext(track["path"])[0] + ".lrc"
            try:
                with open(lrc_path, "w", encoding="utf-8") as f:
                    f.write(body)
            except OSError as exc:
                prompt.text = "Could not save: " + str(exc)
                return
            track["lrc"] = lrc_path
            if self.current_track is track:
                self._apply_lrc_lines(parse_lrc_text(body))
            popup.dismiss()
            self.set_status("Saved %d synced lines." % n)

        row1 = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(6))
        for text, cb in (("START", start), ("PLAY/PAUSE", play_pause)):
            b = Button(text=text, background_normal="",
                       background_color=(0.22, 0.16, 0.36, 0.95))
            b.bind(on_release=cb)
            row1.add_widget(b)

        tap_btn = Button(text="TAP  (line starts now)", size_hint_y=0.3,
                         background_normal="", background_color=(0.45, 0.3, 0.7, 1),
                         font_size="18sp")
        tap_btn.bind(on_release=tap)

        row2 = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(6))
        for text, cb in (("UNDO", undo), ("SAVE .LRC", save), ("CLOSE", popup.dismiss)):
            b = Button(text=text, background_normal="",
                       background_color=(0.22, 0.16, 0.36, 0.95))
            b.bind(on_release=cb)
            row2.add_widget(b)

        layout.add_widget(text_in)
        layout.add_widget(row1)
        layout.add_widget(prompt)
        layout.add_widget(tap_btn)
        layout.add_widget(row2)
        popup.open()

    def update_lyrics(self, dt):
        if not self.lyric_times:
            return
        pos = self.visualizer.current_position() if self.visualizer.sound else 0.0
        idx = bisect.bisect_right(self.lyric_times, pos) - 1
        now = self.lyric_texts[idx] if idx >= 0 else ""
        nxt = self.lyric_texts[idx + 1] if idx + 1 < len(self.lyric_texts) else ""
        if self.lyric_now.text != now:
            self.lyric_now.text = now
        if self.lyric_next.text != nxt:
            self.lyric_next.text = nxt

    # ----- Transport -----

    def play_track(self):
        if not self.visualizer.sound:
            self.set_status("Pick a song from the LIBRARY first.")
            return
        self.visualizer.play()
        self.set_status("Playing.")

    def pause_track(self):
        self.visualizer.pause()
        self.set_status("Paused.")

    def stop_track(self):
        self.visualizer.stop()
        self.set_status("Stopped.")

    def update_track_info(self, dt):
        if not self.visualizer.sound:
            return
        total = self.visualizer.duration()
        pos = min(self.visualizer.current_position(), total)
        self.time_now.text = fmt_time(pos)
        self.time_total.text = fmt_time(total)
        if not self.seeking and total > 0:
            self.seek_slider.value = pos / total * self.seek_slider.max
        if self.visualizer.is_playing:
            self.track_label.text = "%s   %s / %s" % (
                self.visualizer.song_title, fmt_time(pos), fmt_time(total))


if __name__ == "__main__":
    PulseApp().run()
