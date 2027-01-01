"""Large recognizer pages materialize tall crops by exact width batch."""
from __future__ import annotations

import hashlib
import weakref

import numpy as np
import pytest

from core.ocr import indra


@pytest.mark.parametrize("vertical", [False, True])
def test_streamed_tall_crops_preserve_routing_pixels_batches_and_fallback(monkeypatch, vertical):
    rng = np.random.default_rng(2027)
    page = rng.integers(0, 256, (240, 260), dtype=np.uint8)
    boxes = [indra.LineBox(1.7 + i, 20.25 * i, 120.5 + i * 19, 20.25 * i + 13.2)
             for i in range(8)]
    base, group = object(), object()
    vocab = indra.Vocab({"blank": 0, "chars": ["a", "b"]})
    e = indra.Engine(None, base, vocab, [indra.Group("cjk", group, vocab)],
                     object(), None, 1024, 32, 3, ["base", "cjk"])
    monkeypatch.setattr(e, "line_groups", lambda _: ([None, 0, 0, None, 0, None, 0, 0],
                                                     [True, True, False, True, True, True, False, True]))
    monkeypatch.setattr(indra, "width_batches", lambda widths: [
        sorted(range(len(widths)), key=widths.__getitem__)[i:i + 2] for i in range(0, len(widths), 2)
    ])
    real_crop = indra.crop_line

    def run(stream):
        calls, prior, refs, short_refs, short_at_tall = [], {}, [], [], []
        max_live = 0

        def tracked_crop(gray, box, height, window, dark):
            nonlocal max_live
            crop = real_crop(gray, box, height, window, dark)
            if window > 1:
                refs.append(weakref.ref(crop.ink))
                max_live = max(max_live, sum(ref() is not None for ref in refs))
                assert crop.w == indra._crop_geometry(box, height, window)[-1]
                short_at_tall.append(sum(ref() is not None for ref in short_refs))
            else:
                short_refs.append(weakref.ref(crop.ink))
            return crop

        def fake_ctc(session, batch):
            entries = [(crop.h, crop.w, hashlib.sha256(crop.ink.tobytes()).hexdigest()) for crop in batch]
            calls.append((session, entries))
            output = []
            for entry in entries:
                key = (session, entry)
                attempt = prior.get(key, 0)
                prior[key] = attempt + 1
                # Several low-confidence lines force the original fallback;
                # a second base trial succeeds without changing batch pixels.
                if attempt == 0 and int(entry[2][-1], 16) % 3 == 0:
                    output.append(([], 0.1))
                else:
                    output.append(([1 if session is base else 2], 0.9))
            return output

        monkeypatch.setenv("AUTOFIND_STREAM_INDRA_CROPS", "1" if stream else "0")
        monkeypatch.setattr(indra, "_TALL_CROP_MIN_LINES", 1)
        monkeypatch.setattr(indra, "_TALL_CROP_MIN_BYTES", 1)
        monkeypatch.setattr(indra, "crop_line", tracked_crop)
        monkeypatch.setattr(indra, "run_ctc", fake_ctc)
        result = e.recognize(page, boxes, vertical)
        return result, calls, max_live, len(refs), max(short_at_tall, default=0)

    expected, expected_calls, previous_live, previous_calls, previous_short = run(False)
    actual, calls, live, crop_calls, short = run(True)
    assert actual == expected and calls == expected_calls
    assert previous_live == previous_calls == previous_short == len(boxes)
    assert short <= (0 if vertical else 5)
    assert live <= 2  # one planned batch, including fallback
    if vertical:
        assert crop_calls < len(boxes)  # sure specialized lines never build tall windows
