"""Offline invariants for shared guide work, serial paid I/O and exact acoustic reuse."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from threading import Barrier, Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
import soundfile as sf

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
import dynamics_marks
import line_resume as resume
import separation
import sung_japanese as song
import worker
from vocal_polish import analysis


SOURCE = "a" * 64
LINES = [(0., 1., "first"), (1., 2., "second")]
SEQUENCES = [["a"], ["e"]]


def guide(base):
    path = base / "cache/stems" / ("b" * 64) / "guide.wav"
    path.parent.mkdir(parents=True)
    sf.write(path, np.linspace(-0.2, 0.1, 16000), 8000)
    return path


def test_shared_cuts_do_not_cache_repeat_decisions(tmp_path, monkeypatch):
    path = guide(tmp_path)
    boundaries = Mock(side_effect=lambda *args: [1.14])
    def refine(*args):
        args[-1][0] -= .03
        return {0: ("current",)}
    replay = Mock(side_effect=refine)
    monkeypatch.setattr(song, "phrase_boundaries", boundaries)
    monkeypatch.setattr(song, "repeated_phrase_context", replay)
    monkeypatch.setattr(resume, "runtime_id", lambda *_: "v1")
    monkeypatch.setattr(resume, "DISK_RESERVE", 0)

    def timing():
        with sf.SoundFile(path) as src:
            return song.timing_for_guide(tmp_path, path, SOURCE, src, 0., LINES, object(), SEQUENCES, "ja")
    first = timing()
    assert first[0][0][1] == pytest.approx(1.11)
    assert first == timing()
    assert boundaries.call_count == 1 and replay.call_count == 2
    record = next(path.parent.glob("guide-cuts-*.json"))
    assert json.loads(record.read_bytes())["groups"] == {"0": [1.14]}
    assert b"first" not in record.read_bytes()
    assert set(json.loads(record.read_bytes())) == {"groups", "checksum", "recipe"}
    for corrupt in (b"not-json", b'{"groups":{"0":[1.01]}}', b"0"*(resume.GuideCuts.LIMIT+1)):
        record.write_bytes(corrupt)
        assert first == timing()
    assert boundaries.call_count == 4
    changed = json.loads(record.read_bytes())
    changed["groups"]["0"][0] = 1.05
    record.write_text(json.dumps(changed))
    assert first == timing() and boundaries.call_count == 5


def test_cut_key_covers_all_alignment_inputs(tmp_path, monkeypatch):
    path = guide(tmp_path)
    monkeypatch.setattr(resume, "runtime_id", lambda *_: "v1")
    monkeypatch.setattr(resume, "DISK_RESERVE", 0)
    def get(source=SOURCE, origin=0., lines=LINES, sequences=SEQUENCES, language="zh", file=path):
        return resume.GuideCuts.for_stem(tmp_path, file, source, origin, lines, sequences, language)
    g = get()
    assert g is not None
    g.remember(0, [1.01])
    g.publish()
    assert get().cuts(0, LINES) == [1.01]
    class Unit(str):
        alternatives = ("eh",)
    for new in (get(origin=.01), get(lines=[(.2, 1., "first"), LINES[1]]),
                get(sequences=[["a"], [Unit("e")]]), get(language="ja"), get(source="f"*64)):
        assert new.cuts(0, LINES) is None
    assert get(file=tmp_path / "guide.wav") is None and get(source="bad") is None
    monkeypatch.setattr(resume, "runtime_id", lambda *_: "v2")
    assert get().cuts(0, LINES) is None
    monkeypatch.setattr(resume, "runtime_id", lambda *_: "v1")
    sf.write(path, np.zeros(16000), 8000)
    g.remember(0, [1.06])
    g.publish()
    assert json.loads(g.path.read_bytes())["groups"] == {"0": [1.01]}
    assert get().cuts(0, LINES) is None


def test_cache_miss_on_invalid_geometry_or_no_space(tmp_path, monkeypatch):
    path = guide(tmp_path)
    monkeypatch.setattr(resume, "runtime_id", lambda *_: "v")
    g = resume.GuideCuts.for_stem(tmp_path, path, SOURCE, 0., LINES, SEQUENCES, "ja")
    for points in ([1,1], [False], ["1"], [2.], [-.1], [float("nan")]):
        g.remember(0, points)
        assert g.cuts(0, LINES) is None
    g.remember(0, [1.])
    with patch.object(resume.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
        g.publish()
    assert not g.path.exists()
    monkeypatch.setattr(resume, "DISK_RESERVE", 0)
    with patch.object(resume.os, "replace", side_effect=PermissionError):
        g.publish()
    assert not g.path.exists() and not list(g.path.parent.glob(".cuts-*"))


@pytest.mark.parametrize("language", ["ja", "zh"])
def test_precise_checkpoint_migration_and_invalidations(tmp_path, language, monkeypatch):
    base = tmp_path.resolve()
    runtime = resume.runtime_id(base, language)
    earlier = resume._previous_runtimes(runtime)
    assert len(earlier) == 2
    assert earlier[0][0]["line_resume"] == "e6b5da48353ea011df7e017f9e81afa21737492ddc304d9c3d488129d7c20858"
    assert earlier[0][0]["sung_japanese"] == "b6afa61aa129cec85367a57c829463c08469f9785d7054df919ec7bd47d425f8"
    assert all(r[0]["phrase_cover"] == "461faee3ef1148c5e285a746836ed8433aff0e05a07e13168cd64b685488b4d4" for r in earlier)
    assert not resume._previous_runtimes([{**runtime[0], "phrase_cover": "0"*64}, *runtime[1:]])
    assert not resume._previous_runtimes([{**runtime[0], "line_resume": "0"*64}, *runtime[1:]])
    assert earlier[1][0]["line_resume"] == "cf6f2adb3a54b4c3a625bc31b0a638a87ef4b6549f72a290af6735895cf14ef8"
    assert earlier[1][0]["sung_japanese"] == "28d1a91660e9ee97ddab30a53ce58c1b369e5e902c6406ad53432b67481ef10a"
    changed = [{**runtime[0], "sung_japanese": "0"*64}, *runtime[1:]]
    assert not resume._previous_runtimes(changed)
    path = guide(base)
    out = base / "cache/jobs" / ("d"*64) / "sung.pending.wav"
    out.parent.mkdir(parents=True)
    (out.parent / ".lock").touch()
    take = base / "cache/fish-takes" / ("e"*64) / "speech.wav"
    take.parent.mkdir(parents=True)
    take.write_bytes(b"recording")
    trace = resume.TakeTrace(lambda: (take, False))
    trace()
    entry = {"fish_take_sha256": sha256(take.read_bytes()).hexdigest()}
    def job(settings=("voice", 1)):
        return resume.LineResume.for_job(base, out, SOURCE, path, language, settings, {}, 8000)
    monkeypatch.setattr(resume, "DISK_RESERVE", 0)
    for index, recipe in enumerate(earlier):
        with patch.object(resume, "runtime_id", return_value=recipe):
            job().write(index, 8, np.ones(128), entry, trace)
    new = job()
    assert new.read(0)[2] == new.read(1)[2] == entry and new.recipe not in new.previous_recipes
    mixed_renderer = [{**earlier[0][0], "phrase_cover": runtime[0]["phrase_cover"]}, *runtime[1:]]
    with patch.object(resume, "runtime_id", return_value=mixed_renderer):
        job().write(2, 8, np.ones(128), entry, trace)
    assert new.read(2) is None
    # A mixed, unverified pair can never act as a migration source.
    mixed = [{**earlier[0][0], "line_resume": runtime[0]["line_resume"]}, *runtime[1:]]
    with patch.object(resume, "runtime_id", return_value=mixed):
        job().write(1, 8, np.ones(128), entry, trace)
    assert new.read(1) is None
    assert job(("another", 1)).read(0) is None
    assert job(("voice", 2)).read(0) is None
    take.write_bytes(b"replaced")
    assert new.read(0) is None


def test_ctc_blocks_adjacent_repeat_and_resolves_ties():
    reader = song.PhoneAligner.__new__(song.PhoneAligner)
    reader.vocab = {"PAD": 0, "a": 1, "b": 2}
    scores = np.zeros((2, 3))
    with pytest.raises(ValueError):
        reader.align(scores, ["a", "a"])
    assert np.array_equal(reader.align(scores, ["a", "b"], .2)[:, 0], [.0125, .0325])
    marks = reader.align(np.zeros((4, 3)), ["a", "a"], .2)
    np.testing.assert_allclose(marks, [[.0125, 1.], [.0525, 1.]])


def test_only_identical_spoken_input_reuses_acoustic_model(monkeypatch):
    reader = song.PhoneAligner.__new__(song.PhoneAligner)
    reader.posterior = Mock(side_effect=lambda x, sr: np.array([x[0], sr], dtype="f8"))
    data = np.ones(48)
    first = song._speech_post(reader, data, 8000)
    first[0] = 0.
    assert song._speech_post(reader, data.copy(), 8000)[0] == 1.
    assert reader.posterior.call_count == 1
    song._speech_post(reader, data, 16000)
    data[30] = .5
    song._speech_post(reader, data, 8000)
    assert reader.posterior.call_count == 3
    monkeypatch.setattr(song, "_SPEECH_BYTES", 16)
    song._speech_post(reader, data, 24000)
    assert len(reader._speech_cache) == 1
    wrapper = SimpleNamespace(posterior=Mock(return_value=first))
    for _ in range(2):
        song._speech_post(wrapper, data, 8000)
    assert wrapper.posterior.call_count == 2


def test_next_guide_overlaps_only_current_io_and_restores_position(tmp_path):
    started, finished = Event(), Event()
    main = get_ident()
    def predict(x, sr):
        assert get_ident() != main and sr == 8000
        started.set()
        assert finished.wait(4.)
        return x.copy()
    reader = SimpleNamespace(posterior=Mock(side_effect=predict))
    with sf.SoundFile(guide(tmp_path)) as src, song._NextGuide() as ahead:
        src.seek(100)
        with ahead.during_take(src, reader, 0., 3, (1., 2.)):
            assert get_ident() == main and started.wait(4.)
            finished.set()
        assert src.tell() == 100
        src.seek(8000)
        signal = src.read(8000, always_2d=True).mean(axis=1)
        assert np.array_equal(ahead.posterior(reader, 3, signal, 8000), signal)
        assert reader.posterior.call_count == 1
        assert ahead.ready is None


def test_failed_or_shifted_lookahead_cannot_change_current_take(tmp_path):
    ran = Event()
    def predict(*a):
        ran.set()
        raise ValueError("optional window")
    reader = SimpleNamespace(posterior=Mock(side_effect=predict))
    with sf.SoundFile(guide(tmp_path)) as src, song._NextGuide() as ahead:
        with pytest.raises(RuntimeError, match="original"):
            with ahead.during_take(src, reader, 0., 4, (0., 1.)):
                assert ran.wait(4.)
                raise RuntimeError("original")
        assert ahead.ready is None
        x = np.ones(8)
        reader.posterior.side_effect = lambda *a: 99
        for new, i, sr in [(x + 1., 4, 8000), (x, 5, 8000), (x, 4, 16000)]:
            ahead.ready = (4, song._audio_key(x, 8000), 17)
            assert ahead.posterior(reader, i, new, sr) == 99
        assert reader.posterior.call_count == 4


def test_analysis_is_local_readonly_and_not_based_on_object_identity(monkeypatch):
    x = np.zeros(2205)
    spec = Mock(side_effect=lambda _, t: np.ones((4, len(t))))
    pitch = Mock(side_effect=lambda x, t, f: (t*0 + f, t*0 + 1))
    monkeypatch.setattr(analysis, "pitch", pitch)
    monkeypatch.setattr(analysis, "spectral", spec)
    with analysis.analysis_window():
        light = analysis.analyze(x)
        assert light is analysis.analyze(x.copy(), 68)
        assert light is not analysis.analyze(x, 105)
        assert spec.call_count == 1 and pitch.call_count == 2
        with pytest.raises(ValueError):
            light.level[0] = 1
        with analysis.analysis_window():
            assert analysis.analyze(x) is not light
        assert analysis.analyze(x) is light
        x[150] = .2
        assert analysis.analyze(x) is not light
        for i in range(20):
            analysis.analyze(x+i)
        assert len(analysis._window.get()) == analysis._MAX_TRACKS
    assert analysis._window.get() is None


@pytest.mark.parametrize("mute", [0, 1])
def test_silent_side_never_needs_pair_inference(tmp_path, mute, monkeypatch):
    tracks = [tmp_path / "reference.wav", tmp_path / "sung.wav"]
    for i, path in enumerate(tracks):
        sf.write(path, np.full(8000, 0. if i == mute else .2), 8000)
    rec = Mock()
    monkeypatch.setattr(dynamics_marks, "_model", lambda *_: rec)
    assert dynamics_marks.dynamics_marks(tmp_path, *tracks, [], 0., 1., {}) == []
    rec.posterior.assert_not_called()


@pytest.mark.parametrize("alter", [False, True])
def test_mix_hint_compares_every_sample_and_never_replaces_dry_review(tmp_path, monkeypatch, alter):
    rate = song.RATE
    ref, dry = tmp_path / "ref.wav", tmp_path / "dry.wav"
    x = np.linspace(-.2, .2, rate)
    for path in (ref, dry):
        sf.write(path, x, rate, subtype="PCM_24")
    started = Event()

    def predict(audio, sr):
        assert len(audio) == rate and sr == rate
        started.set()
        return np.tile([1., 0.], (70, 1))

    rec = SimpleNamespace(posterior=Mock(side_effect=predict), vocab={"PAD": 0, "a": 1})
    with sf.SoundFile(ref) as src, song._NextGuide() as ahead:
        with ahead.during_take(src, rec, 0., 1, None, (0., 0., 1.)):
            assert started.wait(4)
        assert len(ahead.mix) == 1 and src.tell() == 0
        rec._mix_post = ahead.mix
    if alter:
        x[103] += .0001
        sf.write(ref, x, rate, subtype="PCM_24")
    monkeypatch.setattr(dynamics_marks, "_model", lambda *_: rec)
    dynamics_marks.dynamics_marks(tmp_path, ref, dry, [], 0., 1., {})
    assert rec.posterior.call_count == (3 if alter else 2)
    assert not hasattr(rec, "_mix_post")


def test_mix_hints_skip_resampling_and_oversized_windows(tmp_path):
    rec = SimpleNamespace(posterior=Mock())
    for hz, subtype, end in ((8000, "PCM_16", 1.), (44100, "FLOAT", 1.), (44100, "PCM_24", 8.)):
        path = tmp_path / "unused.wav"
        sf.write(path, np.zeros(hz), hz, subtype=subtype)
        with sf.SoundFile(path) as src, song._NextGuide() as ahead:
            with ahead.during_take(src, rec, 0., 1, None, (0., 0., end)):
                assert ahead.pool is None
    rec.posterior.assert_not_called()


@pytest.mark.parametrize("invalid", [None, "voice", "bed"])
def test_single_split_downloads_two_stems_and_validates_before_publish(tmp_path, invalid, monkeypatch):
    src, voice, bed = (tmp_path / name for name in ("source.wav", "voice.wav", "bed.wav"))
    sf.write(src, np.zeros(8000), 8000)
    bed.write_bytes(b"old")
    client = Mock()
    client.submit.return_value.result.return_value = [{"path": "voice"}, {"path": "bed"}]
    monkeypatch.setattr(separation, "SPACE", "https://separator.invalid")
    monkeypatch.setattr(separation, "MODEL", "offline")
    monkeypatch.setattr(separation, "Client", Mock(return_value=client))
    monkeypatch.setattr(separation, "handle_file", str)
    barrier = Barrier(2, timeout=6)

    class Response:
        def __init__(self, url, **kw):
            assert kw["stream"]
            self.name = url.rsplit("=", 1)[1]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            barrier.wait()
            out = BytesIO()
            wave = np.full(200 if invalid == self.name else 8000, .1 if self.name == "voice" else -.1)
            sf.write(out, wave, 8000, format="WAV")
            yield out.getvalue()

    monkeypatch.setattr(separation.requests, "get", Response)
    if invalid:
        with pytest.raises(ValueError):
            separation.separate(src, voice, bed)
        assert not voice.exists() and bed.read_bytes() == b"old"
        assert set(tmp_path.iterdir()) == {src, bed}
    else:
        separation.separate(src, voice, bed)
        assert sf.read(voice)[0].mean() > 0 and sf.read(bed)[0].mean() < 0
        assert set(tmp_path.iterdir()) == {src, voice, bed}
    client.submit.assert_called_once()
    client.close.assert_called_once()


@pytest.mark.parametrize("rows", [
    [{"path": "one"}], [{"path": "same"}, {"path": "same"}], [{"path": "voice"}, {}],
])
def test_incomplete_split_starts_no_download(tmp_path, monkeypatch, rows):
    src = tmp_path / "sample.wav"
    sf.write(src, np.zeros(800), 8000)
    client = Mock()
    client.submit.return_value.result.return_value = rows
    monkeypatch.setattr(separation, "SPACE", "https://separator.invalid")
    monkeypatch.setattr(separation, "MODEL", "offline")
    monkeypatch.setattr(separation, "Client", Mock(return_value=client))
    monkeypatch.setattr(separation, "handle_file", str)
    downloads = Mock(side_effect=AssertionError("unexpected transfer"))
    monkeypatch.setattr(separation.requests, "get", downloads)
    with pytest.raises(RuntimeError):
        separation.separate(src, tmp_path/"guide.wav", tmp_path/"back.wav")
    downloads.assert_not_called()
    client.submit.assert_called_once()


def test_crop_one_complete_cached_preview_or_decline(tmp_path, monkeypatch):
    base = tmp_path.resolve() / "cache/stems"
    start, stop, total = 1.5, 5.5, 14.
    parent = base / worker.digest(SOURCE, start, stop)
    target = base / worker.digest(SOURCE, 2., 4.)
    parent.mkdir(parents=True)
    target.mkdir()
    signal = np.linspace(-.2, .2, 32000, dtype=np.float32)
    for name, audio in (("guide.wav", signal), ("back.wav", -signal)):
        sf.write(parent / name, audio, 8000, subtype="FLOAT")
    worker.remember_preview(parent, SOURCE, start, stop)
    crop = worker.clip_preview_stems
    assert not crop(target, SOURCE, 0., total, total)
    assert not crop(target, SOURCE, 1.4, 4., total)
    assert not crop(target, SOURCE, 2., 5.6, total)
    assert not crop(target, "8"*64, 2., 4., total)
    with monkeypatch.context() as m:
        m.setenv("HOSHINO_SEPARATOR_MODEL", "a-different-model")
        assert not crop(target, SOURCE, 2., 4., total)
    assert not list(target.iterdir())
    assert crop(target, SOURCE, 2., 4., total)
    assert np.array_equal(sf.read(target/"guide.wav")[0], signal[4000:20000])
    assert np.array_equal(sf.read(target/"back.wav")[0], -signal[4000:20000])
    sf.write(parent/"back.wav", signal, 8000, subtype="FLOAT")
    assert not crop(target, SOURCE, 2., 4., total)
    (parent/"back.wav").unlink()
    assert not crop(target, SOURCE, 2., 4., total)
    assert np.array_equal(sf.read(target/"back.wav")[0], -signal[4000:20000])
    assert len(worker._read_ranges(worker._range_file(target, SOURCE))) == 1


def test_range_index_is_bounded_and_safe_on_corruption(tmp_path):
    root = tmp_path.resolve() / "cache/stems"
    for i in range(35):
        key = worker.digest(SOURCE, i, i+1)
        folder = root / key
        folder.mkdir(parents=True)
        for name in ("guide.wav", "back.wav"):
            (folder / name).write_bytes(b"index sizing test")
        worker.remember_preview(folder, SOURCE, i, i+1)
    index = worker._range_file(folder, SOURCE)
    assert len(worker._read_ranges(index)) == 32
    for payload in (b"[[null]]", b'{"path":"not-a-directory"}', b"{", b"[]"*9000):
        index.write_bytes(payload)
        assert not worker._read_ranges(index)
