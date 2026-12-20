import unittest
from unittest import mock

from mobiledive.config import VoiceConfig
from mobiledive.voice import classify_confirm
from mobiledive.voice.audio import (
    UtteranceSegmenter,
    _parse_ffmpeg_devices,
    make_tone_chunks,
    pcm_rms,
    recorder_command,
    wav_from_pcm,
)
from mobiledive.voice.stt import encode_multipart


class SegmenterTest(unittest.TestCase):
    def test_tone_then_silence_emits_start_and_utterance(self):
        seg = UtteranceSegmenter(threshold=450, silence_seconds=0.5, start_chunks=2, preroll_chunks=4)
        events = [seg.feed(chunk) for chunk in make_tone_chunks(amplitude=2000, seconds=0.3, silent_seconds=0.8)]
        self.assertIn("start", events)
        utterances = [e for e in events if isinstance(e, (bytes, bytearray))]
        self.assertEqual(len(utterances), 1)
        self.assertGreaterEqual(len(utterances[0]), 1600 * 6)
        # After the utterance, silence stays silent.
        self.assertIsNone(seg.feed(b"\x00" * 1600))

    def test_pure_silence_never_starts(self):
        seg = UtteranceSegmenter(threshold=450, silence_seconds=0.5)
        self.assertTrue(all(seg.feed(b"\x00" * 1600) is None for _ in range(60)))

    def test_single_loud_chunk_is_ignored(self):
        seg = UtteranceSegmenter(threshold=450, silence_seconds=0.5, start_chunks=3)
        loud = make_tone_chunks(amplitude=3000, seconds=0.05, silent_seconds=0)[0]
        self.assertIsNone(seg.feed(loud))
        for _ in range(10):
            self.assertIsNone(seg.feed(b"\x00" * 1600))

    def test_rms(self):
        self.assertEqual(pcm_rms(b"\x00" * 1600), 0.0)
        self.assertGreater(pcm_rms(make_tone_chunks(amplitude=2000, seconds=0.05, silent_seconds=0)[0]), 1000)

    def test_wav_header(self):
        wav = wav_from_pcm(b"\x00\x00" * 100)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(len(wav), 44 + 200)


class ConfirmWordsTest(unittest.TestCase):
    def test_yes_words(self):
        for word in ("确认", "确定", "好的", "可以", "执行吧", "yes", "Y", "好"):
            self.assertTrue(classify_confirm(word), word)

    def test_no_words(self):
        for word in ("取消", "不要", "不用了", "不行", "不可以", "算了", "不确定", "no", "n"):
            self.assertFalse(classify_confirm(word), word)

    def test_unclear(self):
        for word in ("", "嗯……那个", "等一下"):
            self.assertIsNone(classify_confirm(word), word)


class RecorderSelectionTest(unittest.TestCase):
    SAMPLE = (
        "Devices:\n"
        " D. = Demuxing supported\n"
        " .E = Muxing supported\n"
        " --\n"
        " DE alsa            ALSA audio output\n"
        " DE pulse           Pulse audio output\n"
        " DE sndio           sndio audio playback\n"
    )

    def test_parse_ffmpeg_devices(self):
        self.assertTrue(_parse_ffmpeg_devices(self.SAMPLE, "alsa"))
        self.assertTrue(_parse_ffmpeg_devices(self.SAMPLE, "pulse"))
        self.assertFalse(_parse_ffmpeg_devices(self.SAMPLE, "jack"))
        self.assertFalse(_parse_ffmpeg_devices("", "alsa"))

    def test_ffmpeg_alsa_selected_when_available(self):
        def fake_which(name):
            return "/usr/bin/ffmpeg" if name == "ffmpeg" else None

        with mock.patch("mobiledive.voice.audio.shutil.which", side_effect=fake_which), \
                mock.patch("mobiledive.voice.audio._ffmpeg_has_input", side_effect=lambda n: n == "alsa"), \
                mock.patch("os.path.exists", return_value=True):
            cmd, desc = recorder_command(VoiceConfig(alsa_device="default"))
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd[:4], ["ffmpeg", "-hide_banner", "-loglevel", "error"])
        self.assertIn("-f", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "alsa")
        self.assertIn("ffmpeg", desc)

    def test_no_recorder_when_nothing_available(self):
        with mock.patch("mobiledive.voice.audio.shutil.which", return_value=None):
            cmd, desc = recorder_command(VoiceConfig())
        self.assertIsNone(cmd)
        self.assertIn("无法采集麦克风", desc)


class MultipartTest(unittest.TestCase):
    def test_encode_multipart(self):
        body, ctype = encode_multipart({"model": "whisper-1", "language": "zh"}, {"file": ("audio.wav", "audio/wav", b"RIFFDATA")})
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        boundary = ctype.split("boundary=")[1].encode()
        self.assertIn(b"--" + boundary, body)
        self.assertIn(b'name="model"', body)
        self.assertIn(b"whisper-1", body)
        self.assertIn(b'filename="audio.wav"', body)
        self.assertIn(b"RIFFDATA", body)
        self.assertTrue(body.rstrip().endswith(b"--" + boundary + b"--"))


if __name__ == "__main__":
    unittest.main()