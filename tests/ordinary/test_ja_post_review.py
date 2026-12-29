"""Private-input-free regression tests for Japanese post-processing and its cache."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))

import auto_polish as layer
from vocal_polish import process as dsp
from vocal_polish.media import FS
from vocal_polish.syllables import JapaneseReview


def row(a, b):
    return round(a * FS), round(b * FS), ["a", "s", "a"]


def fixture_reader(rows):
    review = JapaneseReview(None, [])
    review.lines = rows
    return review


def test_assign_overlapping_jump_candidates_once():
    old = [dict(at=t, semitones=10) for t in (1.0, 1.14)]
    new = [dict(at=t, semitones=10) for t in (1.08, 1.20)]
    for left in (old, old[::-1]):
        for right in (new, new[::-1]):
            assert not dsp.unmatched_jumps(left, right)
    assert len(dsp.unmatched_jumps(old, new + new)) == 2
    assert dsp.unmatched_jumps(old, [dict(at=7, semitones=9)]) == [dict(at=7, semitones=9)]


@pytest.mark.parametrize("a,b", [(43, 47), (44, 46), (45.02, 46.0), (44.92, 45.01)])
def test_cut_and_previous_tail_avoid_a_complete_line(a, b):
    rows = [row(a, b)]
    length = 97 * FS
    layout = list(dsp.windows(length, lines=rows))
    assert sum(j - i for i, j, _, _ in layout) == length
    assert max(hi - lo for _, _, lo, hi in layout) <= 53 * FS
    for _, cut, _, _ in layout[:-1]:
        assert cut >= b * FS or cut + dsp.BLEND <= a * FS
    who = fixture_reader(rows)
    selected = [r for args in layout for r in who.window(args[2], args[3], args[0], args[1])]
    assert len(selected) == 1


def test_long_unbroken_line_is_held_across_both_windows():
    who = fixture_reader([row(41, 49)])
    length = 92 * FS
    layout = list(dsp.windows(length, lines=who.lines))
    assert len(layout) == 2 and layout[0][1] == layout[1][0] == 45 * FS
    for a, b, lo, hi in layout:
        options = dsp.section_options(who, [], lo, hi, a, b, length)
        assert not options["rows"]
        assert options["crossing"] == [(max(41 * FS - lo, 0), min(49 * FS, hi) - lo)]


def test_unchanged_tiny_tail_and_mandarin_layout():
    total = 48 * FS
    assert list(dsp.windows(total)) == [(0, total, 0, total)]
    assert list(dsp.windows(95 * FS)) == list(dsp.windows(95 * FS, lines=[]))


def test_known_bad_alternate_cannot_satisfy_the_retry():
    voice = np.full(3 * FS, 0.1)
    candidate = np.full_like(voice, 0.2)
    who = fixture_reader([row(1, 2)])
    who.score = Mock(side_effect=lambda y, _: (3, 0, 3) if np.max(y) < 0.15 else (1, 2, 1))
    repaired, report = who.check(voice, candidate, who.lines, [], alternate=lambda: candidate)
    assert who.score.call_count == 2
    assert report["initial"] == report["protected"] == 1
    np.testing.assert_array_equal(repaired[FS:2 * FS], voice[FS:2 * FS])
    assert repaired[100] == candidate[100]


def test_neighbour_changes_are_checked_after_a_splice():
    voice = np.full(4 * FS, 0.1)
    candidate = np.full_like(voice, 0.2)
    alternative = np.full_like(voice, 0.15)
    who = fixture_reader([row(1, 2), row(2, 3)])
    who.lines[1][2][0] = "e"

    def classify(signal, phones):
        if np.ptp(signal) > 0.0001 or (phones[0] == "a" and signal[0] > 0.12):
            return 1, 2, 1
        return 3, 0, 3

    who.score = classify
    repaired, report = who.check(voice, candidate, who.lines, [], alternate=lambda: alternative)
    assert report["initial"] == 1 and report["protected"] == 2
    np.testing.assert_array_equal(repaired[FS:3 * FS], voice[FS:3 * FS])
    np.testing.assert_array_equal(repaired[:FS // 2], candidate[:FS // 2])


def test_sufficient_light_adjustment_keeps_clean_neighbours():
    x = np.full(3 * FS, 0.1)
    z = np.full_like(x, 0.25)
    light = np.full_like(x, 0.14)
    who = fixture_reader([row(1, 2)])
    who.score = lambda y, _: (3, 0, 3) if np.max(y) < 0.15 else (2, 1, 2)
    final, info = who.check(x, z, who.lines, [], alternate=lambda: light)
    np.testing.assert_array_equal(final[FS:2 * FS], light[FS:2 * FS])
    np.testing.assert_array_equal(final[:FS // 2], z[:FS // 2])
    assert info["initial"] == 1 and info["protected"] == 0


def test_alignment_retry_can_introduce_a_pitch_break_without_changing_phone_score():
    x = np.full(3 * FS, 0.1)
    z = np.full_like(x, 0.2)
    light = np.full_like(x, 0.1)
    who = fixture_reader([row(1, 2)])
    who.score = lambda y, _: (3, 0, 3) if np.mean(y) < 0.15 else (1, 2, 1)
    seam = round(0.97 * FS)
    def detect(y):
        return [0.97] if y[seam] > 0.1 else []
    final, info = who.check(x, z, who.lines, [], alternate=lambda: light, new_breaks=detect)
    assert info["boundary_repairs"] == 1 and not info.get("rejected")
    assert final[seam] == x[seam]


def test_review_not_needed_does_not_compute_an_alternate():
    x = np.full(3 * FS, 0.1)
    y = x * 0.8
    who = fixture_reader([row(1, 2)])
    who.score = lambda signal, _: (3, 0, 3)
    result, _ = who.check(x, y, who.lines, [], alternate=Mock(side_effect=AssertionError))
    assert result is y


def test_local_reading_requires_matching_count_dictionary_and_vocabulary(tmp_path, monkeypatch):
    folder = tmp_path / "models/ja-phones"
    folder.mkdir(parents=True)
    model = folder / "model_q4.onnx"
    model.write_bytes(b"local-stub")
    (folder / "vocab.json").write_text(json.dumps(dict(i=1, k=2, u=3)))
    tag = "private-test-input"
    converter = Mock(return_value="sil I k U pau")
    monkeypatch.setitem(sys.modules, "pyopenjtalk",
                        SimpleNamespace(OPEN_JTALK_DICT_DIR=str(tmp_path).encode(), g2p=converter))
    rows = [(0.0, 1.0, tag, 3), (1.0, 2.0, tag, 4)]
    assert not layer.japanese_plan(tmp_path, rows)["targets"]
    converter.assert_not_called()
    for name in ("sys.dic", "matrix.bin"):
        (tmp_path / name).touch()
    plan = layer.japanese_plan(tmp_path, rows)
    assert plan["targets"] == [[0.0, 1.0, ["i", "k", "u"]]]
    assert tag not in json.dumps(plan)
    converter.assert_called_once_with(tag)
    converter.reset_mock()
    converter.return_value = "i missing u"
    assert not layer.japanese_plan(tmp_path, rows)["targets"]


def test_changing_review_data_invalidates_only_the_approved_mix(tmp_path):
    for name in ("vocab.json", "model_q4.onnx", "stem"):
        (tmp_path / name).write_bytes(name.encode())
    plan = dict(folder=str(tmp_path), targets=[[0.1, 1.1, ["i", "k", "u"]]])
    shared = (tmp_path / "stem", tmp_path / "stem")
    def key():
        return layer.signature(*shared, "ja", [], None, japanese=plan)
    zh = layer.signature(*shared, "zh", [], None)
    original = key()
    plan["targets"][0][0] += 0.1
    updated = key()
    assert updated != original
    (tmp_path / "model_q4.onnx").write_bytes(b"different model")
    assert key() not in (updated, original)
    assert layer.signature(*shared, "zh", [], None) == zh


@pytest.mark.parametrize(
    "preferred, target",
    [("canonical", "canonical"), (["canonical", "alternate"], "canonical"),
     (None, "raw"), ([], "raw")],
)
def test_review_target_follows_requested_reading_instead_of_spoken_alias(preferred, target):
    assert layer.review_target((1.0, 3.0, "raw"), {"raw": preferred}, 1.2, 3.2) == target
    assert layer.review_target((1.0, 3.0, "raw"), {"raw": preferred}, 3.1, 4.0) is None
    assert layer.review_target((float("nan"), 3.0, "raw"), {}, 1.2, 3.2) is None


def test_checked_takes_use_the_canonical_sequence_and_local_sample_clock(tmp_path, monkeypatch):
    import fish_lines
    from cover import file_key

    work = tmp_path / "work"
    work.mkdir()
    cached = tmp_path / "cache/fish-takes/id/speech.wav"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"voice hash fixture")
    voice_id = "a" * 32
    data = dict(language="ja", fish_voice_id=voice_id, lines=[
        dict(fish_text="variant", fish_take_sha256=file_key(cached), start=16.25, end=18.0, phones=13)
    ])
    (work / "alignment.json").write_text(json.dumps(data))
    get = Mock(return_value=(cached, False))
    monkeypatch.setattr(fish_lines, "get_take", get)
    rows = []
    cue = (16, 18.2, "raw")
    args = (tmp_path, work, voice_id, "ja", 15.0, 45)
    layer.verified_takes(*args, review=rows, cues=[cue], readings={"raw": ["canon", "variant"]})
    assert rows == [(1.25, 3.0, "canon", 13)]
    assert get.call_args.args[1] == "variant" and get.call_args.kwargs["cache_only"]
    rows.clear()
    layer.verified_takes(*args, review=rows, cues=[cue, cue], readings={})
    assert not rows
    cached.write_bytes(b"changed")
    layer.verified_takes(*args, review=rows, cues=[cue], readings={})
    assert not rows


def test_missing_review_plan_cannot_publish_a_finished_cache_record(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    (work / "reference.wav").write_bytes(b"reference")
    (work / "dry.wav").write_bytes(b"dry")
    reserve = Mock(side_effect=AssertionError)
    monkeypatch.delenv(layer.DEADLINE_ENV, raising=False)
    output, state = layer.polish(
        tmp_path, work, work / "dry.wav", "ja", "a"*32, 0., 5., reserve, cues=[(0.4, 2., "raw")]
    )
    assert state["state"] == "fallback" and state["reason"] == "unverified_readings"
    assert output == work / "dry.wav"
    reserve.assert_not_called()


def test_consistent_vowels_compares_the_same_frames_and_rejects_a_worse_tail():
    def track(errors, count=100):
        return SimpleNamespace(
            p=230 * np.exp2(np.broadcast_to(errors, 100) / 1200),
            voice=lambda: np.arange(100) < count,
            conf=np.ones(100),
        )
    guide = track(0)
    voice = track(-1200 + 40)
    assert dsp.consistent_vowels(voice, track(-1200 + 15), guide, -12)
    assert not dsp.consistent_vowels(voice, track(-1200 + 65), guide, -12)
    tail = np.r_[np.full(80, 20), np.full(20, 75)] - 1200
    assert not dsp.consistent_vowels(voice, track(tail), guide, -12)
    assert not dsp.consistent_vowels(voice, track(-1200 + 10, 89), guide, -12)


def test_rejected_diction_is_not_reported_as_applied(monkeypatch):
    x = np.full(FS * 2, 0.2)
    y = x + np.sin(np.arange(len(x)) * 0.02) * 0.01
    metrics = dict(jumps=0, jump_events=[], voiced_seconds=1.0)
    basic = dict(guide_shift_semitones=0, agreement=0.99, before=metrics, after=metrics)
    perf = dict(attacks=[], sustains=[], word_moves=[], phrasing=[])
    monkeypatch.setattr(dsp, "repair", lambda *args: (y, basic))
    monkeypatch.setattr(dsp, "improve", lambda *a, **kw: (y, perf))
    monkeypatch.setattr(dsp, "finish", lambda *a, **kw: (y, dict(applied=False, attacks=[], glides=[])))
    monkeypatch.setattr(dsp, "analyze", lambda signal: object())
    monkeypatch.setattr(dsp, "metrics", lambda value: metrics)
    monkeypatch.setattr(dsp, "verified_intonation", lambda z, *args: (z, {}))
    who = SimpleNamespace(check=lambda a, *args, **kw: (a, {"rejected": True}))
    z, detail = dsp.finish_section(x, x, japanese=who, rows=[row(0.3, 1.4)])
    assert np.array_equal(z, x) and detail["status"] == "protected"
    assert detail["review"]["diction"]["rejected"]
