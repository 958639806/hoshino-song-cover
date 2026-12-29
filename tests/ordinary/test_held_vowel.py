"""Synthetic tests for a saturated Mandarin final without any recording or service."""
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"packages/song-cover/scripts"))
import sung_japanese as sj


@pytest.mark.parametrize('case',['good','unreliable','early','scatter','unvoiced','gaps','starts_voiced','too_short','not_capped','no_space','infinite'])
def test_only_supported_vowel(case):
 x=np.array([0.,.31,.66,.98,1.21])
 a=np.array([0.,.91,1.30,1.85,3.])
 g=np.array([[.11,0],[.9,.9],[1.3,.9],[1.7,.7]])
 good=np.array([False,True,True,True])
 error=np.array([0.,.015,-.012,-.51])
 t=np.arange(.002,1.30,.005)
 v=np.where(t>1.06,200.,0.)
 if case=='unreliable': good[-1]=False
 if case=='early': error[-1]=.50
 if case=='scatter': error[1]=.19
 if case=='unvoiced':v[:]=0
 if case=='gaps':v[(t>=1.11)&(t<1.2)]=0
 if case=='starts_voiced':v[:]=200
 if case=='too_short':x[-1]=1.12;a[-2]=a[-1]-.7
 if case=='not_capped':a[-2]=1.94
 if case=='no_space':a[-3]=1.65
 if case=='infinite':g[-1,0]=np.inf
 track=SimpleNamespace(xs=lambda:t,selected_array={'frequency':v,'strength':(v>0)*.96})
 orig=[y.copy() for y in (x,a,g,good,error)]
 with patch.object(sj.pm,'Sound') as sound:
  sound.return_value.to_pitch_ac.return_value=track
  res=sj._held_tail_map(np.zeros(30),44100,125,x,a,g,good,error)
 assert all(np.array_equal(p,q)for p,q in zip(orig,(x,a,g,good,error)))
 if case!='good':
  assert res is None
  return
 assert np.array_equal(res[[0,-1]],np.column_stack((x,a))[[0,-1]])
 assert np.array_equal(res[:-3],np.column_stack((x,a))[:-2])
 ratio=np.diff(res[:,1])/np.diff(res[:,0])
 assert abs(ratio[-2]-1)<1e-6 and 5<ratio[-1]<=9.
 assert np.all(ratio>0) and res[-3,1]==g[-1,0]
@pytest.mark.parametrize('case',['pass','swapped','silent','mispronounced','missing','drift','late','too_many_errors','exception','bad_wave','bad_length','worse'])
def test_recheck_protects_prior_evidence(case):
 source=np.array([.09,.31,.66,.98])
 guide=np.c_[[.11,.9,1.3,1.7],[.003,.95,.98,.86]]
 phones=list('abcd')
 class Reader:
  k=0
  def posterior(self,wave,rate):
   return self.k
  def decoded(self,post):
   return phones[2:] if case=='too_many_errors' and post>3 else phones
  def align(self,post,phones,origin=0.):
   if not post:return np.c_[source,np.ones(4)]
   obs=guide.copy()
   if post<=3:obs[-1,0]+=.52
   elif case=='swapped':obs[-1,1]=0
   elif case=='late':obs[-1,0]+=.165
   elif case=='drift':obs[1,0]+=.117
   elif case=='worse':obs[1:,0]+=.20
   elif case=='silent':obs[:,1]=0.
   return obs
  def verify_singing(self,wave,rate,phones):
   if self.k>3 and case=='exception':raise ValueError('unverified')
   return dict(edits=int(self.k>3 and case=='mispronounced'),exact=3 if case=='missing'and self.k>3 else 4)
  def render(self,*args,**kwargs):
   self.k+=1
   wave=np.full(3000,.1*self.k)
   if self.k==4 and case=='bad_length':wave=wave[1:]
   if self.k==4 and case=='bad_wave':wave[-1]=np.nan
   return wave,1000
 reader=Reader()
 t=np.arange(.002,1.30,.005);v=np.where(t>1.06,200.,0.)
 track=SimpleNamespace(xs=lambda:t,selected_array={'frequency':v,'strength':(v>0)*.96})
 with (patch.object(sj.pm,'Sound') as sound,patch.object(sj.sf,'read',return_value=(np.zeros(2000),1000)),
       patch.object(sj,'edges',return_value=(0.,1.21)),patch.object(sj,'speech_pitch_floor',return_value=125),
       patch.object(sj,'render_phrase',side_effect=reader.render)):
  sound.return_value.to_pitch_ac.return_value=track
  _,wave,report=sj.tune_line(reader,Path('synthetic.wav'),phones,guide,0.,3.,None)
 assert reader.k==4 and sj.acceptable(report,0.)==(case=='pass')
 if case=='pass':
  assert report["short_timing_retry"]=='held_vowel' and report['matched']==3
  assert wave[0]==.1 and wave[-1]==.4
 else:
  assert "short_timing_retry" not in report and np.all(wave==.1)
