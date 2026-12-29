"""Offline timing, corroboration and fail-closed regression tests. No music or TTS."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"packages/song-cover/scripts"))
import phrase_cover as audio
import sung_japanese as song


RATE = 16000


def periodic(seconds=1.0):
    # A fixed, unmodulated test signal. It has no words or melody.
    time = np.arange(round(RATE*seconds)) / RATE
    return .25*np.sin(2*np.pi*200*time)


def contour(end=3., frequency=200.):
    time = np.arange(0., end, .005)
    return time, np.full_like(time, frequency)


def test_renderer_reserves_working_space_without_patching_the_output(tmp_path):
    take = tmp_path / "periodic.wav"
    sf.write(take, periodic(.25), RATE)
    anchors = np.array([[0., 0.], [.25, 1.125]])
    before = take.read_bytes()
    # Some Praat builds allocate sufficient space even on the first pass.
    try:
        original, _ = audio.render_phrase(take, anchors, contour())
    except audio.TruncatedSpeech:
        pass
    else:
        assert len(original) == 18000
    wave, rate = audio.render_phrase(take, anchors, contour(), reserve_stretch=True)
    assert rate == RATE and len(wave) == 18000 and np.isfinite(wave).all()
    assert np.std(wave[round(rate*.80):round(rate*1.03)]) > .09
    assert take.read_bytes() == before and list(tmp_path.iterdir()) == [take]
    with pytest.raises(ValueError):
        audio.render_phrase(take, [[0, 0], [.25, 4]], contour(), reserve_stretch=True)
    with pytest.raises(ValueError):
        audio.render_phrase(take, anchors, contour(), prepared=(periodic(.25), RATE))


def test_one_channel_one_vowel_correlated_cycles_only():
    signal = periodic()
    original = signal.copy()
    expanded, delta = song._vowel_extension(signal, RATE, .5, .65, .03)
    k = round(delta*RATE)
    assert k >= .03*RATE and len(expanded) == len(signal)+k
    np.testing.assert_array_equal(signal, original)
    np.testing.assert_array_equal(expanded[:8000], signal[:8000])
    np.testing.assert_array_equal(expanded[10400+k:], signal[10400:])
    assert np.max(np.abs(np.diff(expanded))) <= np.max(np.abs(np.diff(signal)))+.00001
    assert song._vowel_extension(np.zeros_like(signal), RATE, .5, .65, .03) is None
    assert song._vowel_extension(np.random.default_rng(1).normal(size=RATE), RATE, .5, .65, .03) is None
    assert song._vowel_extension(signal, RATE, .6, .8, .4) is None
    assert song._vowel_extension(signal, RATE, .99, 1.01, .03) is None


@pytest.mark.parametrize("count", [1, 2, 4, 5, 12])
@pytest.mark.parametrize("mandarin", [True, False])
def test_held_onset_does_not_depend_on_word_or_phrase_length(count, mandarin):
    x = np.r_[0., np.arange(1, count+1)*.20, count*.20+.18]
    y = x.copy()
    y[-1] = y[-2]+1.26
    original = x.copy(), y.copy()
    rows = list(song._terminal_maps(periodic(4.), RATE, 125, x, y, np.ones_like(y),
                                    contour(5.), mandarin, clipped=False))
    assert rows
    for anchors, extended in rows:
        assert anchors[0, 1] == y[0] and anchors[-1, 1] == y[-1]
        assert anchors[count, 1] == y[-2]
        assert abs(anchors[-1, 0] - x[-1] - (0 if extended is None else len(extended)/RATE-4)) < 1e-8
        ratios = np.diff(anchors[:, 1])/np.diff(anchors[:, 0])
        assert .22-1e-6 <= min(ratios) <= max(ratios) <= 9
        assert max(ratios[:count]) <= 5.00001
    assert all(np.array_equal(a, b) for a,b in zip(original, (x,y)))


@pytest.mark.parametrize("case", ["breath", "quiet", "break", "bad_time", "nonfinite", "too_short",
                                   "extreme", "normal", "bad_pitch", "early_end"])
def test_unsupported_tails_have_no_new_map(case):
    x = np.array([0., .45, .65])
    y = np.array([0., .54, 1.94])
    wave = periodic()
    ticks, hz = contour()
    if case == "breath":
        wave[7200:10400] = np.random.default_rng(2).normal(scale=.03, size=3200)
    if case == "quiet":
        wave[:] = 0
    if case == "break":
        wave[8000:9600] = 0.
    if case == "bad_time":
        x[-1] = .2
    if case == "nonfinite":
        y[1] = np.nan
    if case == "too_short":
        x[-1] = .47
    if case == "extreme":
        y[-1] = 3.
    if case == "normal":
        y[-1] = .78
    if case == "bad_pitch":
        hz[(ticks > .7)&(ticks < 1.)] = 0
    if case == "early_end":
        hz[ticks > 1.5] = np.nan
    assert not list(song._terminal_maps(wave, RATE, 125, x, y, np.ones(3), (ticks, hz), True, clipped=False))


def test_rebuilt_vowel_must_follow_guide_pitch():
    assert song._held_pitch_matches(periodic(), RATE, 0., .15, contour())
    assert not song._held_pitch_matches(periodic(), RATE, 0., .15, contour(frequency=400))
    assert not song._held_pitch_matches(np.zeros(RATE), RATE, 0., .15, contour())
    drop = periodic()
    drop[8500:12000] = 0.
    assert not song._held_pitch_matches(drop, RATE, 0., .15, contour())


@pytest.mark.parametrize("case", ["correct", "early", "lost", "drift", "worse", "silent", "not_heard",
                                   "bad_end", "degraded", "unverified", "swapped", "nan", "reject"])
def test_terminal_replacement_needs_equal_or_better_evidence(case):
    phones = ["a", "i", "o", "a", "u"]
    guide = np.c_[np.arange(1,6)*.15, np.ones(5)]
    wave = periodic()
    reliable = np.ones(5, dtype=bool)
    residual = np.array([.01, -.01, 0., -.02, -.350])
    good = reliable.copy()
    corrected = np.zeros(5)
    prior = (.52, wave, dict(p90_ms=220, mean_error_ms=78, sung_phone_edits=0))
    metrics = dict(phones=5, speech_per=0, matched=5, mean_error_ms=10, p90_ms=21, sung_per=0.,
                   sung_phone_edits=0, sung_phone_exact=5)
    second = guide.copy()
    second[:, 0] /= .96
    seen = phones.copy()
    if case == "early":
        corrected[-1] = .140
    if case == "lost":
        good[1] = False
    if case == "drift":
        corrected[0] = -.15
    if case == "worse":
        metrics["p90_ms"] = 221
    if case == "silent":
        good[-1] = False
    if case == "not_heard":
        metrics.update(blind_edits=1, blind_exact=4)
    if case == "bad_end":
        second[-1, 0] += .12
    if case == "degraded":
        metrics["sung_phone_edits"] = 1
    if case == "unverified":
        second[0, 1] = .001
    if case == "swapped":
        seen[-1] = "e"
    if case == "nan":
        corrected[-1] = np.nan
    rec = SimpleNamespace(posterior=lambda w,r: None, align=lambda p,o: second, decoded=lambda p: seen)
    with patch.object(song, "acceptable", return_value=case != "reject"):
        candidate = (.11, wave, metrics)
        got = song._check_terminal((candidate, RATE, good, corrected), rec, phones, guide, 0., 0.,
                                   prior, reliable, residual)
    if case == "correct":
        assert got is candidate and metrics["end_error_ms"] == 0
    else:
        assert got is None


@pytest.mark.parametrize("lang,words", [
    ("zh", "请打开USB"), ("zh", "请读ＢＣ"), ("zh", "请看第１２题"), ("zh", "还有AI与R&B"),
    ("zh", "你好，世界！🙂"), ("zh", "今天是星期五"), ("zh", "请看第十二题"),
    ("ja", "またね"), ("ja", "ウノ"), ("ja", "いいよ"), ("ja", "パーセント"),
    ("ja", "人々の声"), ("ja", "第３問"), ("ja", "ｺﾝﾆﾁﾊ"), ("ja", "あっ"),
])
def test_existing_scripts_numbers_and_abbreviations_are_preserved(lang, words):
    song._validate_lyric_scripts([(1., 2., words)], lang, None)


@pytest.mark.parametrize("lang,words", [
    ("zh", "请读서울"), ("zh", "请读안녕"), ("zh", "请读Привет"), ("zh", "请读café"),
    ("zh", "请读cafe\u0301"), ("zh", "看看α"), ("zh", "请读مرحبا"), ("zh", "请读हिन्दी"),
    ("ja", "あい안녕"), ("ja", "きみΔ"), ("ja", "テストПривет"),
])
def test_unmodelled_letters_are_rejected_before_tts_or_key_sampling(tmp_path, lang, words):
    lines = [(0., 1., "一"), (4.25, 6., words)]
    with (patch.object(song, "get_take") as get_take, patch.object(song, "aligner") as reader,
          patch.object(song, "sf") as signal):
        with pytest.raises(ValueError, match=r"4\.25 秒的歌词第 \d+ 个字符") as err:
            song.sing(tmp_path, tmp_path/"unused.wav", 0., lines, 0., 6., tmp_path/"none.wav",
                      language=lang, plan_key=get_take)
        assert words not in str(err.value)
        get_take.assert_not_called()
        reader.assert_not_called()
        signal.SoundFile.assert_not_called()


def test_valid_explicit_japanese_reading_keeps_existing_precedence():
    lines = [(4., 5., "서울")]
    for value in ("ソウル", ["ソウル"]):
        song._validate_lyric_scripts(lines, "ja", {"서울": value})
    with pytest.raises(ValueError):
        song._validate_lyric_scripts(lines, "ja", {"서울": "ソウル한"})


@pytest.mark.parametrize("ending,language", [("N","ja"), ("cl","ja"), ("ng","zh"), ("tian","zh"),
                                                ("latin", "zh"), ("unknown", "zh")])
def test_non_vowels_do_not_trigger_repair(ending, language):
    class Loan(str):
        lexeme = "example"
    phones = ["a", Loan("ei") if ending == "latin" else ending]
    source = np.c_[[.055,.15], np.ones(2)]
    guide = np.c_[[.055,.15], np.ones(2)]
    rec = SimpleNamespace(align=lambda *a: source, posterior=lambda *a: None, decoded=lambda *a: phones)
    if language == "zh":
        rec.verify_singing = lambda *a: {"edits":0, "exact":2}
    with (patch.object(song.sf, "read", return_value=(periodic(), RATE)),
          patch.object(song, "edges", return_value=(0.,.32)),
          patch.object(song, "speech_pitch_floor", return_value=125),
          patch.object(song, "render_phrase", side_effect=audio.TruncatedSpeech("short")) as render,
          patch.object(song, "_terminal_maps") as maps):
        with pytest.raises(audio.TruncatedSpeech):
            song.tune_line(rec, Path("unused.wav"), phones, guide, 0., 1.25, contour())
        assert render.call_count == 1
        maps.assert_not_called()


@pytest.mark.parametrize("duration", [.15,.19,.22])
def test_mandarin_nasal_coda_is_never_used_as_a_sustain(duration):
    x = np.array([0.,.24,.45,.70,.70+duration])
    y = x.copy()
    y[-1] = y[-2]+6*duration
    options = list(song._terminal_maps(periodic(1.4), RATE, 125, x, y, np.ones_like(x),
                                       contour(3.), True, clipped=False, nasal=True))
    assert options
    for controls, extended in options:
        ending = controls[-1]-controls[-2]
        assert ending[0] >= .05 and abs(ending[1]-ending[0]) < 1e-8
        assert controls[-1, 1] == y[-1]
        if extended is not None:
            np.testing.assert_array_equal(extended[-round(.45*RATE):], periodic(1.4)[-round(.45*RATE):])


def test_too_short_for_a_nasal_is_unchanged():
    x = np.array([0.,.25,.50,.61])
    y = np.array([0.,.25,.50,1.20])
    assert not list(song._terminal_maps(periodic(), RATE, 125, x, y, np.ones_like(x),
                                        contour(), True, clipped=False, nasal=True))
