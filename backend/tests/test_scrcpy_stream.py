import io
import unittest
from unittest import mock

from mobiledive.config import DeviceConfig
from mobiledive.device import scrcpy_stream
from mobiledive.device.base import DeviceError
from mobiledive.device.mock import MockDevice
from mobiledive.device.scrcpy_stream import (
    FrameBus,
    ScrcpyStreamDevice,
    read_png,
)


class PngStreamTest(unittest.TestCase):
    def test_read_png_returns_exact_frame_and_leaves_rest(self):
        png = MockDevice("900x1600").capture().png
        stream = io.BytesIO(png + b"NEXT")
        self.assertEqual(read_png(stream), png)
        self.assertEqual(stream.read(), b"NEXT")

    def test_read_png_handles_short_pipe_reads(self):
        png = MockDevice("900x1600").capture().png

        class DribbleStream:
            def __init__(self, data):
                self.data = data
                self.pos = 0

            def read(self, n):
                n = min(n, 7)  # simulate unbuffered FileIO returning short reads
                chunk = self.data[self.pos:self.pos + n]
                self.pos += len(chunk)
                return chunk

        self.assertEqual(read_png(DribbleStream(png + b"TAIL")), png)

    def test_read_png_rejects_bad_signature(self):
        with self.assertRaises(ValueError):
            read_png(io.BytesIO(b"not-a-png-data"))

    def test_frame_bus_latest(self):
        bus = FrameBus()
        bus.put(b"one")
        seq, ts, png = bus.latest()
        self.assertEqual((seq, png), (1, b"one"))
        self.assertGreater(ts, 0)
        bus.put(b"two")
        self.assertEqual(bus.latest()[2], b"two")


class ScrcpyOptionsTest(unittest.TestCase):
    def test_options_never_create_virtual_display(self):
        dev = ScrcpyStreamDevice(DeviceConfig(scrcpy_version="4.1", scrcpy_max_size=1280, scrcpy_max_fps=30))
        dev._scid = "abcd1234"
        opts = dev._server_options()
        self.assertNotIn("new_display", " ".join(opts))
        self.assertFalse(any(o.startswith("display_id=") for o in opts))
        self.assertIn("raw_stream=true", opts)
        self.assertIn("video_codec=h264", opts)
        self.assertIn("tunnel_forward=true", opts)
        self.assertIn("control=false", opts)
        self.assertIn("max_size=1280", opts)
        self.assertIn("max_fps=30", opts)
        self.assertEqual(opts[0], "4.1")
        self.assertIn("scid=abcd1234", opts)

    def test_max_size_zero_means_native_resolution(self):
        dev = ScrcpyStreamDevice(DeviceConfig(scrcpy_max_size=0))
        dev._scid = "abc"
        self.assertFalse(any(o.startswith("max_size=") for o in dev._server_options()))


class CoordinateMappingTest(unittest.TestCase):
    def test_landscape_frame_maps_to_swapped_natural_physical_size(self):
        dev = ScrcpyStreamDevice(DeviceConfig())
        dev._frame_size = (1280, 800)
        dev._physical_size = (1600, 2560)  # wm size reports natural portrait
        self.assertEqual(dev._scale(), (2.0, 2.0))
        self.assertEqual(dev._map_point(640, 400), (1280, 800))

    def test_portrait_frame_maps_without_swap(self):
        dev = ScrcpyStreamDevice(DeviceConfig())
        dev._frame_size = (800, 1280)
        dev._physical_size = (1600, 2560)
        self.assertEqual(dev._scale(), (2.0, 2.0))
        self.assertEqual(dev._map_point(400, 640), (800, 1280))

    def test_native_frame_is_identity(self):
        dev = ScrcpyStreamDevice(DeviceConfig())
        dev._frame_size = (2560, 1600)
        dev._physical_size = (1600, 2560)
        self.assertEqual(dev._scale(), (1.0, 1.0))


class InputTest(unittest.TestCase):
    def setUp(self):
        self.dev = ScrcpyStreamDevice(DeviceConfig(scrcpy_swipe_ms=120))
        self.dev._frame_size = (1280, 800)
        self.dev._physical_size = (1600, 2560)

    def test_tap_swipe_key_go_through_android_bridge(self):
        with mock.patch.object(scrcpy_stream, "android", return_value="") as fake:
            self.dev.tap(640, 400)
            self.dev.swipe(100, 200, 300, 400)
            self.dev.press_key("back")
        calls = fake.call_args_list
        self.assertEqual(calls[0].args, ("input", "tap", "1280", "800"))
        self.assertEqual(calls[1].args, ("input", "swipe", "200", "400", "600", "800", "120"))
        self.assertEqual(calls[2].args, ("input", "keyevent", "KEYCODE_BACK"))

    def test_type_text_ascii_and_unicode(self):
        with mock.patch.object(scrcpy_stream, "android", return_value="") as fake:
            self.dev.type_text("hi there")
            self.assertEqual(fake.call_args.args, ("input", "text", "hi%sthere"))
            self.dev.type_text("你好")
            self.assertEqual(fake.call_args.args[0:3], ("am", "broadcast", "-a"))

    def test_open_app_error(self):
        with mock.patch.object(scrcpy_stream, "android", return_value="No activities found"):
            with self.assertRaises(DeviceError):
                self.dev.open_app("com.nope")

    def test_unknown_key_rejected(self):
        with self.assertRaises(DeviceError):
            self.dev.press_key("menu")


class LifecycleTest(unittest.TestCase):
    def test_status_not_ready_without_android_bridge(self):
        dev = ScrcpyStreamDevice(DeviceConfig())
        with mock.patch.object(scrcpy_stream, "android_bridge_available", return_value=False):
            st = dev.status()
        self.assertFalse(st["ready"])
        self.assertEqual(st["backend"], "scrcpy")
        self.assertIn("arm64 Debian chroot", st["reason"])

    def test_capture_returns_cached_frame_without_screencap(self):
        dev = ScrcpyStreamDevice(DeviceConfig())
        png = MockDevice("900x1600").capture().png
        dev._started = True
        dev._bus.put(png)
        frame = dev.capture()
        self.assertEqual(frame.png, png)
        self.assertEqual(frame.backend, "scrcpy")
        self.assertEqual((frame.width, frame.height), (900, 1600))
        self.assertEqual(frame.frame_id, "f1")
        self.assertGreater(frame.captured_at, 0)


if __name__ == "__main__":
    unittest.main()