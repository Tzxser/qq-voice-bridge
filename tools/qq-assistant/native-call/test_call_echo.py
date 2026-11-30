import unittest
from unittest.mock import patch

import call_echo
from call_echo import PlaybackEcho, RATE, np
from conversation import SpeechSegmenter


def fixture_voice(seed):
    rng = np.random.default_rng(seed)
    t = np.arange(3*RATE, dtype=np.float32) / RATE
    pitch = 156 + 28*np.sin(t*7 + seed) + 14*np.sin(t*17)
    phase = 2*np.pi*np.cumsum(pitch) / RATE
    syllables = (np.maximum(0., np.sin(t*11+seed))**.6 + .08) * np.minimum(1., t*18)
    return (syllables * (5100*np.sin(phase) + 2000*np.sin(3*phase+.2) + 800*np.sin(6*phase) +
                         rng.normal(0, 610, len(t)))).astype("<i2")


def returned(reference):
    return np.pad(.22*reference, (2880, 740)) + np.pad(.055*reference, (3620, 0))


def process(reference, mic, packet=320):
    clock = [0.]
    echo = PlaybackEcho(clock=lambda: clock[0])
    echo.begin()
    echo.submitted(reference.tobytes())
    echo.started()
    out = bytearray()
    ended = False
    for i in range(0, len(mic), packet):
        frame = mic[i:i+packet]
        if i >= len(reference) and not ended:
            clock[0] = len(reference)/RATE
            echo.ended()
            ended = True
        clock[0] = (i+len(frame))/RATE
        out.extend(echo.filter(frame.tobytes()))
    return np.frombuffer(out, dtype="<i2").astype(np.float32)


@unittest.skipUnless(np is not None, "optional desktop audio mixer unavailable")
class EchoTests(unittest.TestCase):
    def test_delayed_reflection_is_cancelled_but_independent_voice_survives(self):
        reference = fixture_voice(1)
        echo = returned(reference).astype("<i2")
        other = np.pad(fixture_voice(2), (3200, len(echo)-len(reference)-3200))
        clean = process(reference, echo)
        power_ratio = float(clean@clean)/float(echo.astype(np.float32)@echo.astype(np.float32))
        self.assertLess(power_ratio, .025)
        self.assertEqual(SpeechSegmenter().feed(clean.astype("<i2").tobytes() + bytes(48000)), [])
        separate = process(reference, other)
        self.assertGreater(np.corrcoef(separate, other)[0,1], .985)
        mixed = process(reference, (other + echo).astype("<i2"))
        self.assertGreater(np.corrcoef(mixed, other)[0,1], .95)
        self.assertGreater(np.linalg.norm(mixed), .90*np.linalg.norm(other))

    def test_new_speaker_survives_after_echo_path_is_already_known(self):
        reference = fixture_voice(1)
        echo = returned(reference).astype("<i2")
        other = np.pad(fixture_voice(2)[:RATE], (RATE, len(echo)-2*RATE))
        mixed = process(reference, (echo + other).astype("<i2"))
        speaking = slice(RATE, 2*RATE)
        self.assertGreater(np.corrcoef(mixed[speaking], other[speaking])[0,1], .95)
        self.assertTrue(SpeechSegmenter().feed(mixed.astype("<i2").tobytes() + bytes(48000)))

    def test_only_rendered_samples_in_this_call_are_eligible(self):
        clock = [0.]
        echo = PlaybackEcho(clock=lambda: clock[0])
        ref = fixture_voice(4)
        echo.begin()
        echo.submitted(ref.tobytes())
        frame = ref[RATE:RATE+1600].tobytes()
        self.assertEqual(echo.filter(frame), frame)  # submitted but not playing
        echo.started()
        clock[0] = .12
        self.assertEqual(echo.filter(frame), frame)  # later part has not played
        echo.ended()
        clock[0] = 2.
        self.assertEqual(echo.filter(frame), frame)
        self.assertIsNone(echo.current)
        separate = PlaybackEcho()
        self.assertEqual(separate.filter(frame), frame)

    def test_renderer_lookahead_keeps_late_audio_and_drops_unplayed_tail_on_cancel(self):
        reference = np.concatenate([fixture_voice(seed) for seed in (1, 3, 4, 2)])
        echo = returned(reference).astype("<i2")
        clean = process(reference, echo, packet=1600)
        late = slice(8*RATE, 12*RATE)
        self.assertLess(np.linalg.norm(clean[late]), .10*np.linalg.norm(echo[late]))
        clock = [0.]
        route = PlaybackEcho(clock=lambda: clock[0])
        route.begin()
        route.submitted(reference.tobytes())
        route.started()
        clock[0] = 2.5
        route.ended()
        self.assertLessEqual(len(route.current.pcm), 2*(call_echo.MAX_LAG+2*call_echo.WINDOW))
        self.assertLessEqual(route.current.base+len(route.current.pcm), 5*RATE)

    def test_buffers_are_bounded_and_unaligned_input_is_preserved(self):
        echo = PlaybackEcho(clock=lambda: 0.)
        echo.begin()
        chunk = bytes(16384)
        for _ in range(300):
            echo.submitted(chunk)
        self.assertLessEqual(len(echo.current.pcm), call_echo.REFERENCE_BYTES)
        echo.started()
        self.assertEqual(echo.filter(b"\x01"), b"\x01")
        self.assertEqual(echo.filter(b"\x02"), b"\x02")
        with patch.object(call_echo, "np", None):
            self.assertEqual(echo.filter(chunk), chunk)
