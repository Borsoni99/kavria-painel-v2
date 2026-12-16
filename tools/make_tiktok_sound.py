"""Gera o som de venda do TikTok Shop (toque original da Kavria, não é o som oficial do TikTok).

Dois graves curtos e um arpejo com eco "glitch". Uso: python tools/make_tiktok_sound.py
"""
import math
import random
import struct
import wave
from pathlib import Path

RATE = 32000
OUT = Path(__file__).resolve().parent.parent / "frontend/src/assets/sounds/tiktok.wav"
buf = [0.0] * int(RATE * 1.9)
random.seed(7)


def add(start: float, length: float, fn) -> None:
    i0 = int(start * RATE)
    for i in range(int(length * RATE)):
        if i0 + i < len(buf):
            buf[i0 + i] += fn(i / RATE)


def boom(start: float, gain: float) -> None:
    # grave com queda de frequência (150 -> 52 Hz) e um estalo no ataque
    def f(t):
        phase = 2 * math.pi * (52 * t + (98 / 28) * (1 - math.exp(-28 * t)))
        click = random.uniform(-1, 1) * math.exp(-t * 260) * 0.35
        return gain * (math.tanh(1.8 * math.sin(phase)) * math.exp(-t * 8) + click)
    add(start, 0.45, f)


def pluck(start: float, freq: float, gain: float, decay: float = 7.0) -> None:
    def f(t):
        w = 2 * math.pi * freq * t
        tone = math.sin(w) + 0.45 * math.sin(2 * w) + 0.22 * math.sin(3.01 * w)
        return gain * tone * math.exp(-t * decay) * min(1.0, t / 0.004)
    add(start, 0.8, f)


def clap(start: float, gain: float) -> None:
    for k in (0, 0.012, 0.026):
        add(start + k, 0.14, lambda t: gain * random.uniform(-1, 1) * math.exp(-t * 38))


boom(0.0, 0.75)
boom(0.21, 0.6)
clap(0.42, 0.22)
for at, hz in ((0.42, 659.25), (0.53, 783.99), (0.64, 987.77), (0.80, 1318.51)):  # mi, sol, si, mi
    pluck(at, hz, 0.30)
    pluck(at + 0.16, hz, 0.10)  # eco
boom(0.80, 0.6)
pluck(0.80, 329.63, 0.22, 4.0)

fade = int(0.25 * RATE)
for i in range(fade):
    buf[-1 - i] *= i / fade
peak = max(abs(x) for x in buf)
with wave.open(str(OUT), "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(RATE)
    w.writeframes(b"".join(struct.pack("<h", int(x / peak * 0.89 * 32767)) for x in buf))
print(OUT, OUT.stat().st_size)
