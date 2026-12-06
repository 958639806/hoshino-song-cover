"""Read an existing full-recording Fish split only after checking its provenance and PCM."""
import contextlib
import hashlib
import json
import math
import subprocess

import imageio_ffmpeg
import numpy as np
import soundfile as sf

from cover import file_key


@contextlib.contextmanager
def pcm_stream(path, rate):
    args = [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error", "-xerror", "-threads", "1",
            "-i", str(path), "-map", "0:a:0", "-ar", str(rate), "-ac", "2", "-f", "f32le", "pipe:1"]
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            yield proc.stdout
            if proc.wait() != 0:
                raise ValueError("Incomplete audio decode")
        finally:
            proc.kill()
            proc.stdout.close()


def check_waveforms(source, upload, vocals, backing, total):
    guide, bed = sf.info(vocals), sf.info(backing)
    if (guide.format != "MP3" or bed.format != "MP3" or guide.channels != 2 or bed.channels != 2
            or guide.frames != bed.frames or guide.samplerate != bed.samplerate
            or guide.samplerate not in (44100, 48000)
            or abs(guide.frames - total * guide.samplerate) > 1):
        raise ValueError("Incompatible track metadata")
    rate = guide.samplerate
    paths = [source, vocals, backing]
    if upload is not None:
        paths.append(upload)
    if any(sf.info(path).channels != 2 for path in paths):
        raise ValueError("Incompatible recording layout")
    frames = 0
    energy = np.zeros(4, dtype=np.float64)
    min_corr = 1.
    with contextlib.ExitStack() as stack:
        streams = [stack.enter_context(pcm_stream(p, rate)) for p in paths]
        while True:
            waves = [np.frombuffer(s.read(8 * rate), dtype="<f4").reshape(-1, 2).astype(np.float64)
                     for s in streams]
            if len({len(wave) for wave in waves}) != 1:
                raise ValueError("Decoded timelines differ")
            if not len(waves[0]):
                break
            a, v, b = waves[:3]
            frames += len(a)
            power = (a*a).mean(axis=0)
            active = power > 1e-6
            for other in [v+b, *waves[3:]]:
                error = ((other-a)**2).mean(axis=0)
                if not np.all(error <= np.maximum(1e-6, .01*power)):
                    raise ValueError("Audio does not reconstruct the original at time zero")
                if active.any():
                    corr = (a*other).mean(axis=0) / np.sqrt(np.maximum(1e-20, power*(other*other).mean(axis=0)))
                    if not np.all(corr[active] >= .995):
                        raise ValueError("Audio time or content mismatch")
                    min_corr = min(min_corr, float(corr[active].min()))
            energy += [(a*a).sum(), (v*v).sum(), (b*b).sum(), (v*b).sum()]
    original, vocal, bed, shared = energy
    if (frames != guide.frames or original <= 0 or min(vocal, bed) < .001*original
            or abs(shared) >= .9*math.sqrt(vocal*bed)):
        raise ValueError("Incomplete or indistinguishable tracks")
    return {"decodedFrames": frames, "decodedRate": rate, "channels": 2,
            "minActiveSecondCorrelation": round(min_corr, 7)}


def verified_fish_split(folder, source, source_key, total):
    """Verify the Fish web checkpoint and both roles without opening the paid worker."""
    results = folder / "results"
    manifest = results / "manifest.json"
    checkpoint = folder / ".fish-web-split.json"
    vocals, backing = results / "vocals.mp3", results / "backing.mp3"
    try:
        recipe = ("fish-vocals-v1", source_key, 0, round(total*48000))
        expected = hashlib.sha256(json.dumps(recipe, separators=(",", ":")).encode()).hexdigest()
        if folder.name != expected or file_key(source) != source_key:
            return None
        uploads = [p for p in (folder / "input.mp3", folder / "input.wav") if p.is_file()]
        if len(uploads) != 1:
            return None
        upload = uploads[0]
        if any(p.is_symlink() for p in (folder.parents[2], folder.parents[1], folder.parent, folder,
                                        upload, results, manifest, checkpoint, vocals, backing)):
            return None
        upload_hash = file_key(upload)
        identity = hashlib.sha256(("split:" + upload_hash + ":").encode()).hexdigest()
        cp = json.loads(checkpoint.read_text(encoding="utf-8"))
        files = json.loads(manifest.read_text(encoding="utf-8"))
        hashes = {"vocals": file_key(vocals), "backing": file_key(backing)}
        if (cp["identity"] != identity or cp["outputs"] != hashes
                or files != {role: {"name": role+".mp3", "sha256": h} for role, h in hashes.items()}
                or len({source_key, *hashes.values()}) != 3):
            return None
        proof = check_waveforms(source, upload if source_key != upload_hash else None, vocals, backing, total)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError):
        return None
    proof.update(provider="fish-web-split-mp3-v1", startFrames=0, frames=round(total*48000),
                 sampleRate=48000, originalVocalSha256=hashes["vocals"], backingSha256=hashes["backing"],
                 uploadSha256=upload_hash, sourceSha256=source_key)
    return vocals, backing, proof
