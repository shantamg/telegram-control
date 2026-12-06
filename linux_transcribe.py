"""Transcribe a mono PCM WAV file with the server's Parakeet V3 model.

Parakeet's memory grows with the length of what it decodes at once. Measured
on hq-bot: 0.8 GB for the loaded model, 1.1 GB peak for 30 seconds, 2.2 GB
for 2 minutes and 3.7 GB for 4.4 minutes. Decoding in pieces of about
CHUNK_SECONDS, each cut at the quietest moment near its end, held a
4.5-minute note to 1.45 GB, and decoded it faster.
"""

import sys
import wave
from pathlib import Path

CHUNK_SECONDS = 30
# How far either side of a chunk's nominal end to look for a pause to cut at.
SEARCH_SECONDS = 2
FRAME_SECONDS = 0.1


def chunk_bounds(samples, rate: int) -> list[tuple[int, int]]:
    """Split audio into pieces of about CHUNK_SECONDS, cut at a quiet frame."""
    target = int(CHUNK_SECONDS * rate)
    search = int(SEARCH_SECONDS * rate)
    frame = max(1, int(FRAME_SECONDS * rate))
    total = len(samples)
    starts = [0]
    while total - starts[-1] > target + search:
        low = starts[-1] + target - search
        energies = [
            sum(int(value) * int(value) for value in samples[at : at + frame])
            for at in range(low, low + 2 * search - frame + 1, frame)
        ]
        quietest = min(range(len(energies)), key=energies.__getitem__)
        starts.append(low + quietest * frame + frame // 2)
    return list(zip(starts, starts[1:] + [total]))


def lower_own_oom_priority() -> None:
    """Volunteer as the kernel's first choice if the machine runs out of memory.

    Raising one's own score needs no privilege. The transcriber is the largest
    and most disposable process in the service: its job is kept and retried,
    whereas the hub and agent sessions lose work when they are killed.
    """
    try:
        Path("/proc/self/oom_score_adj").write_text("1000")
    except OSError:
        pass


def main() -> None:
    lower_own_oom_priority()
    import numpy as np
    import sherpa_onnx

    model = Path(sys.argv[1])
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(model / "encoder.int8.onnx"),
        decoder=str(model / "decoder.int8.onnx"),
        joiner=str(model / "joiner.int8.onnx"),
        tokens=str(model / "tokens.txt"),
        num_threads=2,
        provider="cpu",
        model_type="nemo_transducer",
    )
    with wave.open(sys.argv[2]) as audio:
        rate = audio.getframerate()
        samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2")
    pieces = []
    for start, end in chunk_bounds(samples, rate):
        stream = recognizer.create_stream()
        stream.accept_waveform(rate, samples[start:end].astype(np.float32) / 32768)
        recognizer.decode_stream(stream)
        pieces.append(stream.result.text.strip())
    print(" ".join(piece for piece in pieces if piece))


if __name__ == "__main__":
    main()
