"""Acoustic and end-to-end checks for the ordinary worker's one-key policy."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
import auto_key
import fish_lines
import key_backing
import sung_japanese
import worker

RATE = 44100


def profile(a,b,c):
    return dict(p10=a,p50=b,p90=c)


def tone(hz, seconds=1.):
    t = np.arange(round(RATE*seconds))/RATE
    return .25*np.sin(2*np.pi*hz*t) + .05*np.sin(4*np.pi*hz*t)


class KeyChoice(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_range_controls_selection_without_voice_names(self):
        song = profile(232.5,346.4,463.3)
        for voice, move in [(profile(81,118,172),-12), (profile(230,293,384),0), (profile(255,301,354),0)]:
            actual = auto_key.choose_key(voice,song,True)
            self.assertEqual((actual['vocalSemitones'],actual['backingSemitones']), (move,0))
        speech = profile(165,210,270)
        for center, sign in [(180,1),(380,-1)]:
            melody = profile(center*.73,center,center*1.35)
            plan = auto_key.choose_key(speech,melody,True)
            self.assertGreater(sign * plan['backingSemitones'],0)
            self.assertEqual(plan['vocalSemitones'],plan['backingSemitones'])
        for center in range(95,660,5):
            for available in [True,False]:
                plan = auto_key.choose_key(speech,profile(center*.76,center,center*1.34),available)
                self.assertTrue(auto_key.valid_plan(plan))
                self.assertEqual((plan['vocalSemitones']-plan['backingSemitones'])%12,0)
                if not available:
                    self.assertEqual(plan['backingSemitones'],0)

    def test_weak_evidence_invalid_values_and_repeated_words_never_force_a_shift(self):
        valid = profile(140,180,220)
        for bad in (None,{},profile(100,90,220),profile(70,float('nan'),210),profile(0,160,220)):
            self.assertEqual(auto_key.choose_key(bad,valid,True)['vocalSemitones'],0)
        source = self.root/'voice.wav'
        for signal in (np.zeros(RATE*3),tone(350,3)):
            sf.write(source,signal,RATE)
            fetch = Mock(side_effect=AssertionError)
            plan,count = auto_key.plan_cover(source,0,0,3,[(0.,1.,'a'),(1.,3.,'a')],fetch,True)
            self.assertEqual((plan['vocalSemitones'],count),(0,0))
            fetch.assert_not_called()

    def test_requested_interval_and_reliable_takes_only(self):
        path = self.root/'guide.wav'
        sf.write(path,np.r_[tone(125,4),tone(380,4),tone(125,4)],RATE)
        subset = auto_key.guide_profile(path,9.,13.,4.,[(9,21,'a')])
        self.assertAlmostEqual(subset['p50'],380.,delta=.7)
        speech = []
        for i,hz in enumerate([110,114,360]):
            x = self.root/f'{i}.wav'
            sf.write(x,tone(hz),RATE)
            speech.append(x)
        self.assertLess(auto_key.speech_profile(speech)['p50'],120.)
        self.assertIsNone(auto_key.speech_profile([speech[0],speech[0]]))
        self.assertIsNone(auto_key.speech_profile(speech[1:]))

    def test_prepare_failure_never_mismatches_the_two_stems(self):
        plan = auto_key.choose_key(profile(165,210,270),profile(241,330,445),True)
        self.assertNotEqual(plan['backingSemitones'],0)
        with patch.object(worker,'transposed_backing',side_effect=ValueError('encoder failed')):
            safe,source = worker.prepared_key(plan,self.root/'bed.wav',self.root)
            self.assertEqual(source,self.root/'bed.wav')
            self.assertEqual(safe['backingSemitones'],0)
            self.assertEqual(safe['vocalSemitones']%12,0)
            self.assertTrue(safe['backingFallback'])
        for invalid in [dict(plan,backingSemitones=0),dict(plan,vocalSemitones=True),dict(plan,version='old')]:
            with self.assertRaises(ValueError):
                worker.prepared_key(invalid,self.root/'bed.wav',self.root)

    def test_full_worker_publishes_shifted_stems_with_one_plan_and_reuses_archive(self):
        if not key_backing.backing_available():
            self.skipTest('No pitch-preserving backing filter')
        work,media = self.root/'jobs', self.root/'media'
        work.mkdir()
        source = self.root/'song.wav'
        melody = np.concatenate([tone(hz) for hz in (240,330,446,330)])
        sf.write(source,melody,RATE)
        parts = [(0.,1.,'一'),(1.,2.,'二'),(2.,3.,'二'),(3.,4.,'三')]
        key = worker.digest(worker.file_key(source),0.,4.)
        stems = work/'cache/stems'/key
        stems.mkdir(parents=True)
        sf.write(stems/'guide.wav',melody,RATE)
        sf.write(stems/'back.wav',tone(220,4),RATE)
        row = {}
        def take(base,text,lang,voice_id):
            self.assertEqual(voice_id,'1'*32)
            f = self.root/(text+'.wav')
            self.assertFalse(f.exists())
            sf.write(f,np.r_[tone(165,.25),tone(210,.5),tone(270,.25)],RATE)
            return f,True
        def sing(base,guide,origin,lines,start,seconds,dest,*,plan_key,**kwargs):
            move, fresh = plan_key()
            self.assertEqual(fresh,3)
            self.assertLess(move,0)
            row['move'] = move
            sf.write(dest,tone(330*2**(move/12),seconds),RATE)
            return dict(fish_requests=fresh,transpose_semitones=move)
        def premix(work,guide,offset,dry,bed,*args):
            plan = args[-1]
            self.assertEqual(plan['backingSemitones'],row['move'])
            y,s = sf.read(bed)
            self.assertEqual(len(y),4*RATE)
            peak = np.argmax(abs(np.fft.rfft(y*np.hanning(len(y)))))*s/len(y)
            self.assertAlmostEqual(peak,220*2**(row['move']/12),delta=1.)
            return dry,bed,{'diction':{'residual_level_db':0.}}
        args=SimpleNamespace(song='123',voice='test',audio=None,artist=None,lyrics=None,method='fish',start=None,
                             seconds=None,full=True,backing_db=None,backing_trim_db=0.)
        with patch.multiple(worker,BASE=work,MEDIA=media,recording_title=Mock(return_value='test'),
                get_input_recording=Mock(return_value=('123',source)),cover_lyrics=Mock(return_value=parts),
                resolve_voice=Mock(return_value='1'*32),voice_catalog=Mock(return_value=[]),
                prepare_mix=premix), patch.object(fish_lines,'get_take',side_effect=take) as get, \
                patch.object(sung_japanese,'sing',side_effect=sing) as vocalist, \
                patch.dict(os.environ,{worker.JOB_ENV:'e'*24}), contextlib.redirect_stdout(io.StringIO()) as results:
            worker.make_cover(args)
            worker.make_cover(args)
        self.assertEqual(get.call_count,3)
        vocalist.assert_called_once()
        first,second=[json.loads(l) for l in results.getvalue().splitlines() if l.startswith('{')]
        self.assertFalse(first['finished_cache_hit'])
        self.assertTrue(second['finished_cache_hit'])
        self.assertEqual(first['autoKey'],second['autoKey'])
        receipt = json.loads((work/'background/rendered-ranges'/('e'*24+'.json')).read_bytes())
        self.assertEqual(receipt['autoKey'],first['autoKey'])
        dry, = (work/'cache/jobs').glob('*/sung.wav')
        self.assertEqual(worker.saved_key(dry.parent,dry),first['autoKey'])
        dry.write_bytes(b'foreign')
        self.assertIsNone(worker.saved_key(dry.parent,dry))


if __name__ == '__main__':
    unittest.main()
