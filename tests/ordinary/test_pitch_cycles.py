import sys
from pathlib import Path
from unittest.mock import patch
import pytest
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"packages/song-cover/scripts"))
import sung_japanese as sj

@pytest.mark.parametrize("rate",[16000,22050,44100,48000])
@pytest.mark.parametrize("rise",[False,True])
def test_local_cycle_insertion(rate,rise):
    t = np.arange(rate)/rate
    hz = 236 + (t-.5)*(290 if rise else -290)
    x = .25*np.sin(2*np.pi*np.cumsum(hz)/rate)
    old = x.copy()
    y,d = sj._pitch_cycle_extension(x,rate,.421,.584,.085)
    extra = round(d*rate)
    assert .085*.90 <= d <= .085*1.25 and extra == len(y)-len(x)
    assert np.array_equal(old,x)
    assert np.array_equal(x[:round(rate*.421)],y[:round(rate*.421)])
    assert np.array_equal(x[round(rate*.584):],y[round(rate*.584)+extra:])
    assert np.isfinite(y).all() and np.max(abs(y)) <= np.max(abs(x))+.00001
    assert np.max(abs(np.diff(y))) <= np.max(abs(np.diff(x)))*1.12

@pytest.mark.parametrize("danger",["short","bounds","pause","noise","bad","excess","tiny","low","modulated"])
def test_unsupported_extension(danger):
    sr=16000
    wave=.3*np.sin(np.arange(sr)/sr*2*np.pi*220)
    left,right,minimum=.32,.44,.064
    if danger=='short':right=.33
    if danger=='bounds':left=-.05
    if danger=='pause':wave[round(.35*sr):round(.40*sr)]=0.
    if danger=='noise':wave=np.random.default_rng(918).normal(0,.03,sr)
    if danger=='bad':wave[5500]=np.nan
    if danger=='excess':minimum=.315
    if danger=='tiny':minimum=.003
    if danger=='low':wave*=.001
    if danger=='modulated':wave[int(.36*sr):]=.25*np.sin(np.arange(sr-int(.36*sr))/sr*2*np.pi*480)
    assert sj._pitch_cycle_extension(wave,sr,left,right,minimum) is None

@pytest.mark.parametrize("language,clipped,nasal",[("zh",False,False),("ja",True,False),("zh",True,True)])
def test_old_paths_do_not_use_short_cycle_repair(language,clipped,nasal):
    t=np.arange(16000)/16000
    wave=.25*np.sin(2*np.pi*200*t)
    pitch=(np.arange(0,2.2,.005),np.full(440,200.))
    source=np.array([0.,.32,.62,.80])
    target=np.array([0.,.41,.81,2.12])
    with patch.object(sj,"_vowel_extension",return_value=None),patch.object(sj,"_pitch_cycle_extension")as pulse:
        list(sj._terminal_maps(wave,16000,125,source,target,np.ones(4),pitch,language=="zh",clipped=clipped,nasal=nasal))
    pulse.assert_not_called()