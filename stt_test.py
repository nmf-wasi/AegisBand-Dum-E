import sounddevice as sd
from faster_whisper import WhisperModel
print("loading model (first run downloads about 75 MB)...")
m = WhisperModel("tiny.en", device="cpu", compute_type="int8")
input("Press Enter, then say: I am fine, but my wrist hurts  ")
a = sd.rec(5 * 16000, samplerate=16000, channels=1, dtype="float32")
sd.wait()
segs, _ = m.transcribe(a[:, 0], language="en", vad_filter=True)
print("heard:", " ".join(s.text for s in segs))
