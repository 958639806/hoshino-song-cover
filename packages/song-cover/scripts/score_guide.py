"""Render explicitly timed Japanese syllables for a verified recording edition."""
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path

import numpy as np
import parselmouth as pm
from parselmouth.praat import run
import soundfile as sf

from phrase_cover import render_phrase, transpose_pitch
from sung_japanese import acceptable, edges, phone_errors


@lru_cache(maxsize=1)
def _catalog():
    return json.loads(Path(__file__).with_name("score_cues.json").read_text(encoding="utf-8-sig"))


def find_cue(source_sha, words):
    catalog = _catalog()
    if source_sha != catalog.get("recordingSha256") or words not in catalog["lines"]:
        return None
    entry = catalog["lines"][words]
    start = entry["mvStart"] - catalog["mvLeadSeconds"]
    end = start + sum(duration for duration, _ in entry["slots"])/100
    return {"start": start, "end": end, "slots": entry["slots"]}


def _targets(cue, phones, spoken, span):
    start, stop = cue["start"], cue["end"]
    seq = [p for _, text in cue["slots"] for p in text.split()]
    if seq != list(phones):
        raise ValueError("此音节谱与实际歌词的读音不同。")
    timing, anchors, rests = [], [(span[0], start)], []
    begin = start
    for duration, text in cue["slots"]:
        tokens = text.split()
        end = begin + duration/100
        if tokens:
            nucleus = next(i for i, p in enumerate(tokens) if p in ('a','i','u','e','o','N'))
            # Use a consonant onset and the first vowel as warping anchors. Let
            # following consonants and long vowels keep the take's articulation.
            group_start = len(timing)
            for j in range(len(tokens)):
                t = (begin + .012 + .020*j if j < nucleus else
                     begin + min((end-begin)*.38, .085) + .028*(j-nucleus))
                timing.append(t)
                if j == 0 or j == nucleus:
                    anchors.append((spoken[group_start+j, 0], t))
        else:
            rests.append((begin, end))
        begin = end
    anchors.append((span[1], stop))
    return np.array(anchors), np.array(timing), rests


def _silence_rests(wave, rate, start, rests):
    for left, right in rests:
        a, b = np.rint((np.array([left, right])-start)*rate).astype(int)
        fade = min(round(.008*rate), (b-a)//2)
        if fade:
            wave[a:a+fade] *= np.linspace(1.,0.,fade)
            wave[b-fade:b] *= np.linspace(0.,1.,fade)
        wave[a+fade:b-fade] = 0.


def _restore_for_checking(wave, rate, anchors, phones, rec, hz):
    # Check the delivered samples after removing the known timing curve and
    # high pitch. No samples or pitch from the original Fish take are used.
    stream = BytesIO()
    stream.name = "rendered.wav"
    sf.write(stream, wave, rate, format="WAV", subtype="PCM_24")
    stream.seek(0)
    timeline = anchors[:,1]-anchors[0,1]
    timeline[-1] = len(wave)/rate
    original = anchors[:,0]
    run("random_initializeWithSeedUnsafelyButPredictably (1)")
    normal, sr = render_phrase(stream, np.c_[timeline, original], (original, np.full(len(original), hz)))
    post = rec.posterior(normal, sr)
    points = rec.align(post, phones)
    points[:,0] = np.interp(points[:,0]+original[0], original, anchors[:,1])
    return phone_errors(phones, rec.decoded(post)), points


def tune_score_line(rec, take, phones, cue, signal, rate, t0, *, transpose_semitones=0):
    start, end = cue["start"], cue["end"]
    if start < t0-.001 or end > t0+len(signal)/rate+.001:
        raise ValueError("原唱音频没有覆盖整条音节谱。")
    speech, sr = sf.read(take,always_2d=True)
    speech = speech.mean(axis=1)
    if sr != 44100:
        raise ValueError("调音所用念词的采样率有误。")
    speech_post = rec.posterior(speech, sr)
    spoken = rec.align(speech_post, phones)
    source_errors = phone_errors(phones, rec.decoded(speech_post))
    n = len(phones)
    if source_errors['edits'] > .20*n or source_errors['exact'] < .78*n:
        raise ValueError("当前念词的实际读音与音节谱不符。")
    anchors, targets, rests = _targets(cue, phones, spoken, edges(speech, sr, spoken))
    sound = pm.Sound(signal, rate)
    pitch = sound.to_pitch_ac(time_step=.005,pitch_floor=220,pitch_ceiling=1000)
    hz = pitch.selected_array['frequency']
    voiced = hz > 0
    if voiced.sum() < 8:
        raise ValueError("原唱没有足够的有声音高。")
    guide_post = rec.posterior(signal,rate)
    guide = rec.align(guide_post,phones,t0)
    guide_err = phone_errors(phones,rec.decoded(guide_post))
    guide_hits = (guide[:,1]>.24) & (abs(guide[:,0]-targets)<.12)
    if guide_hits.sum() < max(3,.22*n):
        slower = []
        for factor in (.66, .72):
            post = rec.posterior(signal,round(rate*factor))
            evidence = rec.align(post,phones)
            evidence[:,0] = t0+evidence[:,0]*factor
            slower.append((evidence,phone_errors(phones,rec.decoded(post))))
        hits = [(m[:,1]>.24) & (abs(m[:,0]-targets)<.12) for m,_ in slower]
        overlap = hits[0] & hits[1] & (abs(slower[0][0][:,0]-slower[1][0][:,0])<.065)
        if overlap.sum() > guide_hits.sum():
            guide_hits = overlap
            guide_err = max((item[1] for item in slower), key=lambda e:e['edits'])
    if guide_hits.sum() < max(3,.22*n):
        raise ValueError("原唱的可辨音素与音节谱的节奏不一致。")
    run("random_initializeWithSeedUnsafelyButPredictably (1)")
    melody = transpose_pitch((pitch.xs()[voiced]+t0, hz[voiced]), transpose_semitones)
    wave, wr = render_phrase(take, anchors, melody)
    _silence_rests(wave,wr,start,rests)
    direct_post = rec.posterior(wave, wr)
    direct = phone_errors(phones,rec.decoded(direct_post))
    check = [_restore_for_checking(wave, wr, anchors, phones, rec, f0) for f0 in (220.,275.)]
    quality = [q for q, _ in check]
    marks = [m for _, m in check]
    checked = (spoken[:,1]>.24) & (marks[0][:,1]>.24) & (marks[1][:,1]>.24)
    # Both independent normalization settings must locate the same sounds.
    checked &= abs(marks[0][:,0]-marks[1][:,0])<.085
    errors = np.maximum(abs(marks[0][:,0]-targets),abs(marks[1][:,0]-targets))
    confirmed = checked & (errors<=.12)
    if any(confirmed[section].sum() < .40*len(confirmed[section]) for section in (slice(None,n//2),slice(n//2,None))):
        raise ValueError("回听成品时音素在前半或后半与音节谱对不上。")
    errs = errors[confirmed]
    worst_edits = max(q['edits'] for q in quality)
    fewest_exact = min(q['exact'] for q in quality)
    if worst_edits > .30*n or fewest_exact < .72*n:
        raise ValueError("两份成品回听中的咬字未通过检查。")
    score = worst_edits/n + .30*source_errors['edits']/n + .45*(1-confirmed.mean()) + 2*errs.mean()
    metrics = dict(phones=n, matched=int(confirmed.sum()), mean_error_ms=round(float(errs.mean())*1000),
                   p90_ms=round(float(np.quantile(errs,.9))*1000), speech_phone_edits=source_errors['edits'],
                   speech_phone_exact=source_errors['exact'], speech_per=round(source_errors['edits']/n,4),
                   sung_phone_edits=worst_edits,sung_phone_exact=fewest_exact,sung_per=round(worst_edits/n,4),
                   sung_verifier='score-restored-two-pitches-v1',direct_sung_per=round(direct['edits']/n,4),
                   direct_sung_exact=direct['exact'], normalized_checks=quality, score_guide_matches=int(guide_hits.sum()),
                   guide_phone_edits=guide_err['edits'],guide_phone_exact=guide_err['exact'],
                   guide_per=round(guide_err['edits']/n,4), start=round(start,5),end=round(end,5),score=round(float(score),5))
    if not acceptable(metrics,metrics['guide_per']):
        raise ValueError("成品的音素定位或咬字未通过检查。")
    return float(score), wave, metrics
