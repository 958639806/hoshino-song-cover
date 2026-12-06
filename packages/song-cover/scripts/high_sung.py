"""Check high-register Japanese singing on two slowed copies of the delivered waveform."""
import numpy as np
import parselmouth as pm


def verify_high_sung(rec, wave, rate, phones, left, guide, keep, weights, metrics, guide_per):
    """Return corroborated metrics for this unchanged waveform, or None."""
    from sung_japanese import acceptable, phone_errors

    if (hasattr(rec, "verify_singing") or acceptable(metrics, guide_per) or
            metrics["speech_per"] > .30 or len(phones) < 4 or not .35 <= len(wave) / rate <= 12):
        return None
    pitch = pm.Sound(wave, rate).to_pitch_ac(time_step=.01, pitch_floor=75, pitch_ceiling=900)
    voiced = pitch.selected_array["frequency"]
    voiced = voiced[voiced > 0]
    if len(voiced) < 10 or np.median(voiced) < 310:
        return None

    observations = []
    for factor in (.60, .66):
        # Lowering the effective sample rate stretches time on the recognition
        # copy. Map each landmark back onto the original output timeline.
        adjusted_rate = round(rate * factor)
        posterior = rec.posterior(wave, adjusted_rate)
        decoded = rec.decoded(posterior)
        try:
            marks = rec.align(posterior, phones)
        except ValueError:
            return None
        times = left + marks[:, 0] * (adjusted_rate / rate)
        match = phone_errors(phones, decoded)
        if match["edits"] > .45 * len(phones) or match["exact"] < .55 * len(phones):
            return None
        observations.append((times, marks[:, 1], match, decoded))
    first, second = observations
    if phone_errors(first[3], second[3])["edits"] > .35 * len(phones):
        return None
    shared = keep & (first[1] > .24) & (second[1] > .24)
    if shared.sum() < .40 * len(phones) or np.max(np.abs(first[0][shared] - second[0][shared])) > .07:
        return None
    # Each credited phone must have a real guide/reading anchor and both
    # recognitions. Use the larger time error for each of those phones.
    error = np.maximum(np.abs(first[0][shared] - guide[shared, 0]),
                       np.abs(second[0][shared] - guide[shared, 0]))
    mae = float(np.average(error, weights=weights[shared]))
    edits = max(first[2]["edits"], second[2]["edits"])
    per = edits / len(phones)
    score = per + .30 * metrics["speech_per"] + .45 * (1 - shared.mean()) + 2 * mae
    checked = dict(metrics, high_register_verifier="two-slow-copies-v1", direct_sung_per=metrics["sung_per"],
                   direct_matched=metrics["matched"], matched=int(shared.sum()), mean_error_ms=round(mae * 1000),
                   p90_ms=round(float(np.quantile(error, .9)) * 1000), sung_phone_edits=edits,
                   sung_phone_exact=min(first[2]["exact"], second[2]["exact"]), sung_per=round(per, 4),
                   copy_edits=[first[2]["edits"], second[2]["edits"]], score=round(score, 5))
    return checked if acceptable(checked, guide_per) else None
