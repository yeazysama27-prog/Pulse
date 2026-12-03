"""
PULSE — first Android/Pydroid prototype
---------------------------------------
Features:
- Load and play a local WAV file
- Analyze the playing audio with an FFT
- Draw a live frequency spectrum and bass-reactive particles
- Adapt the visual colours to the song's spectral character
- Resume from the paused position and stop cleanly at the end of a track

Requirements in Pydroid 3:
1. Install the Pydroid repository plugin (if prompted).
2. Install Kivy and NumPy from Pydroid's Pip interface.
3. Save this file as pulse.py and run it.

Prototype limitation:
- WAV files are supported in this first build for dependable decoding.
- Resuming mid-song relies on the audio backend supporting seek().
  If it does not, playback restarts from the beginning and the
  position display is reset to match.
- Lyrics, MP3/streaming integrations, and microphone/system-audio capture
  are planned for later phases.
"""

import os
import math
import wave
import time
import numpy as np

from kivy.app import App
from kivy.clock import Clock
from kivy.core.audio import SoundLoader
from kivy.core.window import Window
from kivy.graphics import Color, Rectangle, Line, Ellipse
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.filechooser import FileChooserListView
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.gridlayout import GridLayout
from kivy.uix.scrollview import ScrollView
from kivy.uix.slider import Slider
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget


Window.clearcolor = (0.025, 0.025, 0.045, 1)


def read_wav_mono(path):
    """Read uncompressed PCM WAV audio and return mono float samples + rate."""
    with wave.open(path, "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        frames = wf.getnframes()
        raw = wf.readframes(frames)

    if sample_width == 1:
        data = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
        data = (data - 128.0) / 128.0
    elif sample_width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sample_width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError("This WAV bit depth is not supported. Use 8, 16 or 32-bit PCM WAV.")

    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)

    return data, sample_rate


def find_wav_files(query, root="/storage/emulated/0", limit=100):
    """Walk the phone's storage and return WAV paths whose name contains query."""
    matches = []
    for folder, dirs, files in os.walk(root):
        # Skip hidden folders and Android's app-data folder to keep the search fast.
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "Android"]
        for name in files:
            if name.lower().endswith(".wav") and query in name.lower():
                matches.append(os.path.join(folder, name))
                if len(matches) >= limit:
                    return matches
    return matches


class Visualizer(Widget):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.samples = None
        self.sample_rate = 0
        self.sound = None
        self.started_at = 0.0
        self.paused_at = 0.0
        self.is_playing = False
        self.bars = np.zeros(48, dtype=np.float32)
        self.smooth_bass = 0.0
        self.hue = 0.72
        self.energy = 0.0
        self.song_title = "No track loaded"
        Clock.schedule_interval(self.update_visuals, 1 / 30)

    def set_track(self, path, samples, sample_rate, sound):
        self.samples = samples
        self.sample_rate = sample_rate
        self.sound = sound
        self.song_title = os.path.basename(path)
        self.bars[:] = 0
        self.smooth_bass = 0
        self.paused_at = 0
        self.started_at = time.time()
        self.is_playing = False
        self.draw_frame()

    def duration(self):
        if self.samples is None or self.sample_rate <= 0:
            return 0.0
        return len(self.samples) / float(self.sample_rate)

    def current_position(self):
        # Position is tracked with the wall clock so it stays consistent
        # regardless of what the audio backend reports from get_pos().
        if self.is_playing:
            return max(0.0, time.time() - self.started_at)
        return self.paused_at

    def _seek(self, seconds):
        """Try to seek the loaded sound. Returns False if the backend can't."""
        try:
            self.sound.seek(seconds)
            return True
        except Exception:
            return False

    def play(self):
        if not self.sound:
            return
        try:
            self.sound.play()
        except Exception as exc:
            App.get_running_app().set_status("Playback error: " + str(exc))
            return

        # Resume from the paused point if the backend supports seeking.
        # Otherwise restart from zero so the visuals match the audio.
        if self.paused_at > 0 and not self._seek(self.paused_at):
            self.paused_at = 0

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
        self.bars[:] = 0
        self.draw_frame()

    def finish(self):
        """Called when playback reaches the end of the track."""
        if self.sound:
            self.sound.stop()
        self.is_playing = False
        self.paused_at = 0
        self.bars[:] = 0
        self.smooth_bass = 0
        App.get_running_app().set_status("Finished. Press PLAY to replay.")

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

        # Log-spaced frequency bands give a more musical-looking spectrum.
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

        # Adapt hue: bass-heavy -> violet/magenta; bright -> cyan/blue;
        # mid-rich -> teal/green. Smooth changes to avoid flicker.
        target_hue = (0.78 * bass + 0.48 * mids + 0.53 * highs) % 1.0
        self.hue = (self.hue * 0.94) + (target_hue * 0.06)
        self.smooth_bass = self.smooth_bass * 0.72 + bass * 0.28
        self.energy = float(np.mean(self.bars))

    def draw_frame(self):
        self.canvas.clear()
        w, h = self.size
        if w <= 1 or h <= 1:
            return

        with self.canvas:
            # Dark background
            Color(0.018, 0.018, 0.035, 1)
            Rectangle(pos=self.pos, size=self.size)

            cx, cy = self.x + w * 0.5, self.y + h * 0.46
            pulse = self.smooth_bass
            hue = self.hue

            # Soft radial-style rings
            for ring in range(4):
                radius = min(w, h) * (0.12 + ring * 0.075 + pulse * 0.035)
                Color(*self.hsv(hue + ring * 0.055, 0.72, 0.7 - ring * 0.09, 0.16))
                Line(circle=(cx, cy, radius), width=1.0)

            # Frequency bars around a circular arc
            count = len(self.bars)
            base_radius = min(w, h) * 0.19
            for i, value in enumerate(self.bars):
                angle = math.pi * (0.08 + 0.84 * i / max(1, count - 1))
                length = dp(8) + value * min(w, h) * 0.23
                x1 = cx + math.cos(angle) * base_radius
                y1 = cy + math.sin(angle) * base_radius
                x2 = cx + math.cos(angle) * (base_radius + length)
                y2 = cy + math.sin(angle) * (base_radius + length)
                Color(*self.hsv(hue + i / count * 0.22, 0.78, 0.95, 0.9))
                Line(points=(x1, y1, x2, y2), width=dp(2.0))

            # Bass-reactive orbiting particles
            for i in range(24):
                phase = time.time() * (0.35 + pulse * 1.8) + i * (math.tau / 24)
                orbit = min(w, h) * (0.31 + 0.045 * math.sin(phase * 1.7) + pulse * 0.06)
                px = cx + math.cos(phase) * orbit
                py = cy + math.sin(phase) * orbit * 0.62
                radius = dp(1.5) + pulse * dp(4) + (i % 3) * dp(0.5)
                Color(*self.hsv(hue + i * 0.018, 0.65, 1.0, 0.55 + pulse * 0.4))
                Ellipse(pos=(px - radius, py - radius), size=(radius * 2, radius * 2))

            # Center glow/core
            core = min(w, h) * (0.035 + pulse * 0.035)
            Color(*self.hsv(hue + 0.04, 0.6, 1.0, 0.18))
            Ellipse(pos=(cx - core * 1.8, cy - core * 1.8), size=(core * 3.6, core * 3.6))
            Color(*self.hsv(hue, 0.35, 1.0, 0.95))
            Ellipse(pos=(cx - core, cy - core), size=(core * 2, core * 2))

            # Bottom waveform strip
            strip_y = self.y + h * 0.09
            strip_w = w * 0.82
            left = self.x + (w - strip_w) / 2
            for i, value in enumerate(self.bars):
                x = left + i * strip_w / count
                bh = dp(3) + value * h * 0.065
                Color(*self.hsv(hue + i / count * 0.2, 0.75, 0.95, 0.8))
                Line(points=(x, strip_y - bh / 2, x, strip_y + bh / 2), width=dp(2))

    @staticmethod
    def hsv(h, s, v, a=1.0):
        # Convert HSV to RGB without an extra dependency.
        import colorsys
        r, g, b = colorsys.hsv_to_rgb(h % 1.0, max(0, min(1, s)), max(0, min(1, v)))
        return (r, g, b, a)

    def update_visuals(self, dt):
        if self.is_playing:
            if self.current_position() >= self.duration():
                self.finish()
            else:
                self.analyze()
        self.draw_frame()


class PulseApp(App):
    def build(self):
        self.title = "PULSE"
        root = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(8))

        header = BoxLayout(size_hint_y=None, height=dp(48))
        brand = Label(text="[b]P U L S E[/b]", markup=True, font_size="22sp",
                      color=(0.75, 0.7, 1, 1), halign="left")
        header.add_widget(brand)
        root.add_widget(header)

        self.visualizer = Visualizer()
        root.add_widget(self.visualizer)

        self.track_label = Label(text="No track loaded", size_hint_y=None,
                                 height=dp(28), font_size="13sp",
                                 color=(0.8, 0.82, 0.92, 1), shorten=True)
        root.add_widget(self.track_label)

        controls = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(8))
        self.add_button(controls, "OPEN WAV", self.open_file)
        self.add_button(controls, "PLAY", self.play_track)
        self.add_button(controls, "PAUSE", self.pause_track)
        self.add_button(controls, "STOP", self.stop_track)
        root.add_widget(controls)

        self.status = Label(text="Load a WAV song to begin.", size_hint_y=None,
                            height=dp(28), font_size="11sp",
                            color=(0.55, 0.72, 0.9, 1))
        root.add_widget(self.status)

        Clock.schedule_interval(self.update_track_info, 0.25)
        return root

    def add_button(self, parent, title, callback):
        button = Button(text=title, font_size="11sp",
                        background_normal="", background_color=(0.16, 0.13, 0.27, 1),
                        color=(0.92, 0.9, 1, 1))
        button.bind(on_release=lambda *_: callback())
        parent.add_widget(button)

    def set_status(self, message):
        self.status.text = message

    def open_file(self):
        chooser = FileChooserListView(path="/storage/emulated/0",
                                      filters=["*.wav", "*.WAV"],
                                      size_hint=(1, 1))

        # Search results list (shown only while a search is active)
        results_box = GridLayout(cols=1, size_hint_y=None, spacing=dp(4))
        results_box.bind(minimum_height=results_box.setter("height"))
        results = ScrollView(size_hint=(1, 1))
        results.add_widget(results_box)

        body = BoxLayout(size_hint=(1, 1))
        body.add_widget(chooser)

        def show(widget):
            body.clear_widgets()
            body.add_widget(widget)

        def run_search(*_):
            query = search_input.text.strip().lower()
            if not query:
                show(chooser)
                return
            results_box.clear_widgets()
            matches = find_wav_files(query)
            if not matches:
                results_box.add_widget(Label(text="No WAV files matched that name.",
                                             size_hint_y=None, height=dp(40)))
            for path in matches:
                folder = os.path.dirname(path)
                item = Button(text=os.path.basename(path) + "\n[size=11sp]" + folder + "[/size]",
                              markup=True, size_hint_y=None, height=dp(56),
                              font_size="13sp", halign="left",
                              background_normal="", background_color=(0.16, 0.13, 0.27, 1))
                item.bind(on_release=lambda _btn, p=path: self.load_path(p, popup))
                results_box.add_widget(item)
            show(results)

        search_row = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(6))
        search_input = TextInput(hint_text="Search WAV by name", multiline=False,
                                 size_hint_x=0.7)
        search_btn = Button(text="SEARCH", size_hint_x=0.3)
        search_input.bind(on_text_validate=run_search)
        search_btn.bind(on_release=run_search)
        search_row.add_widget(search_input)
        search_row.add_widget(search_btn)

        layout = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(6))
        layout.add_widget(search_row)
        layout.add_widget(body)

        buttons = BoxLayout(size_hint_y=None, height=dp(46), spacing=dp(6))
        popup = Popup(title="Choose a WAV audio file", content=layout,
                      size_hint=(0.94, 0.88))
        cancel = Button(text="CANCEL")
        load = Button(text="LOAD SELECTED")
        buttons.add_widget(cancel)
        buttons.add_widget(load)
        layout.add_widget(buttons)
        cancel.bind(on_release=popup.dismiss)
        load.bind(on_release=lambda *_: self.load_track(chooser.selection, popup))
        popup.open()

    def load_track(self, selection, popup):
        if not selection:
            self.set_status("Choose a WAV file first.")
            return
        self.load_path(selection[0], popup)

    def load_path(self, path, popup):
        try:
            self.set_status("Loading and analyzing audio...")
            samples, rate = read_wav_mono(path)
            sound = SoundLoader.load(path)
            if sound is None:
                raise RuntimeError("Kivy could not open this WAV file.")
            if self.visualizer.sound:
                self.visualizer.sound.stop()
            self.visualizer.set_track(path, samples, rate, sound)
            self.track_label.text = os.path.basename(path)
            self.set_status("Ready. Press PLAY. Adaptive visuals are enabled.")
            popup.dismiss()
        except Exception as exc:
            self.set_status("Could not load file: " + str(exc))

    def play_track(self):
        if not self.visualizer.sound:
            self.set_status("Open a WAV file first.")
            return
        self.visualizer.play()
        self.set_status("Playing — visuals are reacting to the audio.")

    def pause_track(self):
        self.visualizer.pause()
        self.set_status("Paused.")

    def stop_track(self):
        self.visualizer.stop()
        self.set_status("Stopped.")

    def update_track_info(self, dt):
        if self.visualizer.sound and self.visualizer.is_playing:
            total = self.visualizer.duration()
            pos = min(self.visualizer.current_position(), total)
            self.track_label.text = "%s   %02d:%02d / %02d:%02d" % (
                self.visualizer.song_title,
                int(pos // 60), int(pos % 60),
                int(total // 60), int(total % 60)
            )


if __name__ == "__main__":
    PulseApp().run()
