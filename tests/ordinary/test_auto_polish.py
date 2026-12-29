"""Worker integration tests with non-musical probes and no cloud or QQ access."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))

import auto_polish as layer
import fish_lines
import worker
import sung_japanese
from cover import file_key
from cover_library import lookup, ordinary_recipe
from vocal_polish import process as dsp
from vocal_polish.media import FS
from vocal_polish.syllables import Post, Reader, inference_windows
from vocal_polish.wordtiming import Pair


def signal(seconds=1.1):
    t = np.arange(round(seconds * FS)) / FS
    return 0.13 * np.sin(t * 2 * np.pi * 231.0)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv(layer.SWITCH, raising=False)
    monkeypatch.delenv(layer.JOB_ENV, raising=False)
    monkeypatch.delenv(layer.DEADLINE_ENV, raising=False)
    monkeypatch.setattr(socket.socket, "connect", Mock(side_effect=AssertionError("network")))


@pytest.fixture
def stems(tmp_path):
    folder = tmp_path / "job/ready"
    folder.mkdir(parents=True)
    vocal = folder / "vocal.wav"
    sf.write(vocal, signal(), FS, subtype="PCM_24")
    sf.write(folder / "reference.wav", signal(), FS, subtype="PCM_24")
    return tmp_path, folder.parent, vocal, "ja", "a" * 32, 0.0, 1.1, Mock()


def post(entries):
    t = np.arange(0.0, 1.8, 0.02)
    p = np.zeros((len(t), 4), dtype="f4")
    p[:, 0] = 1.0
    for sample, token in entries:
        p[sample, 0] = 0.01
        p[sample, token] = 0.99
    return Post(t, p, ("", "ka", "la", "ta"))


def test_disabled_and_missing_runtime_preserve_original_export(stems, monkeypatch):
    base = stems[0]
    legacy = "original"
    assert layer.scheduled_export(legacy, True, base, "zh") == legacy
    assert layer.scheduled_export(legacy, False, base, "ja") == legacy
    assert layer.scheduled_export(legacy, True, base, "ja") != legacy
    model = layer.model_folder(base)
    model.mkdir(parents=True)
    for name in ("model_q4.onnx", "vocab.json"):
        (model / name).touch()
    assert layer.scheduled_export(legacy, True, base, "zh") != legacy
    monkeypatch.setenv(layer.SWITCH, "off")
    assert layer.scheduled_export(legacy, True, base, "zh") == legacy
    assert layer.scheduled_export(legacy, True, base, "ja") == legacy


def test_cached_takes_require_the_current_voice_hash_and_range(stems):
    base, work, vocal, _, voice, *_ = stems
    word = "test-only"
    key = json.dumps(
        [fish_lines.MODEL, voice, fish_lines.MANDARIN_LOW_REGISTER_DIRECTION, word], ensure_ascii=False
    ).encode()
    file = base / "cache/fish-takes" / hashlib.sha256(key).hexdigest() / "speech.wav"
    file.parent.mkdir(parents=True)
    file.write_bytes(vocal.read_bytes())
    entry = dict(
        start=15.2, end=16.1, fish_text=word, speech_direction="low_register", fish_take_sha256=file_key(file)
    )
    lines = [
        entry,
        dict(entry, start=88, end=91),
        dict(entry, fish_text="not present"),
        dict(entry, fish_take_sha256="c" * 64),
        None,
        {},
    ]
    worker.atomic_report(work / "alignment.json", dict(language="zh", fish_voice_id=voice, lines=lines))
    with (
        patch.object(fish_lines.requests, "post", side_effect=AssertionError),
        patch.object(fish_lines, "get_take", wraps=fish_lines.get_take) as get,
    ):
        found = layer.verified_takes(base, work, voice, "zh", 15.0, 45.0)
        assert len(found) == 1 and found[0][2] == str(file)
        assert abs(found[0][0] - 0.2) < 1.0e-8
        assert layer.verified_takes(base, work, voice, "ja", 15.0, 45.0) == []
        assert layer.verified_takes(base, work, "0" * 32, "zh", 15.0, 45.0) == []
        file.write_bytes(b"changed")
        assert not layer.verified_takes(base, work, voice, "zh", 15.0, 45.0)
        assert all(c.kwargs.get("cache_only") is True for c in get.call_args_list)


def test_child_has_no_provider_keys(tmp_path, monkeypatch):
    for key in ("FISH_API_KEY", "HOSHINO_SONG_SOURCE_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "not-a-key")
    env = layer.child_environment(tmp_path)
    assert all(v != "not-a-key" for v in env.values())
    assert env["TMPDIR"] == str(tmp_path)
    assert env["OPENBLAS_NUM_THREADS"] == "1"


def test_expiring_job_keeps_time_for_the_export(stems, monkeypatch):
    monkeypatch.setenv(layer.DEADLINE_ENV, str(layer.time.monotonic() + 25))
    with patch.object(layer, "launch", side_effect=AssertionError):
        path, info = layer.polish(*stems)
    assert path == stems[2] and info["reason"] == "deadline"
    stems[-1].assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired("local", 10),
        MemoryError(),
        subprocess.CalledProcessError(3, "private-path"),
        OSError("private-path"),
    ],
)
def test_optional_finish_failure_preserves_original(stems, failure):
    untouched = file_key(stems[2])
    with patch.object(layer, "launch", side_effect=failure):
        result, info = layer.polish(*stems)
    assert result == stems[2] and file_key(result) == untouched
    assert info["state"] == "fallback" and "private-path" not in json.dumps(info)
    assert not (result.parent / (layer.VERSION + ".wav")).exists()
    assert not list(result.parent.glob(".finish-*"))


@pytest.mark.parametrize("error", ["length", "format", "missing", "silent"])
def test_reject_partial_and_invalid_child_audio(stems, error):
    def write(request, seconds):
        if error == "length":
            sf.write(request["output"], signal(0.74), FS, subtype="PCM_24")
        if error == "format":
            sf.write(request["output"], signal(), FS, subtype="PCM_16")
        if error == "silent":
            sf.write(request["output"], np.zeros_like(signal()), FS, subtype="PCM_24")
        return dict(state="applied")

    with patch.object(layer, "launch", side_effect=write):
        path, state = layer.polish(*stems)
    assert path == stems[2] and state["reason"] == "invalid_output"


def test_real_worker_child_and_content_cache(stems):
    original = file_key(stems[2])
    with patch.object(layer, "launch", wraps=layer.launch) as launch:
        first, a = layer.polish(*stems)
        assert a["state"] == "applied" and not a["cache_hit"], a
        assert first != stems[2]
        assert file_key(stems[2]) == original
        assert sf.info(first).frames == sf.info(stems[2]).frames
        second, b = layer.polish(*stems)
        assert b["cache_hit"] and second == first
        assert launch.call_count == 1 and stems[-1].call_count == 1
        first.write_bytes(b"truncated")
        _, c = layer.polish(*stems)
        assert not c["cache_hit"] and launch.call_count == 2
        assert file_key(first) == a["sha256"]
        sf.write(stems[2].parent / "reference.wav", signal() * 0.6, FS)
        _, d = layer.polish(*stems)
        assert not d["cache_hit"] and launch.call_count == 3


def test_restore_unsafe_word_with_full_onset_but_keep_other_edits():
    old = np.ones(round(FS * 1.8)) * 0.11
    new = old * 0.80
    all_three = post([(15, 1), (40, 2), (73, 3)])
    missing = post([(15, 1), (73, 3)])
    reader = Mock()
    reader.infer.side_effect = [all_three, all_three, missing, all_three]
    out, info = dsp.checked_texture(old, new, old, reader, [{"start": 0.54, "stop": 0.95}])
    assert info["protected"] == 1 and not info["rejected"] and info["kept"] == 3
    np.testing.assert_allclose(out[round(0.54 * FS) : round(1.05 * FS)], 0.11)
    assert out[round(1.42 * FS)] == new[round(1.42 * FS)]


def test_failed_second_word_check_drops_texture():
    expected = post([(15, 1), (40, 2), (73, 3)])
    lost = post([(15, 1), (73, 3)])
    reader = Mock()
    reader.infer.side_effect = [expected, expected, lost, lost]
    x = signal(1.8)
    out, info = dsp.checked_texture(x, x * 0.8, x, reader, [])
    assert info["rejected"]
    np.testing.assert_array_equal(out, x)
    assert dsp.risks([Pair(0.44, 0.45, 0.88)], [Pair(0.53, 0.45, 0.87)]) == [0.44]


def spaced_post(*missing):
    t = np.arange(0.0, 24, 0.02)
    p = np.zeros((len(t), 4), dtype="f4")
    p[:, 0] = 1.0
    for index, at in enumerate((1, 5, 12, 15, 18, 22)):
        if at not in missing:
            p[50 * at] = 0.0
            p[50 * at, index % 3 + 1] = 1.0
    return Post(t, p, ("", "ka", "la", "ta"))


@pytest.mark.parametrize("final_loss", [False, True])
def test_texture_review_limits_a_persistent_loss_to_its_context_and_rechecks_every_anchor(final_loss):
    before = signal(24)
    candidate = before * 0.8
    reader = Mock()
    known = spaced_post()
    # 5 s is still missing after the first local repair. 15 s is newly
    # affected. A new fault in a previously clean region must block the result.
    reader.infer.side_effect = [
        known,
        known,
        spaced_post(5, 22),
        spaced_post(5, 15),
        spaced_post(18) if final_loss else known,
    ]
    out, info = dsp.checked_texture(before, candidate, before, reader, [])
    assert reader.infer.call_count == 5
    assert info["checks"] == 3 and info["context_windows"] == 1
    assert info["initial_risks"] == info["retry_risks"] == 2
    assert info["protected"] == 3 and info["kept"] == 6
    assert info["rejected"] is final_loss and info["final_risks"] == int(final_loss)
    reviewed = reader.infer.call_args.args[0]
    _, _, lo, hi = next(inference_windows(len(before)))
    np.testing.assert_array_equal(reviewed[lo:hi], before[lo:hi])
    for t in (15, 22):
        np.testing.assert_array_equal(reviewed[t * FS : t * FS + 1000], before[t * FS : t * FS + 1000])
    for t in (12, 18):
        np.testing.assert_array_equal(reviewed[t * FS : t * FS + 1000], candidate[t * FS : t * FS + 1000])
    np.testing.assert_array_equal(out, before if final_loss else reviewed)
    np.testing.assert_array_equal(before, signal(24))
    np.testing.assert_array_equal(candidate, before * 0.8)


def test_newly_missing_word_only_needs_local_protection():
    before = signal(1.8)
    candidate = 0.8 * before
    known = post([(15, 1), (40, 2), (73, 3)])
    reader = Mock()
    reader.infer.side_effect = [known, known, post([(40, 2), (73, 3)]), post([(15, 1), (40, 2)]), known]
    out, info = dsp.checked_texture(before, candidate, before, reader, [])
    assert info["context_windows"] == 0 and not info["rejected"]
    assert info["protected"] == 2 and info["final_risks"] == 0
    assert out[round(0.30 * FS) + 1] == before[round(0.30 * FS) + 1]
    assert out[round(1.46 * FS) + 1] == before[round(1.46 * FS) + 1]
    assert out[round(0.80 * FS) + 1] == candidate[round(0.80 * FS) + 1]


def test_a_fully_restored_short_phrase_is_not_reported_as_softened():
    before = signal(0.5)
    known = post([(9, 1)])
    reader = Mock()
    reader.infer.side_effect = [known, known, post([]), known]
    out, info = dsp.checked_texture(before, before * 0.8, before, reader, [])
    assert info["rejected"] and info["restored_ms"] == 500
    np.testing.assert_array_equal(out, before)


def test_context_preserves_whole_overlapping_edits_in_any_order():
    before = signal(24)
    candidate = before * 0.7
    _, _, start, end = list(inference_windows(len(before)))[1]
    edits = [{"start": 7.1, "stop": 7.9}, {"start": 7.8, "end": 8.6}, {"start": 20.2, "stop": 21.1}]
    a, spans = dsp.restore_words(before, candidate, [], edits, contexts=[(start, end)])
    b, reverse = dsp.restore_words(before, candidate, [], edits[::-1], contexts=[(start, end)])
    np.testing.assert_array_equal(a, b)
    assert spans == reverse and len(spans) == 1
    np.testing.assert_array_equal(
        a[round(7.1 * FS) : round(21.1 * FS)], before[round(7.1 * FS) : round(21.1 * FS)]
    )
    np.testing.assert_array_equal(a[: 6 * FS], candidate[: 6 * FS])
    np.testing.assert_array_equal(a[22 * FS :], candidate[22 * FS :])


def test_syllable_recheck_includes_changed_padding_and_matches_full_inference():
    reader = Reader.__new__(Reader)
    reader.memo = {}
    reader.tokens = ("", "test")
    calls = []

    def block(audio):
        calls.append(len(audio))
        # A change anywhere, including inside the padded input, affects all its frames.
        v = float(np.max(audio))
        return np.tile([1.0 - v, v], (round(len(audio) / FS * 50) + 20, 1))

    reader.block = block
    before = np.zeros(4 * FS)
    post0 = reader.infer(before, step=1.0, context=0.2)
    assert len(calls) == 4
    changed = before.copy()
    changed[FS + 1] = 0.6
    calls.clear()
    retry = reader.infer(changed, step=1.0, context=0.2, volatile=True, reuse=((before, post0),))
    assert len(calls) == 2
    fresh = reader.infer(changed, step=1.0, context=0.2, volatile=True)
    np.testing.assert_array_equal(fresh.time, retry.time)
    np.testing.assert_array_equal(fresh.prob, retry.prob)
    calls.clear()
    reader.infer(before, step=2.0, context=0.2, reuse=((before, post0),))
    assert len(calls) == 2
    calls.clear()
    reader.infer(before, step=1.0, context=0.2, volatile=True, reuse=((before, post0),))
    assert calls == []


def test_finish_versions_are_separate_and_invalidate_old_exports(tmp_path):
    old = {"ja": "vocal-polish-1", "zh": "vocal-polish-2"}
    with patch.object(layer, "available", return_value=True):
        assert layer.scheduled_export("mix", True, tmp_path, "ja") == "mix-" + layer.ACOUSTIC_VERSION
        assert layer.scheduled_export("mix", True, tmp_path, "zh") == "mix-" + layer.VERSION
    assert layer.ACOUSTIC_VERSION != layer.VERSION
    path = tmp_path / "input.wav"
    sf.write(path, signal(), FS)
    for lang in ("zh", "ja"):
        assert layer.polish_version(lang) != old[lang]
        current = layer.signature(path, path, lang, [], tmp_path)
        for flag, affected in (("VERSION", "zh"), ("ACOUSTIC_VERSION", "ja")):
            with patch.object(layer, flag, old[affected]):
                previous = layer.signature(path, path, lang, [], tmp_path)
            assert (previous != current) == (lang == affected)


def test_long_sections_do_not_crop_repeat_or_mix_guide(tmp_path):
    x = signal(96.21)
    src, ref, dst = (tmp_path / n for n in ("a.wav", "r.wav", "o.wav"))
    sf.write(src, x, FS, subtype="PCM_24")
    sf.write(ref, np.zeros(len(x) - 10), FS)
    calls = []

    def local(voice, guide, takes, reader):
        assert len(voice) == len(guide) and not np.any(guide)
        assert len(voice) < 51 * FS
        return voice.copy(), {"status": "applied"}

    with patch.object(dsp, "finish_section", side_effect=local):
        summary = dsp.process(src, ref, dst, progress=lambda i, n: calls.append((i, n)))
    assert len(summary["parts"]) == 3
    assert calls == [(0, 3), (1, 3), (2, 3)]
    out, sr = sf.read(dst)
    assert len(out) == len(x) and sr == FS
    np.testing.assert_allclose(x, out, atol=2.0e-7)


def test_silent_source_never_gets_guide_content(tmp_path):
    src, ref, dst = (tmp_path / n for n in ("a.wav", "r.wav", "o.wav"))
    sf.write(src, np.zeros(FS), FS)
    sf.write(ref, signal(1.0), FS)
    assert dsp.process(src, ref, dst)["state"] == "preserved"
    assert not np.any(sf.read(dst)[0])


def test_bad_guide_does_not_create_output(tmp_path):
    src, ref, dst = (tmp_path / n for n in ("a.wav", "r.wav", "o.wav"))
    sf.write(src, signal(), FS)
    sf.write(ref, signal(0.7), FS)
    with pytest.raises(ValueError, match="incompatible"):
        dsp.process(src, ref, dst)
    assert not dst.exists()


def test_transient_failure_never_poisons_the_polished_export(tmp_path, monkeypatch):
    """Test the real worker, final mix and archive; replace only its upstream sources and DSP."""
    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "recording.wav"
    sf.write(source, signal(2.0), FS, subtype="PCM_24")
    guide = root / "cache/stems" / worker.digest(file_key(source), 0.0, 2.0)
    guide.mkdir(parents=True)
    sf.write(guide / "guide.wav", signal(2.0), FS, subtype="PCM_24")
    sf.write(guide / "back.wav", np.zeros(FS * 2), FS, subtype="PCM_24")
    events = []
    attempts = []

    # Supply a complete, offline upstream result. Otherwise the missing
    # reading guard fires before the timeout path this test must exercise.
    word = "テスト"
    voice = "a" * 32
    address = json.dumps([fish_lines.MODEL, voice, fish_lines.DIRECTION, word], ensure_ascii=False).encode()
    cached = root / "cache/fish-takes" / hashlib.sha256(address).hexdigest() / "speech.wav"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(source.read_bytes())
    model = root / "models/ja-phones"
    model.mkdir(parents=True)
    phones = "t e s u t o".split()
    (model / "vocab.json").write_text(json.dumps(dict.fromkeys(phones, 1)))
    (model / "model_q4.onnx").write_bytes(b"fixture for the mocked DSP")
    for name in ("sys.dic", "matrix.bin"):
        (model / name).touch()
    monkeypatch.setitem(sys.modules, "pyopenjtalk",
                        SimpleNamespace(OPEN_JTALK_DICT_DIR=str(model).encode(), g2p=lambda _: " ".join(phones)))

    def sing(base, vocals, origin, selected, start, seconds, pending, **opts):
        opts["plan_key"]()
        sf.write(pending, signal(seconds), FS, subtype="PCM_24")
        row = dict(start=start, end=start+seconds, fish_text=word, fish_take_sha256=file_key(cached),
                   phones=len(phones))
        return dict(fish_requests=0, language="ja", fish_voice_id=voice, lines=[row])

    def premix(work, guide, offset, dry, backing, *args):
        (work / "reference.wav").write_bytes(guide.read_bytes())
        return dry, backing, {"diction": {"residual_level_db": 0.0}}

    def finish(request, seconds):
        assert request["japanese"]["targets"] == [[0.0, 2.0, phones]]
        attempts.append(1)
        if len(attempts) == 1:
            raise subprocess.TimeoutExpired("postprocessor", 3)
        sf.write(request["output"], -signal(seconds), FS, subtype="PCM_24")
        return {"state": "applied", "parts": []}

    def run():
        with contextlib.redirect_stdout(io.StringIO()) as raw:
            worker.make_cover(args)
        lines = raw.getvalue().splitlines()
        out = Path(lines[-1].split("MEDIA:")[1])
        archived = lookup(root, "ordinary", ordinary_recipe(out.stem))
        assert archived and file_key(archived["mix"]) == file_key(out)
        return out, json.loads(lines[-2])

    monkeypatch.setattr(worker, "BASE", root)
    monkeypatch.setattr(worker, "MEDIA", tmp_path / "media")
    monkeypatch.setattr(worker, "get_input_recording", lambda *a, **kw: ("1", source))
    monkeypatch.setattr(worker, "recording_title", lambda *a: "Example")
    monkeypatch.setattr(worker, "cover_lyrics", lambda *a: [(0.0, 2.0, "テスト")])
    monkeypatch.setattr(worker, "resolve_voice", lambda *a: "a" * 32)
    monkeypatch.setattr(worker, "voice_catalog", lambda: [])
    monkeypatch.setattr(worker, "prepare_mix", premix)
    monkeypatch.setattr(worker, "report_progress", lambda stage, *a: events.append(stage))
    monkeypatch.setattr(worker, "plan_cover", lambda *a: (worker.choose_key(None, None, False), 0))
    synthesizer = Mock(side_effect=sing)
    monkeypatch.setattr(sung_japanese, "sing", synthesizer)
    monkeypatch.setattr(layer, "launch", finish)
    monkeypatch.setattr(layer, "report", worker.report_progress)
    args = SimpleNamespace(
        song="1",
        audio=None,
        voice=None,
        lyrics=None,
        method="fish",
        start=0.0,
        full=True,
        seconds=None,
        backing_db=-2.0,
        backing_trim_db=0.0,
    )
    failed, first = run()
    assert failed.exists() and first["mix"]["polish"]["state"] == "fallback"
    assert first["mix"]["polish"]["reason"] == "deadline"
    old_hash = file_key(failed)
    accepted, second = run()
    assert accepted != failed and not second["finished_cache_hit"]
    assert second["mix"]["polish"]["state"] == "applied"
    assert second["mix"]["fixed_backing_db"] == -2.0
    assert file_key(accepted) != old_hash and file_key(failed) == old_hash
    third, replay = run()
    assert third == accepted and replay["finished_cache_hit"]
    assert len(attempts) == 2 and events.count("polishing") == 2
    synthesizer.assert_called_once()


def test_invalid_low_memory_conditions_fall_back(stems, monkeypatch):
    import render_resources

    monkeypatch.setattr(layer.sys, "platform", "linux")
    monkeypatch.setattr(render_resources, "available_memory_kib", lambda: 128 * 1024)
    with patch.object(layer, "launch", side_effect=AssertionError):
        result, info = layer.polish(*stems)
    assert result == stems[2] and info["reason"] == "low_memory"
