"""Remove a waveform copy of this call's recent playback. All buffers are volatile."""
import time

try:
    import numpy as np  # already supplied by the desktop speech environment
except ImportError:
    np = None


RATE = 16000
FRAME = 320                     # 20 ms
WINDOW = 960                    # compare up to 60 ms of the actual waveform
MAX_LAG = RATE                  # a returned audio packet may trail playback by up to a second
REFERENCE_BYTES = 2 * RATE * 120  # the renderer already caps each spoken utterance at 120 seconds


def _best(window, target):
    """Find the highest normalized correlation over complete alignments."""
    n = len(target)
    centered = target - target.mean()
    power = float(centered @ centered)
    if power < n * 9 ** 2:
        return None
    dot = np.correlate(window, centered, mode="valid")
    sums = np.empty(len(window) + 1, dtype=np.float64)
    squares = np.empty_like(sums)
    sums[0] = squares[0] = 0
    np.cumsum(window, dtype=np.float64, out=sums[1:])
    np.cumsum(window * window, dtype=np.float64, out=squares[1:])
    variance = squares[n:] - squares[:-n] - (sums[n:] - sums[:-n]) ** 2 / n
    scores = dot * dot / np.maximum(variance, n * 16 ** 2)
    index = int(scores.argmax())
    return index, float(scores[index]) / power


class _Reference:
    def __init__(self):
        self.pcm = bytearray()
        self.base = self.sent = 0  # byte offsets within this utterance
        self.start = self.end = None
        self.lag = None
        self.path = None

    def submit(self, data, now):
        data = memoryview(data).cast("B")
        if self.start is not None:
            # Trim occasionally. Keep past audio even if a producer writes well
            # ahead of its renderer; submitted future samples must never match.
            discard = int((now - self.start) * RATE) - MAX_LAG - 2 * WINDOW
            count = min(len(self.pcm), max(0, 2 * discard - self.base)) & ~1
            if count >= RATE:
                del self.pcm[:count]
                self.base += count
        if not self.pcm:
            self.base = self.sent
        if self.base + len(self.pcm) == self.sent:
            self.pcm.extend(data[:REFERENCE_BYTES - len(self.pcm)])
        self.sent += len(data)

    def finish(self, now):
        self.end = now
        if self.start is None:
            self.pcm.clear()
            return
        # A cancelled renderer may have accepted more than it played. Retain
        # only the recent audible interval needed for the acoustic tail.
        stop = max(self.base, min(self.base+len(self.pcm), 2*int((now-self.start)*RATE)))
        del self.pcm[stop-self.base:]
        keep = max(self.base, stop - 2*(MAX_LAG + 2*WINDOW))
        del self.pcm[:keep-self.base]
        self.base = keep

    def _tracked(self, ref, observed, n, expected):
        """Recheck a previously measured direct path and its short reflection."""
        if self.path is None:
            return None
        lag, shift, primary, bounce = self.path
        center = expected - lag - len(observed)
        left = max(0, -shift, center - 160)
        right = min(len(ref), len(ref) - shift, center + 160 + len(observed))
        if right-left < len(observed):
            return None
        predicted = primary * ref[left:right]
        if bounce:
            predicted += bounce * ref[left+shift:right+shift]
        match = _best(predicted, observed)
        if match is None or match[1] < .996:
            return None
        pos = match[0]
        predicted = predicted[pos:pos+len(observed)]
        scale = float(predicted @ observed) / max(1., float(predicted @ predicted))
        if not .8 <= scale <= 1.25:
            return None
        self.path = (expected - left - pos - len(observed), shift, primary, bounce)
        return observed[-n:] - scale * predicted[-n:]

    def match(self, observed, frame_samples, now):
        if self.start is None:
            return None
        clock_end = int((now - self.start) * RATE)
        base = self.base // 2
        low = max(base if base else -1600, clock_end - MAX_LAG - len(observed))
        available = (self.base + len(self.pcm)) // 2
        if self.end is not None:
            available = min(available, int((self.end - self.start) * RATE))
        end = min(clock_end, available + (1600 if self.end is not None else 0))
        left, right = max(base, low), min(available, end)
        if self.base & 1 or right <= left or end - low < len(observed):
            return None
        ref = np.frombuffer(self.pcm, dtype="<i2", offset=2*(left-base), count=right-left).astype(np.float32)
        # Silence before first playback and after its acknowledged end is known:
        # a room reflection can still ring while the direct signal is silent.
        if left != low or right != end:
            ref = np.pad(ref, (left-low, end-right))
        tracked = self._tracked(ref, observed, frame_samples, clock_end-low)
        if tracked is not None:
            return np.clip(np.rint(tracked), -32768, 32767).astype("<i2").tobytes()
        match = _best(ref, observed)
        if match is None or match[1] < .80:
            return None
        index, score = match
        first = ref[index:index+len(observed)]
        first = first - first.mean()
        y = observed - observed.mean()
        a = float(first @ y) / max(1., float(first @ first))
        if not .012 <= abs(a) <= 2:
            return None
        shift = 0
        b = 0.
        residual = y - a * first
        if score < .996:
            # A short delayed reflection can be audible after the direct echo.
            # Only fit a second copy of the same reference, near the first lag.
            left = max(0, index - 1600)
            right = min(len(ref), index + 1600 + len(y))
            bounce = _best(ref[left:right], residual)
            if bounce and bounce[1] > .35:
                start = left + bounce[0]
                second = ref[start:start+len(y)]
                second = second - second.mean()
                shared = float(first @ second) / max(1., float(first @ first))
                orthogonal = second - shared * first
                gain = float(residual @ orthogonal) / max(1., float(orthogonal @ orthogonal))
                if abs(gain) <= abs(a) * .9:
                    shift = start - index
                    b = gain
                    residual = residual - b * orthogonal
                    a -= b * shared
        explained = 1 - float(residual @ residual) / max(1., float(y @ y))
        if explained < .95:
            return None
        lag = clock_end - (low + index + len(y))
        stable = self.lag is not None and abs(self.lag - lag) < RATE * .025
        self.lag = lag
        if not stable:
            return None
        if explained >= .996:
            self.path = lag, shift, a, b
        # Preserve independent voice at the end of the analysis window, even
        # if most of the window still consists of a loud correlated echo.
        pos = index + len(y) - frame_samples
        tail = observed[-frame_samples:] - a * ref[pos:pos+frame_samples]
        if b:
            tail -= b * ref[pos+shift:pos+shift+frame_samples]
        return np.clip(np.rint(tail), -32768, 32767).astype("<i2").tobytes()


class PlaybackEcho:
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.current = self.previous = None
        self.heard = b""
        self.last = None
        self.odd = False

    def begin(self):
        if self.current is not None and self.current.start is not None:
            self.ended()
            self.previous = self.current
        self.current = _Reference()

    def submitted(self, pcm):
        if np is not None and self.current is not None:
            self.current.submit(pcm, self.clock())

    def started(self):
        if self.current is not None and self.current.start is None:
            self.current.start = self.clock()

    def ended(self):
        if self.current is not None and self.current.end is None:
            self.current.finish(self.clock())

    def filter(self, pcm):
        now = self.clock()
        for name in ("previous", "current"):
            clip = getattr(self, name)
            if clip is not None and clip.end is not None and now - clip.end > 1.1:
                setattr(self, name, None)
        refs = [x for x in (self.current, self.previous) if x is not None and x.start is not None]
        aligned = not self.odd and len(pcm) % 2 == 0
        self.odd ^= len(pcm) % 2
        if not aligned or not refs or np is None:
            self.heard = b""
            return pcm
        if self.last is None or abs(now - self.last - len(pcm) / (2*RATE)) > .10:
            self.heard = b""
        self.last = now
        output = bytearray()
        for start in range(0, len(pcm), 2*FRAME):
            frame = pcm[start:start+2*FRAME]
            self.heard = (self.heard + frame)[-2*WINDOW:]
            if len(self.heard) >= 4*FRAME:
                heard = np.frombuffer(self.heard, dtype="<i2").astype(np.float32)
                end = now - (len(pcm) - start - len(frame)) / (2*RATE)
                for clip in refs:
                    clean = clip.match(heard, len(frame)//2, end)
                    if clean is not None:
                        frame = clean
                        break
            output.extend(frame)
        return bytes(output)
