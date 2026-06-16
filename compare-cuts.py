#!/usr/bin/env python3
"""Find and audition the edits between two versions of the same episode.

Compares the audiothek (DLRK) copy against the "Professor van Dusen" (ARD) copy
of one MP3, aligns them with MFCC + banded DTW, and plays each differing region
back to back (version that *has* the audio, then the version where it was cut)
so you can hear what changed. Waits for a keypress before every clip.

Usage:
    ./compare-cuts.py '68 Professor van Dusen und das Gold von Mexiko.mp3'
    ./compare-cuts.py 22*.mp3                 # shell-expanded basename also works
    ./compare-cuts.py --old DIR --new DIR --buffer 3 '<file.mp3>'

The basename is looked up in both --old and --new directories (defaults:
'audiothek' and 'Professor van Dusen', relative to this script).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy.fftpack import dct  # type: ignore[import-untyped]
from scipy.signal import stft  # type: ignore[import-untyped]

SR = 16000
HOP = 0.1  # seconds per pooled DTW frame
MIN_RUN = 1.5  # ignore edits shorter than this (seconds)


def decode(path: str) -> NDArray[np.float32]:
    """Decode an audio file to mono float32 PCM at SR via ffmpeg."""
    raw: bytes = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def mfcc(x: NDArray[np.float32]) -> NDArray[np.float64]:
    """13-dim MFCC (c1..c13) at 10ms hop."""
    _, _, z = stft(x, SR, nperseg=400, noverlap=240, window="hann", padded=False, boundary=None)
    power: NDArray[np.float64] = np.abs(z) ** 2

    def hz2mel(h: float) -> float:
        return 2595.0 * float(np.log10(1 + h / 700))

    def mel2hz(m: NDArray[np.float64]) -> NDArray[np.float64]:
        return 700.0 * (10 ** (m / 2595.0) - 1)

    nmel = 26
    pts = mel2hz(np.linspace(hz2mel(50), hz2mel(8000), nmel + 2))
    bins = np.floor((400 + 1) * pts / SR).astype(int)
    fb = np.zeros((nmel, power.shape[0]))
    for m in range(1, nmel + 1):
        lo, ctr, hi = int(bins[m - 1]), int(bins[m]), int(bins[m + 1])
        for k in range(lo, ctr):
            if ctr > lo:
                fb[m - 1, k] = (k - lo) / (ctr - lo)
        for k in range(ctr, hi):
            if hi > ctr:
                fb[m - 1, k] = (hi - k) / (hi - ctr)
    logmel = np.log(fb @ power + 1e-8)
    coeffs = np.asarray(dct(logmel, type=2, axis=0, norm="ortho"), dtype=np.float64)
    out: NDArray[np.float64] = np.ascontiguousarray(coeffs[1:14].T)
    return out


def pool(x: NDArray[np.float64], k: int = 10) -> NDArray[np.float64]:
    """Mean-pool every k frames (10ms -> 0.1s)."""
    n = len(x) // k
    out: NDArray[np.float64] = np.asarray(x[: n * k].reshape(n, k, x.shape[1]).mean(1), dtype=np.float64)
    return out


def dtw_path(a: NDArray[np.float64], b: NDArray[np.float64], band: int) -> NDArray[np.int32]:
    """Banded DTW; returns the warp path as (new_frame, old_frame) pairs."""
    na, nb = len(a), len(b)
    width = 2 * band + 5
    inf = np.float32(1e18)
    prev = np.full(na + 1, inf, dtype=np.float32)
    prev[0] = 0
    moves = np.zeros((nb + 1, width), dtype=np.int8)
    jl = np.zeros(nb + 1, dtype=np.int32)
    for i in range(1, nb + 1):
        lo = max(1, i - band)
        hi = min(na, i + band)
        jl[i] = lo
        cur = np.full(na + 1, inf, dtype=np.float32)
        js = np.arange(lo, hi + 1)
        cost = np.sqrt(((a[js - 1] - b[i - 1]) ** 2).sum(1)).astype(np.float32)
        cand = np.minimum(prev[js - 1], prev[js])
        mv = np.where(prev[js - 1] <= prev[js], 0, 1).astype(np.int8)
        out = np.empty(len(js), np.float32)
        mvv = np.empty(len(js), np.int8)
        leftval = inf
        for k in range(len(js)):
            best = cand[k]
            m = mv[k]
            if leftval < best:
                best = leftval
                m = np.int8(2)
            v = cost[k] + best
            out[k] = v
            mvv[k] = m
            leftval = v
        cur[js] = out
        moves[i, : len(js)] = mvv
        prev = cur
    i, j = nb, na
    path: list[tuple[int, int]] = []
    while i > 0 and j > 0:
        path.append((i, j))
        m = moves[i, j - jl[i]]
        if m == 0:
            i, j = i - 1, j - 1
        elif m == 1:
            i -= 1
        else:
            j -= 1
    path.reverse()
    return np.array(path, dtype=np.int32)


@dataclass
class Edit:
    """One differing region. side='old' = audio only in audiothek; 'new' = only in ARD."""

    side: str
    src_from: float  # seconds, in the version that HAS the audio
    src_to: float
    other_at: float  # seconds, splice point in the version that lacks it


@dataclass
class _Run:
    side: str
    src_from: int  # frames, in the version that HAS the audio
    src_to: int
    other_at: int  # frames, splice point in the version that lacks it


def find_edits(path: NDArray[np.int32], merge_gap: float = 2.0) -> list[Edit]:
    """Walk the warp path and return the differing regions.

    A run where only the old timeline advances = audio present in OLD but cut
    from NEW (side='old'); the reverse = audio added in NEW (side='new'). Runs
    of the same side separated by less than ``merge_gap`` seconds of matched
    audio are merged, then anything shorter than MIN_RUN is dropped.
    """
    runs: list[_Run] = []
    pi, pj = int(path[0][0]), int(path[0][1])
    cur: _Run | None = None
    for row in path[1:]:
        i, j = int(row[0]), int(row[1])
        di, dj = i - pi, j - pj
        if di == 0 and dj >= 1:  # old advances, new stalls -> audio only in OLD
            if cur is None or cur.side != "old":
                cur = _Run("old", pj, j, pi)
                runs.append(cur)
            else:
                cur.src_to = j
        elif dj == 0 and di >= 1:  # new advances, old stalls -> audio only in NEW
            if cur is None or cur.side != "new":
                cur = _Run("new", pi, i, pj)
                runs.append(cur)
            else:
                cur.src_to = i
        else:
            cur = None
        pi, pj = i, j

    gap = merge_gap / HOP
    merged: list[_Run] = []
    for r in runs:
        prev = merged[-1] if merged else None
        if prev is not None and prev.side == r.side and (r.src_from - prev.src_to) < gap:
            prev.src_to = r.src_to
        else:
            merged.append(r)

    return [
        Edit(r.side, r.src_from * HOP, r.src_to * HOP, r.other_at * HOP)
        for r in merged
        if (r.src_to - r.src_from) * HOP >= MIN_RUN
    ]


def hms(s: float) -> str:
    return f"{int(s // 60)}:{int(s % 60):02d}"


def wait_key(prompt: str) -> None:
    sys.stdout.write(prompt)
    sys.stdout.flush()
    with open("/dev/tty") as tty:
        os.system("stty -F /dev/tty -icanon -echo min 1")
        try:
            tty.read(1)
        finally:
            os.system("stty -F /dev/tty icanon echo")
    sys.stdout.write("\n")


def play(path: str, start: float, dur: float) -> None:
    subprocess.run(
        ["ffplay", "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit",
         "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", path],
        check=False,
    )


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Audition the edits between two versions of an episode.")
    ap.add_argument("file", help="episode basename (looked up in both dirs)")
    ap.add_argument("--old", default=os.path.join(here, "audiothek"), help="dir of the audiothek/DLRK copies")
    ap.add_argument("--new", default=os.path.join(here, "Professor van Dusen"), help="dir of the ARD copies")
    ap.add_argument("--buffer", type=float, default=2.0, help="seconds of context before/after each edit")
    args = ap.parse_args()

    base = os.path.basename(args.file)
    old = os.path.join(args.old, base)
    new = os.path.join(args.new, base)
    for p in (old, new):
        if not os.path.isfile(p):
            sys.exit(f"missing: {p}")

    print(f"Aligning '{base}' ...")
    xo, xn = decode(old), decode(new)
    print(f"  decoded: old {len(xo)/SR:.1f}s  new {len(xn)/SR:.1f}s  delta {(len(xo)-len(xn))/SR:+.1f}s")

    a = pool(mfcc(xo))
    b = pool(mfcc(xn))
    mu = a.mean(0)
    sd = a.std(0) + 1e-6
    a = (a - mu) / sd
    b = (b - mu) / sd
    band = max(400, int(abs(len(a) - len(b)) * 1.5) + 200)
    edits = find_edits(dtw_path(a, b, band))

    if not edits:
        print("  No edits >= %.1fs. Same audio (re-encode only) — nothing to audition." % MIN_RUN)
        return

    buf = args.buffer
    n = len(edits)
    print(f"\n{n} edit(s) found. OLD=audiothek, NEW=ARD. Each clip = region ±{buf:g}s. Ctrl-C to quit.\n")
    for idx, e in enumerate(edits, 1):
        has = "OLD" if e.side == "old" else "NEW"
        lacks = "NEW" if e.side == "old" else "OLD"
        has_path = old if e.side == "old" else new
        lacks_path = new if e.side == "old" else old
        length = e.src_to - e.src_from

        print("-" * 63)
        print(f"Edit {idx}/{n}: audio only in {has}  {hms(e.src_from)}..{hms(e.src_to)}  ({length:.1f}s)")

        src_ss = max(0.0, e.src_from - buf)
        src_dur = length + 2 * buf
        wait_key(f">> [key] {has}  {hms(src_ss)}  ({src_dur:.1f}s — includes the differing part) ... ")
        play(has_path, src_ss, src_dur)

        oth_ss = max(0.0, e.other_at - buf)
        oth_dur = 2 * buf
        wait_key(f">> [key] {lacks}  {hms(oth_ss)}  ({oth_dur:.1f}s — the splice where it differs) ... ")
        play(lacks_path, oth_ss, oth_dur)

    print("-" * 63)
    print(f"Done. {n} edit(s) auditioned.")


if __name__ == "__main__":
    main()
