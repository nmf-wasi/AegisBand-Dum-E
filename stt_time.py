import time
t0 = time.time()
def lap(msg): print(f"[{time.time()-t0:5.1f}s] {msg}", flush=True)
lap("importing")
import numpy as np, sounddevice as sd
from faster_whisper import WhisperModel
lap("imports done; loading model (first run downloads about 75 MB, wait up to 2 min)")
m = WhisperModel("tiny.en", device="cpu", compute_type="int8")
lap("model loaded")
lap("recording 5 s: SAY SOMETHING NOW")
a = sd.rec(5 * 16000, samplerate=16000, channels=1, dtype="float32"); sd.wait()
lap(f"recorded, max level {float(abs(a).max()):.3f}")
segs, _ = m.transcribe(a[:, 0], language="en", beam_size=1, vad_filter=True)
text = " ".join(s.text for s in segs)
lap(f"transcribed: {text!r}")
