#!/usr/bin/env python3
"""
Signal Tuner - Model 100 (Python / pygame edition)

The intro text shows for 8 seconds (INTRO_SECONDS), then the game begins.
Turn the two rotary encoders to line your wave up with the amber target wave.
Each wave is solved when AMPLITUDE and FREQUENCY are both within a small range of
the target (AMP_TOLERANCE / FREQ_TOLERANCE, in 0.1 steps). Hold it for a beat
(GREEN_DELAY) and the screen turns green; 2 s later the game moves on to the next
wave by itself. Moving out of range at any point resets the timers.

Controls
  Rotary encoders : amplitude (GPIO 17/18) and frequency (GPIO 27/21)
  Keyboard        : Up/Down = amplitude, Left/Right = frequency (0.1 steps)
                    1 / 2 / 3 = sine / square / saw
                    Enter or Space = restart (on the final screen)
                    Esc or Q = quit
  Touch / mouse   : ignored

Setup (Raspberry Pi OS)
  sudo apt install python3-pygame python3-gpiozero
  (RotaryEncoder needs gpiozero 2.0+;  pip install -U gpiozero  if it is missing)

Optional: drop VT323-Regular.ttf (Google Fonts) next to this script for the
terminal look. Without it a system monospace font is used.
"""
import math
import os
import random
import signal
import sys
import time
from collections import deque

# Standby mode (used by launch.py): load everything and show a black screen, then wait
# for SIGUSR2 to start the intro. The handler is installed before the slow imports so an
# early signal can never kill the process (SIGUSR2's default action is to terminate).
START_REQUESTED = False


def _on_start_signal(signum, frame):
    global START_REQUESTED
    START_REQUESTED = True


signal.signal(signal.SIGUSR2, _on_start_signal)

import pygame

# ============================== CONFIG ==============================
FULLSCREEN = True          # launches full screen at the display's native resolution
SCREEN_W, SCREEN_H = 800, 480   # window size, used only when FULLSCREEN = False
FPS = 30

# Encoder pins (a, b). If a knob turns the wrong way, swap its two pins.
AMP_PINS = (17, 18)
FREQ_PINS = (27, 21)

# 3-position rotary selector switch for the wave type (BCM pin numbers).
# Wire the switch's COMMON pin to GND and each position's pin to the GPIO below.
# Swap the numbers if a position selects the wrong wave. None = position unused.
# These avoid the encoder pins (17/18/27/21), the launcher microswitch (24),
# the MOSFET outputs (13/26) and I2C (2/3) used by the other scripts.
SHAPE_SWITCH_PINS = {"sine": 5, "square": 6, "saw": 16}
ENCODER_BOUNCE = 0.002    # seconds; filters contact bounce on the encoders (raise to 0.005 if still noisy)
RESTART_BUTTON_PIN = None  # optional button (to GND) that restarts from the final screen

# Look and feel
SCROLL_SPEED = 0.03      # screen-widths per second (0 = frozen trace)
NOISE = 0.4              # px of vertical fuzz on the beam
WOBBLE = 0.005           # slow analog amplitude / baseline drift
SMOOTHING = 14.0         # how quickly the drawn wave eases to the knob value (per second; higher = snappier)
FADE = 0.50              # phosphor decay per frame (lower = longer afterglow)
ALIGN_THRESHOLD = 0.35   # px (at 10 px per amp unit); smaller = stricter
GREEN_DELAY = 0.8        # a match must be held this long before the screen turns green
                         # (so sweeping a knob past the answer can't reveal it)
HOLD_SECONDS = 2.0       # how long the green screen stays up before the next wave loads
# How close the knobs must be to the target to count as solved, in 0.1 steps.
# 0 = exact, 1 = within +/-0.1, 2 = within +/-0.2, ...
AMP_TOLERANCE = 0
FREQ_TOLERANCE = 0
# When True, a solved wave locks exactly onto the target. False leaves your wave where
# the knobs put it (the final diagnostics always list the true target values either way).
SNAP_ON_MATCH = False
INTRO_SECONDS = 8.0      # how long the SIGNAL LOST text stays up before the game begins
DIV_X, DIV_Y = 10, 8     # graticule divisions

# (shape, amplitude in 0.1 steps, frequency in 0.1 steps)  -> 35 = 3.5
LEVELS = [("sine", 34, 42), ("square", 97, 26), ("saw", 77, 60)]
SHAPES = ("sine", "square", "saw")
MAX_STEPS = 99  # 9.9

# Colors
BEIGE = (221, 208, 171)
PANEL = (231, 220, 192)
INK = (42, 33, 23)
MUTED = (110, 95, 70)
CYAN = (95, 232, 255)
CYAN_CORE = (220, 252, 255)
CYAN_TEXT = (127, 240, 255)
AMBER = (255, 178, 56)
AMBER_CORE = (255, 240, 205)
GREEN = (61, 255, 158)
GREEN_CORE = (230, 255, 240)

STATE_START, STATE_PLAY, STATE_WON, STATE_STANDBY = range(4)


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def lerp_color(a, b, k):
    return tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3))


# ============================== HARDWARE ==============================
class Hardware:
    """Rotary encoders (and optional switches) via gpiozero."""

    def __init__(self):
        self.hw_available = False
        self.amp_enc = None
        self.freq_enc = None
        self.buttons = []
        self.shape_inputs = {}  # shape name -> gpiozero Button, one per switch position
        self.events = deque()  # 'next'
        try:
            from gpiozero import RotaryEncoder

            # Amplitude: GPIO 17 & 18
            self.amp_enc = RotaryEncoder(a=AMP_PINS[0], b=AMP_PINS[1], wrap=False, max_steps=200,
                                         bounce_time=ENCODER_BOUNCE)
            self.amp_enc.steps = 50  # Starts at 5.0
            # Frequency: GPIO 27 & 21
            self.freq_enc = RotaryEncoder(a=FREQ_PINS[0], b=FREQ_PINS[1], wrap=False, max_steps=200,
                                          bounce_time=ENCODER_BOUNCE)
            self.freq_enc.steps = 50  # Starts at 5.0
            self.hw_available = True
        except Exception as e:
            print(f"Hardware init error: {e}")
            self.hw_available = False
            return

        try:
            from gpiozero import Button

            if RESTART_BUTTON_PIN is not None:
                b = Button(RESTART_BUTTON_PIN)
                b.when_pressed = lambda: self.events.append("next")
                self.buttons.append(b)
            # A rotary selector holds its position, so read its level instead of
            # waiting for a press event. Internal pull-ups; the active position is
            # the one connected to the common (GND) pin.
            for shape, pin in SHAPE_SWITCH_PINS.items():
                if pin is not None:
                    self.shape_inputs[shape] = Button(pin, pull_up=True, bounce_time=0.02)
        except Exception as e:
            print(f"Switch init error: {e}")

    def read_shape(self):
        """Wave type the selector switch is set to, or None between positions."""
        for shape, button in self.shape_inputs.items():
            if button.is_pressed:
                return shape
        return None

    def read(self):
        """Return (amp_steps, freq_steps) clamped to 0..99, or None."""
        if not self.hw_available:
            return None
        out = []
        for enc in (self.amp_enc, self.freq_enc):
            s = enc.steps
            c = clamp(s, 0, MAX_STEPS)
            if c != s:
                enc.steps = c  # stop the knob "winding up" past the ends
            out.append(c)
        return tuple(out)

    def set_values(self, amp_steps, freq_steps):
        if self.hw_available:
            self.amp_enc.steps = amp_steps
            self.freq_enc.steps = freq_steps


# ============================== WAVE MATH ==============================
def wave_val(shape, amp, freq, px, w, t, amp_px):
    """Wave height in pixels at column px. amp/freq are 0..9.9 values."""
    visual_freq = 1.0 + (freq / 9.9) * 3.0
    cycles = 3.0 * visual_freq
    # Traveling wave: phase = k * (x - v*t) -> same screen speed for every freq
    phase = cycles * (px / w - t * SCROLL_SPEED)
    pos = phase - math.floor(phase)
    if shape == "sine":
        v = math.sin(pos * 2 * math.pi)
    elif shape == "square":
        v = 1.0 if pos < 0.5 else -1.0
    else:
        v = pos * 2.0 - 1.0
    return v * amp * amp_px


# ============================== GAME ==============================
class Game:
    def __init__(self):
        pygame.init()
        pygame.display.set_caption("Signal Tuner - Model 100")
        if FULLSCREEN:
            # (0, 0) = use the display's current resolution
            self.screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
        else:
            self.screen = pygame.display.set_mode((SCREEN_W, SCREEN_H))
        screen_w, screen_h = self.screen.get_size()
        if FULLSCREEN:
            pygame.mouse.set_visible(False)
        pygame.key.set_repeat(300, 40)
        self.clock = pygame.time.Clock()

        # ---- layout ----
        # The scope fills the whole display: no bezel, no panel, no on-screen controls.
        self.crt = pygame.Rect(0, 0, screen_w, screen_h)
        self.amp_px = self.crt.h / 28.0  # pixels per amp unit (9.9 stays on screen)
        cw, ch = self.crt.size

        # ---- fonts ----
        self.vt = os.path.exists(self._font_path())
        self.f_small = self.font(16)
        self.f_mid = self.font(20)
        self.f_big = self.font(30)
        self.f_bg = self.font(130)
        self.f_bg_label = self.font(20)
        # final screen: large body text that scales with the display height and is
        # shrunk only as far as needed to fit the widest diagnostics line
        sample = f"{'SQUARE':<6} - AMPLITUDE: 9.9  FREQUENCY: 9.9"
        self.f_end_title = self.fit_font(int(self.crt.h * 0.115), "COMMUNICATIONS RESTORED", self.crt.w * 0.92)
        self.f_end_body = self.fit_font(int(self.crt.h * 0.095 * 0.9), sample, self.crt.w * 0.92 * 0.9)

        # ---- pre-rendered layers ----
        self.crt_bg = self.make_crt_bg()
        self.graticule = self.make_graticule()
        self.fx = self.make_fx()
        self.hum = self.make_hum()
        self.trace = pygame.Surface(self.crt.size, pygame.SRCALPHA)
        self.scope = pygame.Surface(self.crt.size)
        self.text_cache = {}

        # ---- state ----
        self.hw = Hardware()
        self.t0 = time.time()
        self.intro_start = self.t0
        # Standby (black screen, waiting for SIGUSR2) when launched by launch.py.
        self.state = STATE_STANDBY if os.environ.get("WAVE_MATCH_STANDBY") else STATE_START
        self.shape = "sine"
        self.last_switch_shape = None
        self.amp_steps = 50
        self.freq_steps = 50
        self.disp_amp = 50   # what the screen shows (= knobs, or the target when snapped)
        self.disp_freq = 50
        self.vis_amp = 50.0  # eased copies of disp_amp/disp_freq, used only to draw the waves
        self.vis_freq = 50.0
        self.last_update = None
        self.level = 0
        self.results = []
        self.matched = False      # True once the match has been held for GREEN_DELAY
        self.range_start = None   # when the knobs first entered the solve range
        self.in_range = False     # shape, amplitude and frequency all match the target
        self.hold_start = None    # when the screen turned green

    # ---------------- fonts ----------------
    @staticmethod
    def _font_path():
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "VT323-Regular.ttf")

    def font(self, size):
        if self.vt:
            return pygame.font.Font(self._font_path(), size)
        # VT323 runs small; shrink sizes for the fallback font
        return pygame.font.SysFont("dejavusansmono,liberationmono,couriernew,monospace",
                                   max(8, int(size * 0.72)), bold=True)

    def fit_font(self, size, text, max_w):
        """Largest font up to `size` that renders `text` within max_w pixels."""
        f = self.font(size)
        while size > 10 and f.size(text)[0] > max_w:
            size -= 1
            f = self.font(size)
        return f

    def blit_text(self, surf, text, font, color, pos, anchor="topleft", glow=None, alpha=255):
        img = font.render(text, True, color)
        if alpha < 255:
            img.set_alpha(alpha)
        rect = img.get_rect(**{anchor: pos})
        if glow:
            g = font.render(text, True, glow)
            g.set_alpha(70)
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2)):
                surf.blit(g, rect.move(dx, dy))
        surf.blit(img, rect)
        return rect

    # ---------------- static layers ----------------
    def make_crt_bg(self):
        w, h = self.crt.size
        bg = pygame.Surface((w, h))
        outer, inner = (2, 10, 16), (11, 47, 67)
        bg.fill(outer)
        steps = 30
        for i in range(steps):
            k = i / (steps - 1)
            s = 1.15 - 0.85 * k
            r = pygame.Rect(0, 0, int(w * s), int(h * s))
            r.center = (w // 2, h // 2)
            pygame.draw.ellipse(bg, lerp_color(outer, inner, k), r)
        return bg

    def make_graticule(self):
        w, h = self.crt.size
        g = pygame.Surface((w, h), pygame.SRCALPHA)
        for c in range(DIV_X + 1):
            x = min(w - 1, round(c / DIV_X * w))
            pygame.draw.line(g, (90, 200, 240, 42), (x, 0), (x, h))
        for r in range(DIV_Y + 1):
            y = min(h - 1, round(r / DIV_Y * h))
            pygame.draw.line(g, (90, 200, 240, 42), (0, y), (w, y))
        cx, cy = w // 2, h // 2
        pygame.draw.line(g, (120, 220, 255, 90), (cx, 0), (cx, h))
        pygame.draw.line(g, (120, 220, 255, 90), (0, cy), (w, cy))
        for i in range(DIV_X * 5 + 1):  # minor ticks along the center axes
            x = min(w - 1, round(i / (DIV_X * 5) * w))
            n = 6 if i % 5 == 0 else 3
            pygame.draw.line(g, (150, 235, 255, 140), (x, cy - n), (x, cy + n))
        for i in range(DIV_Y * 5 + 1):
            y = min(h - 1, round(i / (DIV_Y * 5) * h))
            n = 6 if i % 5 == 0 else 3
            pygame.draw.line(g, (150, 235, 255, 140), (cx - n, y), (cx + n, y))
        return g

    def make_fx(self):
        """Scanlines + vignette."""
        w, h = self.crt.size
        fx = pygame.Surface((w, h), pygame.SRCALPHA)
        for y in range(0, h, 3):
            pygame.draw.line(fx, (0, 0, 0, 50), (0, y), (w, y))
        for i in range(40):
            a = int(150 * (1 - i / 40) ** 2)
            pygame.draw.rect(fx, (0, 0, 0, a), pygame.Rect(i, i, w - 2 * i, h - 2 * i), 2)
        return fx

    def make_hum(self):
        s = pygame.Surface((self.crt.w, 90), pygame.SRCALPHA)
        for i in range(90):
            a = int(14 * math.sin(math.pi * i / 90))
            pygame.draw.line(s, (120, 220, 255, a), (0, i), (self.crt.w, i))
        return s

    # ---------------- input ----------------
    def adjust(self, d_amp=0, d_freq=0):
        self.amp_steps = clamp(self.amp_steps + d_amp, 0, MAX_STEPS)
        self.freq_steps = clamp(self.freq_steps + d_freq, 0, MAX_STEPS)
        self.hw.set_values(self.amp_steps, self.freq_steps)

    def press_primary(self):
        if self.state == STATE_WON:
            self.start()

    def start(self):
        self.state = STATE_PLAY
        self.level = 0
        self.results = []
        self.range_start = None
        self.hold_start = None

    def next_level(self):
        # record the (exactly matched) settings for the final diagnostics
        _, tgt_amp, tgt_freq = LEVELS[self.level]
        self.results.append((self.shape, tgt_amp / 10, tgt_freq / 10))
        self.matched = False
        self.range_start = None
        self.hold_start = None
        self.level += 1
        if self.level >= len(LEVELS):
            self.state = STATE_WON

    def handle_events(self):
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                return False
            if ev.type == pygame.KEYDOWN:
                if ev.key in (pygame.K_ESCAPE, pygame.K_q):
                    return False
                if ev.key == pygame.K_UP:
                    self.adjust(d_amp=1)
                elif ev.key == pygame.K_DOWN:
                    self.adjust(d_amp=-1)
                elif ev.key == pygame.K_RIGHT:
                    self.adjust(d_freq=1)
                elif ev.key == pygame.K_LEFT:
                    self.adjust(d_freq=-1)
                elif ev.key == pygame.K_1:
                    self.shape = "sine"
                elif ev.key == pygame.K_2:
                    self.shape = "square"
                elif ev.key == pygame.K_3:
                    self.shape = "saw"
                elif ev.key in (pygame.K_RETURN, pygame.K_SPACE):
                    self.press_primary()
            # Touch / mouse input is deliberately ignored (it must not restart the game).
        while self.hw.events:
            e = self.hw.events.popleft()
            if e == "next":
                self.press_primary()
        return True

    # ---------------- logic ----------------
    def update(self, now):
        if self.state == STATE_STANDBY:
            if START_REQUESTED:
                self.state = STATE_START
                self.intro_start = now  # the intro text gets its full time on screen
            return
        hw = self.hw.read()
        if hw:
            self.amp_steps, self.freq_steps = hw

        # Selector switch: apply its position at startup and whenever it moves.
        # (Keys 1/2/3 still work; they just get replaced the next time it moves.)
        sw = self.hw.read_shape()
        if sw is not None and sw != self.last_switch_shape:
            self.shape = sw
            self.last_switch_shape = sw

        if self.state == STATE_START and now - self.intro_start >= INTRO_SECONDS:
            self.start()  # intro text has been up long enough
        self.disp_amp, self.disp_freq = self.amp_steps, self.freq_steps
        if self.state != STATE_PLAY:
            self.matched = False
            self.in_range = False
            self.ease_visual(now)
            return
        tgt_shape, tgt_amp, tgt_freq = LEVELS[self.level]
        in_range = (self.shape == tgt_shape
                    and abs(self.amp_steps - tgt_amp) <= AMP_TOLERANCE
                    and abs(self.freq_steps - tgt_freq) <= FREQ_TOLERANCE)
        self.in_range = in_range
        if in_range:
            if self.range_start is None:
                self.range_start = now
            # Only after the beat does the screen react: green numbers, snap to target.
            self.matched = now - self.range_start >= GREEN_DELAY
        else:
            self.range_start = None
            self.matched = False

        if self.matched:
            if SNAP_ON_MATCH:
                self.disp_amp, self.disp_freq = tgt_amp, tgt_freq
            if self.hold_start is None:
                self.hold_start = now
            if now - self.hold_start >= HOLD_SECONDS:
                self.next_level()  # green screen stayed up long enough: move on
        else:
            self.hold_start = None
        self.ease_visual(now)

    def ease_visual(self, now):
        """Glide the drawn wave toward the current value instead of jumping 0.1 at a time."""
        dt = 0.0 if self.last_update is None else now - self.last_update
        self.last_update = now
        k = 1.0 - math.exp(-SMOOTHING * dt)
        self.vis_amp += (self.disp_amp - self.vis_amp) * k
        self.vis_freq += (self.disp_freq - self.vis_freq) * k
        if abs(self.disp_amp - self.vis_amp) < 0.02:
            self.vis_amp = float(self.disp_amp)
        if abs(self.disp_freq - self.vis_freq) < 0.02:
            self.vis_freq = float(self.disp_freq)

    # ---------------- drawing ----------------
    def build_points(self, shape, amp, freq, t, seed):
        w, mid = self.crt.w, self.crt.h / 2
        wobble = 1 + WOBBLE * (0.6 * math.sin(t * 1.7 + seed) + 0.4 * math.sin(t * 4.3 + seed * 2))
        drift = WOBBLE * 40 * math.sin(t * 0.9 + seed)
        jump = amp * self.amp_px
        pts = []
        prev = None
        prev_y = 0.0
        for px in range(0, w + 1):
            clean = mid + drift - wave_val(shape, amp * wobble, freq, px, w, t, self.amp_px)
            y = clean + random.uniform(-0.5, 0.5) * NOISE
            if prev is not None and shape != "sine" and abs(clean - prev) > jump:
                pts.append((px, prev_y))  # square/saw jumps become vertical edges
            pts.append((px, y))
            prev, prev_y = clean, y
        return pts

    def align_runs(self, t, tgt):
        """Stretches where your wave and the target coincide."""
        w, mid = self.crt.w, self.crt.h / 2
        thr = ALIGN_THRESHOLD * self.amp_px / 10.0
        ua, uf = self.vis_amp / 10, self.vis_freq / 10
        runs, run = [], []
        for px in range(0, w + 1):
            vt = wave_val(tgt[0], tgt[1] / 10, tgt[2] / 10, px, w, t, self.amp_px)
            vu = wave_val(self.shape, ua, uf, px, w, t, self.amp_px)
            if abs(vt - vu) < thr:
                run.append((px, mid - vu))
            elif run:
                runs.append(run)
                run = []
        if run:
            runs.append(run)
        return runs

    def draw_beam(self, pts, rgb, core):
        if len(pts) < 2:
            return
        pygame.draw.lines(self.trace, (*rgb, 38), False, pts, 8)
        pygame.draw.lines(self.trace, (*rgb, 95), False, pts, 4)
        pygame.draw.lines(self.trace, (*core, 255), False, pts, 2)

    def bg_number(self, text, color, alpha):
        key = (text, color, alpha)
        img = self.text_cache.get(key)
        if img is None:
            img = self.f_bg.render(text, True, color)
            img.set_alpha(alpha)
            self.text_cache[key] = img
        return img

    def draw_scope(self, t):
        sc = self.scope
        w, h = self.crt.size
        sc.blit(self.crt_bg, (0, 0))
        sc.blit(self.graticule, (0, 0))

        playing = self.state == STATE_PLAY

        # big background values (green when matched)
        if playing:
            col, alpha = (GREEN, 97) if self.matched else (CYAN, 41)
            for frac, label, steps in ((0.25, "AMP", self.disp_amp), (0.75, "FREQ", self.disp_freq)):
                cx = int(w * frac)
                num = self.bg_number(f"{steps / 10:.1f}", col, alpha)
                sc.blit(num, num.get_rect(center=(cx, h // 2 + 8)))
                lab = self.f_bg_label.render(label, True, col)
                lab.set_alpha(alpha)
                sc.blit(lab, lab.get_rect(center=(cx, h // 2 - 56)))

        # phosphor persistence: fade last frame instead of clearing it
        self.trace.fill((0, 0, 0, int(255 * FADE)), special_flags=pygame.BLEND_RGBA_SUB)
        tgt = LEVELS[self.level] if playing else None
        if playing:
            self.draw_beam(self.build_points(tgt[0], tgt[1] / 10, tgt[2] / 10, t, 1.3), AMBER, AMBER_CORE)
        self.draw_beam(self.build_points(self.shape, self.vis_amp / 10, self.vis_freq / 10, t, 0.0),
                       CYAN, CYAN_CORE)
        if playing and self.in_range:  # green only when the settings are actually correct
            for run in self.align_runs(t, tgt):
                if len(run) >= 2:
                    self.draw_beam(run, GREEN, GREEN_CORE)
                else:
                    x, y = run[0]
                    pygame.draw.circle(self.trace, (*GREEN, 120), (x, int(y)), 4)
                    pygame.draw.circle(self.trace, (*GREEN_CORE, 255), (x, int(y)), 2)
        sc.blit(self.trace, (0, 0))

        # on-screen text
        if playing:
            self.blit_text(sc, f"{self.shape.upper()}   AMP {self.disp_amp / 10:.1f}   FREQ {self.disp_freq / 10:.1f}",
                           self.f_small, CYAN_TEXT, (12, 8), glow=CYAN)
            if not self.hw.hw_available:
                self.blit_text(sc, "KEYBOARD MODE", self.f_small, CYAN_TEXT, (w - 12, 8),
                               "topright", alpha=120)
            r = self.blit_text(sc, "CH1 TARGET", self.f_small, AMBER, (12, h - 8), "bottomleft", glow=AMBER)
            self.blit_text(sc, "CH2 SIGNAL", self.f_small, CYAN_TEXT, (r.right + 16, h - 8), "bottomleft", glow=CYAN)
        self.blit_text(sc, "2 V/DIV   0.5 ms/DIV", self.f_small, CYAN_TEXT, (w - 12, h - 8),
                       "bottomright", alpha=150)

        # glass: scanlines, vignette, slow rolling hum bar
        sc.blit(self.fx, (0, 0))
        sc.blit(self.hum, (0, (t * (h + 90) / 7.0) % (h + 90) - 90))

        # start / win overlay
        if self.state != STATE_PLAY:
            ov = pygame.Surface((w, h), pygame.SRCALPHA)
            ov.fill((2, 10, 16, 224))
            sc.blit(ov, (0, 0))
            if self.state == STATE_START:
                self.blit_text(sc, "SIGNAL LOST", self.f_big, CYAN_TEXT, (w // 2, h // 2 - 22), "center", glow=CYAN)
                self.blit_text(sc, "ALIGN THE WAVES TO REESTABLISH COMMUNICATIONS.", self.f_small,
                               CYAN_TEXT, (w // 2, h // 2 + 20), "center", glow=CYAN)
            else:
                self.draw_final(sc, w, h)

        self.screen.blit(sc, self.crt.topleft)

    def wrap_text(self, text, font, max_w):
        """Greedy word-wrap into lines no wider than max_w."""
        out, cur = [], ""
        for word in text.split():
            trial = (cur + " " + word).strip()
            if cur and font.size(trial)[0] > max_w:
                out.append(cur)
                cur = word
            else:
                cur = trial
        return out + ([cur] if cur else [])

    def draw_final(self, sc, w, h):
        """Final screen: title and keypad prompt in the big font, the rest 10% smaller."""
        ft, fb = self.f_end_title, self.f_end_body
        lh = fb.get_linesize()
        lines = [f"{shape.upper():<6} - AMPLITUDE: {a:.1f}  FREQUENCY: {f:.1f}"
                 for shape, a, f in self.results]
        prompt = self.wrap_text("PLEASE ENTER VARIABLES ON THE KEYPAD FOLLOWED BY #", ft, w * 0.92)
        gap = lh * 0.6
        total = (ft.get_linesize() + lh * 0.3 + lh + gap
                 + lh * (1 + len(lines)) + gap + ft.get_linesize() * len(prompt))
        y = max(6, (h - total) / 2)
        r = self.blit_text(sc, "COMMUNICATIONS RESTORED", ft, GREEN, (w // 2, y), "midtop", glow=GREEN)
        r = self.blit_text(sc, "ALL THREE SIGNALS SYNCHRONIZED", fb, GREEN,
                           (w // 2, r.bottom + lh * 0.3), "midtop", glow=GREEN)
        x = (w - max([fb.size(line)[0] for line in lines] + [0])) // 2  # monospace: columns line up
        y = r.bottom + gap
        self.blit_text(sc, "WAVE DIAGNOSTICS:", fb, CYAN_TEXT, (x, y), glow=CYAN)
        for line in lines:
            y += lh
            self.blit_text(sc, line, fb, CYAN_TEXT, (x, y), glow=CYAN)
        y += lh + gap
        for line in prompt:
            r = self.blit_text(sc, line, ft, GREEN, (w // 2, y), "midtop", glow=GREEN)
            y = r.top + ft.get_linesize()

    def draw(self, t):
        if self.state == STATE_STANDBY:
            self.screen.fill((0, 0, 0))
            pygame.display.flip()
            return
        # The scope is the whole display: no bezel, header, knobs or panel.
        self.draw_scope(t)
        pygame.display.flip()

    def run(self):
        running = True
        first_frame = True
        while running:
            now = time.time()
            running = self.handle_events()
            self.update(now)
            self.draw(now - self.t0)
            if first_frame:
                first_frame = False
                ready = os.environ.get("WAVE_MATCH_READY_FILE")
                if ready:  # tell the launcher it can turn the display on now
                    try:
                        open(ready, "w").close()
                    except OSError:
                        pass
            self.clock.tick(FPS)
        pygame.quit()


if __name__ == "__main__":
    try:
        Game().run()
    except KeyboardInterrupt:
        pygame.quit()
        sys.exit(0)
