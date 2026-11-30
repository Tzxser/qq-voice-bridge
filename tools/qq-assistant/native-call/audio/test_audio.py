"""Exercise process capture and fail-closed endpoint selection without calling QQ."""
import argparse
import array
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


def run_audio(*args, timeout=8, data=None):
    return subprocess.run(
        [str(options.exe), *map(str, args)],
        input=data, capture_output=True, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW,
    )


class WindowsCallAudio(unittest.TestCase):
    def test_silent_process_tree(self):
        with subprocess.Popen([options.exe, "fixture-idle", "1800"], creationflags=subprocess.CREATE_NO_WINDOW) as idle:
            result = run_audio("capture", idle.pid, 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"READY", result.stderr)
        samples = array.array("h", result.stdout)
        self.assertGreater(len(samples), 5000)
        self.assertLess(len(samples), 14000)
        # Windows' 16-bit resampler may dither a silent stream by one LSB.
        self.assertLessEqual(max(map(abs, samples)), 1)

    def test_capture_stops_when_target_exits(self):
        with subprocess.Popen([options.exe, "fixture-idle", "950"], creationflags=subprocess.CREATE_NO_WINDOW) as idle:
            start = time.monotonic()
            result = run_audio("capture", idle.pid)
            self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"READY", result.stderr)

    def test_no_broad_process_capture(self):
        for pid in ("0", str(os.getpid())):
            result = run_audio("capture", pid, 50)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertNotIn(b"READY", result.stderr)

    def test_no_default_render(self):
        with tempfile.TemporaryDirectory(prefix="life-call-silence-") as temp:
            pcm = Path(temp, "silence.pcm")
            pcm.write_bytes(bytes(3200))
            for endpoint in ("", "__missing_endpoint__"):
                result = run_audio("play", endpoint, pcm)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"selected active VB-CABLE render endpoint not found", result.stderr)

    def test_cable_catalog(self):
        result = run_audio("list-cables")
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = json.loads(result.stdout)
        self.assertIsInstance(entries, list)
        self.assertEqual(len(entries), len({entry["id"] for entry in entries}))
        for entry in entries:
            self.assertTrue(entry["name"] and entry["id"])

    def test_stdin_pcm_without_device(self):
        for data, expected in ((b"", b"expected 16kHz"), (b"x", b"expected 16kHz"),
                               (bytes(16000 * 2 * 300 + 2), b"exceeds 5 minutes"),
                               (b"\x00\x00" * 4000, b"selected active VB-CABLE render endpoint not found")):
            with self.subTest(size=len(data)):
                result = run_audio("play", "__missing_endpoint__", "-", data=data)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    def test_play_silence_on_explicit_cable(self):
        if not options.cable_id:
            self.skipTest("specify --cable-id after installing and selecting VB-CABLE")
        with tempfile.TemporaryDirectory(prefix="life-call-silence-") as temp:
            pcm = Path(temp, "silence.pcm")
            pcm.write_bytes(bytes(16000))
            result = run_audio("play", options.cable_id, pcm)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr.splitlines(), [b"PLAYING", b"PLAYED"])
            result = run_audio("play", options.cable_id, "-", data=pcm.read_bytes())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr.splitlines(), [b"PLAYING", b"PLAYED"])

    def test_cannot_verify_missing_route(self):
        self.assertNotEqual(run_audio("check-route", "__missing_endpoint__").returncode, 0)
        with subprocess.Popen([options.exe, "fixture-idle", "650"], creationflags=subprocess.CREATE_NO_WINDOW) as idle:
            refused = run_audio("capture-on-cable", idle.pid, "__missing_endpoint__", 80)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stdout, b"")
        self.assertNotIn(b"READY", refused.stderr)

    def test_guarded_capture_and_default_aliases(self):
        if not options.cable_id:
            self.skipTest("select a dedicated active VB-CABLE first")
        checked = run_audio("check-route", options.cable_id)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        with subprocess.Popen([options.exe, "fixture-open-cable-mic", options.cable_id, "1400"],
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as mic:
            self.assertEqual(mic.stderr.readline().strip(), b"READY")
            ready = run_audio("wait-call-mic", options.cable_id, mic.pid, 750)
            self.assertEqual((ready.returncode, ready.stdout.strip()), (0, b"READY"))
            start = time.monotonic()
            stable = run_audio("wait-call-mic", options.cable_id, mic.pid, 800, 400)
            self.assertEqual((stable.returncode, stable.stdout.strip()), (0, b"READY"))
            self.assertGreaterEqual(time.monotonic() - start, .39)
        with subprocess.Popen([options.exe, "fixture-open-cable-mic", options.cable_id, "230"],
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as mic:
            self.assertEqual(mic.stderr.readline().strip(), b"READY")
            brief = run_audio("wait-call-mic", options.cable_id, mic.pid, 750, 500)
            self.assertEqual((brief.returncode, brief.stdout.strip()), (0, b"NO_ACTIVE_MIC"))
        with subprocess.Popen([options.exe, "fixture-idle", "1800"], creationflags=subprocess.CREATE_NO_WINDOW) as idle:
            unused = run_audio("wait-call-mic", options.cable_id, idle.pid, 100)
            self.assertEqual((unused.returncode, unused.stdout.strip()), (0, b"NO_ACTIVE_MIC"))
            recorded = run_audio("capture-on-cable", idle.pid, options.cable_id, 1100)
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertGreater(len(recorded.stdout), 26000)
        self.assertIn(b"READY", recorded.stderr)
        for ep in json.loads(run_audio("list-cables").stdout):
            if ep["id"] != options.cable_id and ep["name"].casefold() != "cable in 16ch (vb-audio virtual cable)":
                continue
            with self.subTest(endpoint=ep["name"]):
                result = run_audio("fixture-default-cable", options.cable_id, ep["id"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"call cable is a Windows default output", result.stderr)

    def test_stream_waits_for_delayed_input_and_rejects_invalid_pcm(self):
        if not options.cable_id:
            self.skipTest("select a dedicated active VB-CABLE first")
        with subprocess.Popen([options.exe, "play-stream", options.cable_id], stdin=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as player:
            try:
                player.stdin.write(bytes(3200))
                player.stdin.flush()
                self.assertEqual(player.stderr.readline().strip(), b"PLAYING")
                time.sleep(.25)
                self.assertIsNone(player.poll())
                player.stdin.write(bytes(3200))
                player.stdin.close()
                self.assertEqual(player.wait(timeout=4), 0)
                self.assertEqual(player.stderr.read().strip(), b"PLAYED")
            finally:
                if player.poll() is None:
                    player.kill()
        for data in (b"", b"x", bytes(3201)):
            result = run_audio("play-stream", options.cable_id, data=data)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b"PLAYED", result.stderr)

    def test_first_render_starts_before_any_speech_and_finishes_on_same_stream(self):
        if not options.cable_id:
            self.skipTest("select a dedicated active VB-CABLE first")
        with subprocess.Popen([options.exe, "play-first", options.cable_id], stdin=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as player:
            try:
                self.assertEqual(player.stderr.readline().strip(), b"PREROLL")
                time.sleep(.15)
                player.stdin.write(bytes(3200))
                player.stdin.close()
                self.assertEqual(player.wait(timeout=3), 0)
                self.assertEqual(player.stderr.read().splitlines(), [b"PLAYING", b"PLAYED"])
            finally:
                if player.poll() is None:
                    player.kill()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--exe", required=True, type=Path)
    cli.add_argument("--cable-id")
    options = cli.parse_args()
    options.exe = options.exe.resolve(strict=True)
    unittest.main(argv=["test_audio.py"], verbosity=2)
