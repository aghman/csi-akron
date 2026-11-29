"""Turn a raw ESP32-C5 CSI buffer into complex channel estimates per subcarrier.

Buffer format (ESP-IDF Wi-Fi guide, "Wi-Fi Channel State Information"): each subcarrier
is two int8 values, imaginary first, then real. Up to three LTFs are concatenated in
the order L-LTF, HT-LTF, STBC-HT-LTF. For 20 MHz each LTF covers 64 subcarriers in FFT
order (0..31, -32..-1).

The docs page warns it has not been fully updated for the C5, so this module keys on
buffer length + PPDU format and falls back to generic 64-sample segments. Null and
guard subcarriers are dropped using the standard 802.11 occupancy (L-LTF: ±1..26,
HT20: ±1..28). ``csi-akron inspect`` shows which layouts a deployment actually produces.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .wire import FLAG_FIRST_WORD_INVALID, FLAG_RAW_12BIT, Frame

FMT_11B, FMT_11G, FMT_HT = 0, 1, 2

_IDX64 = np.fft.fftshift(np.fft.fftfreq(64, 1 / 64)).astype(int)  # -32..31 natural order
USABLE = {
    "lltf": np.array([k for k in range(-26, 27) if k != 0]),
    "htltf": np.array([k for k in range(-28, 29) if k != 0]),
    "stbc": np.array([k for k in range(-28, 29) if k != 0]),
    "htltf40": np.array([k for k in range(-58, 59) if abs(k) > 1]),
}


def raw_to_complex(buf: bytes, flags: int = 0) -> np.ndarray:
    """Raw CSI bytes -> complex64 array in buffer order. Invalid first word -> NaN."""
    if flags & FLAG_RAW_12BIT:
        # force-LLTF mode: 12-bit two's complement samples stored in 16-bit LE words.
        n = len(buf) // 2
        words = np.frombuffer(buf[: n * 2], dtype="<u2").astype(np.int32)
        vals = ((words << 20) >> 20).astype(np.float32)
    else:
        vals = np.frombuffer(buf, dtype=np.int8).astype(np.float32)
    n = len(vals) // 2
    c = (vals[1 : 2 * n : 2] + 1j * vals[0 : 2 * n : 2]).astype(np.complex64)
    if flags & FLAG_FIRST_WORD_INVALID and len(c):
        # The first 4 bytes are invalid: 2 complex samples of int8 pairs, or 1 in 12-bit mode.
        c[: 1 if flags & FLAG_RAW_12BIT else 2] = np.nan
    return c


@dataclass(frozen=True, slots=True)
class Segment:
    name: str             # "lltf", "htltf", "stbc", or "segN" for unknown layouts
    index: np.ndarray     # subcarrier indices (natural order)
    values: np.ndarray    # complex64, same length as index


_PERM64 = np.fft.fftshift(np.arange(64))  # FFT order (0..31, -32..-1) -> natural (-32..31)
_MASK64 = {name: np.isin(_IDX64, idx) for name, idx in USABLE.items()}
_IDX64_MASKED = {name: _IDX64[m] for name, m in _MASK64.items()}


def _seg64(name: str, c: np.ndarray) -> Segment:
    return Segment(name, _IDX64, c[_PERM64])


def segments(frame: Frame) -> list[Segment]:
    """Split a frame's CSI into LTF segments (natural subcarrier order).

    Lengths in complex samples (bytes / 2), with L-LTF capture enabled as the firmware does:
      64  -> one 20 MHz LTF (L-LTF for legacy PPDUs, HT-LTF for HT PPDUs)
      128 -> L-LTF + HT-LTF (HT20)
      192 -> L-LTF + HT-LTF + STBC-HT-LTF (HT20 STBC), or L-LTF + 128-subcarrier HT-LTF
             when ``second`` says the PPDU is HT40
    """
    c = raw_to_complex(frame.csi, frame.flags)
    n = len(c)
    if n == 64:
        name = "lltf" if frame.rx_format in (FMT_11B, FMT_11G) else "htltf"
        return [_seg64(name, c)]
    if n == 128:
        return [_seg64("lltf", c[:64]), _seg64("htltf", c[64:])]
    if n == 192 and frame.second:
        idx128 = np.fft.fftshift(np.fft.fftfreq(128, 1 / 128)).astype(int)
        return [_seg64("lltf", c[:64]), Segment("htltf40", idx128, np.fft.fftshift(c[64:]))]
    if n == 192:
        return [_seg64("lltf", c[:64]), _seg64("htltf", c[64:128]), _seg64("stbc", c[128:])]
    # Unknown layout: generic 64-sample segments so something sensible still flows.
    out = [_seg64(f"seg{i}", c[i * 64 : (i + 1) * 64]) for i in range(n // 64)]
    if n % 64:
        tail = c[(n // 64) * 64 :]
        out.append(Segment(f"seg{n // 64}", np.arange(len(tail)), tail))
    return out


def _fill_nan(values: np.ndarray) -> np.ndarray:
    bad = np.isnan(values)
    if not bad.any():
        return values
    good = np.flatnonzero(~bad)
    if len(good) == 0:
        return np.zeros_like(values)
    out = values.copy()
    idx = np.flatnonzero(bad)
    nearest = good[np.abs(good[None, :] - idx[:, None]).argmin(axis=1)]
    out[idx] = values[nearest]
    return out


def extract(frame: Frame, prefer: str = "lltf") -> Segment | None:
    """Pick one LTF from a frame and keep only occupied subcarriers.

    ``prefer`` is "lltf", "htltf", or "auto" (HT-LTF if present, else L-LTF). If the
    preferred LTF is missing, the first available segment is used, so links whose
    frames only carry one LTF still work.
    """
    segs = segments(frame)
    if not segs:
        return None
    by_name = {s.name: s for s in segs}
    order = {"lltf": ["lltf", "htltf"], "htltf": ["htltf", "lltf"], "auto": ["htltf", "lltf"]}.get(prefer, [prefer])
    seg = next((by_name[n] for n in order if n in by_name), segs[0])
    if len(seg.index) == 64 and seg.name in _MASK64:
        m = _MASK64[seg.name]
        seg = Segment(seg.name, _IDX64_MASKED[seg.name], seg.values[m])
    elif seg.name in USABLE:
        m = np.isin(seg.index, USABLE[seg.name])
        seg = Segment(seg.name, seg.index[m], seg.values[m])
    return Segment(seg.name, seg.index, _fill_nan(seg.values))


def layout_signature(frame: Frame) -> str:
    """Short description used by `inspect`, e.g. 'HT len=256 [lltf,htltf]'."""
    from .wire import RX_FORMATS

    names = ",".join(s.name for s in segments(frame))
    fmt = RX_FORMATS.get(frame.rx_format, str(frame.rx_format))
    sec = f" sec={frame.second}" if frame.second else ""
    return f"{fmt} len={len(frame.csi)}{sec} [{names}]"
