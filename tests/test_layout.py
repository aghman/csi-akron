import numpy as np

from csiakron import layout
from csiakron.wire import FLAG_FIRST_WORD_INVALID, FLAG_RAW_12BIT, Frame


def frame_with(values_fft_order, fmt=2, flags=0, second=0):
    """Build a CSI buffer from complex values given in FFT order (0..31, -32..-1)."""
    buf = np.empty(2 * len(values_fft_order), dtype=np.int8)
    buf[0::2] = np.imag(values_fft_order)
    buf[1::2] = np.real(values_fft_order)
    return Frame(1, 2, 2, flags, b"\0" * 6, -50, -95, 6, second, fmt, 0, 0, 0, 0, 0, buf.tobytes())


def ramp64():
    k = np.fft.fftfreq(64, 1 / 64).astype(int)  # FFT order subcarrier index
    return k + 1j * 0, k


def test_imag_first_ordering():
    f = frame_with(np.array([3 + 4j, -5 - 6j]))
    c = layout.raw_to_complex(f.csi)
    assert c[0] == 3 + 4j and c[1] == -5 - 6j


def test_fft_to_natural_order_and_masks():
    vals, _ = ramp64()
    f = frame_with(np.concatenate([vals, vals * 0 + 1j]))  # 256 bytes: L-LTF + HT-LTF
    segs = layout.segments(f)
    assert [s.name for s in segs] == ["lltf", "htltf"]
    assert np.array_equal(segs[0].index, np.arange(-32, 32))
    assert np.array_equal(np.real(segs[0].values), np.arange(-32, 32))  # value == its subcarrier index
    lt = layout.extract(f, "lltf")
    assert len(lt.index) == 52 and 0 not in lt.index and lt.index.min() == -26 and lt.index.max() == 26
    ht = layout.extract(f, "htltf")
    assert len(ht.index) == 56 and ht.index.max() == 28


def test_single_ltf_by_format():
    vals, _ = ramp64()
    assert layout.segments(frame_with(vals, fmt=1))[0].name == "lltf"
    assert layout.segments(frame_with(vals, fmt=2))[0].name == "htltf"
    # missing preferred LTF falls back to what exists
    assert layout.extract(frame_with(vals, fmt=2), "lltf").name == "htltf"


def test_first_word_invalid_is_filled_from_neighbor():
    vals, _ = ramp64()
    vals = vals.copy()
    vals[1] = 99  # subcarrier +1 sits in the invalid first word (bytes 2..3)
    f = frame_with(np.concatenate([vals, vals]), flags=FLAG_FIRST_WORD_INVALID)
    seg = layout.extract(f, "lltf")
    i1 = int(np.flatnonzero(seg.index == 1)[0])
    assert np.isfinite(seg.values).all()
    assert seg.values[i1] != 99


def test_raw_12bit_mode():
    words = np.array([0x0FFF, 0x0001, 0x0800, 0x07FF], dtype="<u2")  # -1, 1, -2048, 2047
    c = layout.raw_to_complex(words.tobytes(), FLAG_RAW_12BIT)
    assert c[0] == 1 - 1j and c[1] == 2047 - 2048j


def test_unknown_length_generic_segments():
    f = frame_with(np.ones(80, dtype=complex))
    names = [s.name for s in layout.segments(f)]
    assert names == ["seg0", "seg1"]
