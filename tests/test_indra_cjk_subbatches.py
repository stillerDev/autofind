"""CJK memory sub-batches preserve legacy input rows and padding."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from core.ocr import indra


class RecordingSession:
    def __init__(self):
        self.feeds = []

    def get_outputs(self):
        return [SimpleNamespace(name=name) for name in ("ids", "conf", "lengths")]

    def run(self, _names, feed):
        x = feed["x"].copy()
        widths = feed["widths"].copy()
        self.feeds.append((x, widths))
        # A deterministic row-local result which would differ if the padding
        # width changed, or if any input pixel/line ordering changed.
        ids = np.asarray([[int(row.sum()) % 7 + 1, 0, x.shape[-1] % 7 + 1] for row in x], np.int64)
        conf = np.asarray([[0.5 + int(w) / 100, 0.1, 0.9] for w in widths], np.float32)
        return [ids, conf, np.full(len(widths), 3, np.int64)]


@pytest.mark.parametrize("area", [20, 48, 96, 10000])
def test_cjk_subbatch_keeps_legacy_padded_rows_and_confidence(monkeypatch, area):
    batch = [indra.Crop(3, w, np.random.default_rng(i).integers(0, 2, (3, w)).astype(np.float32))
             for i, w in enumerate((9, 17, 15, 11, 24, 16, 8))]
    legacy = RecordingSession()
    monkeypatch.setenv("AUTOFIND_BOUNDED_INDRA_CJK_BATCH", "0")
    expected = indra._run_cjk_ctc(legacy, batch)
    bounded = RecordingSession()
    monkeypatch.setenv("AUTOFIND_BOUNDED_INDRA_CJK_BATCH", "1")
    monkeypatch.setattr(indra, "_CJK_CROP_SUBBATCH_AREA", area)
    actual = indra._run_cjk_ctc(bounded, batch)
    assert actual == expected
    assert len(legacy.feeds) == 1
    expected_rows, expected_widths = legacy.feeds[0]
    assert all(x.shape[-1] == expected_rows.shape[-1] for x, _ in bounded.feeds)
    assert np.concatenate([x for x, _ in bounded.feeds]).tobytes() == expected_rows.tobytes()
    assert np.concatenate([w for _, w in bounded.feeds]).tobytes() == expected_widths.tobytes()
    assert all(len(w) <= max(1, area // expected_rows.shape[-1]) for _, w in bounded.feeds)


def test_explicit_padding_width_must_fit_crops_and_alignment():
    crop = indra.Crop(2, 9, np.ones((2, 9), dtype=np.float32))
    for width in (0, 8, 15, 17):
        with pytest.raises(ValueError):
            indra.pad_batch([crop], padded_width=width)
    assert indra.pad_batch([crop], padded_width=24).shape == (1, 1, 2, 24)


def test_only_cjk_group_uses_bounded_subbatch_entrypoint(monkeypatch):
    page = np.zeros((120, 120), dtype=np.uint8)
    boxes = [indra.LineBox(10, i * 20, 100, i * 20 + 10) for i in range(4)]
    base, cjk, rtl = object(), object(), object()
    vocab = indra.Vocab({"blank": 0, "chars": ["a"]})
    e = indra.Engine(None, base, vocab,
                     [indra.Group("cjk", cjk, vocab), indra.Group("rtl", rtl, vocab)],
                     object(), None, 1024, 32, 1, ["base", "cjk", "rtl"])
    monkeypatch.setattr(e, "line_groups", lambda _: ([None, 0, 1, 0], [True] * 4))
    calls = []

    def bounded(session, batch):
        calls.append(("bounded", session, len(batch)))
        return [([1], 0.9)] * len(batch)

    def legacy(session, batch):
        calls.append(("legacy", session, len(batch)))
        return [([1], 0.9)] * len(batch)

    monkeypatch.setenv("AUTOFIND_BOUNDED_INDRA_CJK_BATCH", "1")
    monkeypatch.setattr(indra, "_run_cjk_ctc", bounded)
    monkeypatch.setattr(indra, "run_ctc", legacy)
    assert e.recognize(page, boxes, False) == [("a", 0.9)] * 4
    assert calls == [("legacy", base, 1), ("bounded", cjk, 2), ("legacy", rtl, 1)]
