"""Synthetic landmark tests. No speech service, recording or model is needed."""
from pathlib import Path
import sys
from unittest.mock import patch

import numpy as np
import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
import sung_japanese as singer


class SyntheticLine:
    """Measure the actual fitted anchor positions plus an artificial CTC delay."""

    def __init__(self, delay=.182, count=4, matched=3):
        self.phones = list("abcde"[:count])
        self.times = .30 + .40*np.arange(count)
        self.start = 7.
        self.duration = self.times[-1] + .30
        self.guide = np.c_[self.start + self.times, np.ones(count)]
        self.delay = delay
        self.matched = matched
        self.rendered = []
        self.verified = []
        self.blind_errors = {}
        self.speech_error = False
        self.override = {}
        self.confidence = {}

    def render(self, take, anchors, pitch, *, intonation_mix, speech_floor):
        self.rendered.append((anchors.copy(), speech_floor))
        return np.array([len(self.rendered)]), 1000

    def posterior(self, wave, rate):
        return int(wave[0])

    def decoded(self, post):
        return self.phones[1:] if self.speech_error and post == 0 else self.phones

    def align(self, post, phones, origin=0.):
        if not post:
            return np.c_[self.times, np.ones(len(phones))]
        anchors, _ = self.rendered[post-1]
        when = anchors[1:-1, 1] + self.delay
        if post in self.override:
            when = self.guide[:, 0] + self.override[post]
        confidence = self.confidence.get(post, (np.arange(len(phones)) < self.matched).astype(float))
        return np.c_[when, confidence]

    def verify_singing(self, wave, rate, phones):
        post = int(wave[0])
        self.verified.append(post)
        errors = self.blind_errors.get(post, 0)
        if isinstance(errors, Exception):
            raise errors
        return {"edits": errors, "exact": len(phones)-errors}

    def tune(self, floor=125):
        with (patch.object(singer.sf, "read", return_value=(np.zeros(3000), 1000)),
              patch.object(singer, "edges", return_value=(0., self.duration)),
              patch.object(singer, "speech_pitch_floor", return_value=floor),
              patch.object(singer, "render_phrase", side_effect=self.render)):
            _, wave, metrics = singer.tune_line(self, Path("synthetic.wav"), self.phones, self.guide,
                                                self.start, self.start+self.duration, None)
        return int(wave[0]), metrics


@pytest.mark.parametrize("sign", [-1, 1])
def test_only_a_new_verified_render_can_recover_a_coherent_delay(sign):
    line = SyntheticLine(delay=sign*.182)
    original = line.guide.copy()
    index, metrics = line.tune()
    assert line.verified == [1, 2, 3] and index == 3
    assert metrics["short_timing_retry"] == "common_shift"
    assert metrics["prior_mean_error_ms"] == 102 and metrics["matched"] == 3
    assert metrics["mean_error_ms"] < 35 and singer.acceptable(metrics, 0.)
    assert not singer.acceptable(dict(metrics, mean_error_ms=101), 0.)
    assert metrics["blind_exact"] == 4 and metrics["blind_edits"] == 0
    np.testing.assert_array_equal(line.guide, original)
    before, after = [item[0] for item in line.rendered[-2:]]
    np.testing.assert_array_equal(before[[0, -1]], after[[0, -1]])
    np.testing.assert_array_equal(before[:, 0], after[:, 0])
    assert np.all(np.diff(after[:, 1]) > 0)
    np.testing.assert_allclose(after[1:-1, 1]-before[1:-1, 1], -sign*.0765, atol=.003)


def test_nonuniform_errors_are_refitted_locally_and_measured_again():
    line = SyntheticLine(delay=np.array([.24, -.15, .18, .0]))
    index, metrics = line.tune()
    assert index == 3 and metrics["short_timing_retry"] == "local_fit"
    assert metrics["mean_error_ms"] <= 100 < metrics["prior_mean_error_ms"]
    assert metrics["p90_ms"] < metrics["prior_p90_ms"]
    before, after = [item[0] for item in line.rendered[-2:]]
    assert after[1, 1] < before[1, 1] and after[2, 1] > before[2, 1]


@pytest.mark.parametrize("problem", ["blind", "speech", "sparse", "long", "already_passed"])
def test_ineligible_lines_keep_the_original_two_render_path(problem):
    line = SyntheticLine(count=5 if problem == "long" else 4,
                         matched=2 if problem == "sparse" else 4,
                         delay=.04 if problem == "already_passed" else .182)
    if problem == "blind":
        line.blind_errors = {1: 1, 2: 1}
    line.speech_error = problem == "speech"
    _, metrics = line.tune()
    assert line.verified == [1, 2] and "short_timing_retry" not in metrics
    assert singer.acceptable(metrics, 0.) == (problem == "already_passed")


@pytest.mark.parametrize("problem", ["word", "exception", "lost", "swapped", "late", "drift", "outlier"])
def test_recheck_rejects_a_false_improvement_and_preserves_the_original_failure(problem):
    line = SyntheticLine()
    if problem == "word":
        line.blind_errors[3] = 1
    if problem == "exception":
        line.blind_errors[3] = ValueError("unverified")
    if problem == "lost":
        line.confidence[3] = [1., 1., 0., 0.]
    if problem == "swapped":
        line.confidence[3] = [1., 1., 0., 1.]
    if problem == "late":
        line.override[3] = .110
    if problem == "drift":
        line.override[3] = [.07, -.07, .02, 0.]
    if problem == "outlier":
        line.override[3] = [.14, .08, .08, 0.]
    index, metrics = line.tune()
    assert line.verified == [1, 2, 3] and index == 2
    assert metrics["mean_error_ms"] == 102 and not singer.acceptable(metrics, 0.)
    assert "short_timing_retry" not in metrics


def test_existing_pitch_fallback_has_priority_over_a_timing_retry():
    line = SyntheticLine()
    line.override[3] = .03
    line.override[4] = .01
    index, metrics = line.tune(floor=70)
    assert [floor for _, floor in line.rendered] == [70, 70, 125, 125]
    assert index == 4 and metrics["speech_pitch_fallback"] and "short_timing_retry" not in metrics


def test_non_mandarin_path_never_runs_the_extra_trial():
    class PlainLine(SyntheticLine):
        def __getattribute__(self, name):
            if name == "verify_singing":
                raise AttributeError(name)
            return super().__getattribute__(name)

    line = PlainLine(delay=.25)
    with patch("high_sung.verify_high_sung", return_value=None):
        _, metrics = line.tune()
    assert len(line.rendered) == 2 and "short_timing_retry" not in metrics
