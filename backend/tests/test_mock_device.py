import unittest

from mobiledive.device.base import DeviceError
from mobiledive.device.mock import MockDevice, PNG_SIG, encode_png
from mobiledive.imageutil import png_size
from mobiledive.types import Action


class MockDeviceTest(unittest.TestCase):
    def test_capture_png_and_change_detection(self):
        device = MockDevice("900x1600")
        f1 = device.capture()
        self.assertEqual(f1.png[:8], PNG_SIG)
        self.assertEqual(png_size(f1.png), (900, 1600))
        self.assertTrue(f1.changed)
        self.assertEqual(len(f1.elements), 5)
        f2 = device.capture()
        self.assertFalse(f2.changed)

    def test_calculator_flow(self):
        device = MockDevice()
        device.capture()
        device.execute(Action("tap_element", {"element": "e2"}, "打开计算器"))
        f = device.capture()
        self.assertEqual(f.activity, "com.mock/calculator")
        self.assertIn("显示: 0", [e.text for e in f.elements])

        device.execute(Action("tap_element", {"element": "e12"}, "2"))
        device.capture()
        device.execute(Action("tap_element", {"element": "e13"}, "×"))
        device.capture()
        device.execute(Action("tap_element", {"element": "e14"}, "4"))
        device.capture()
        device.execute(Action("tap_element", {"element": "e17"}, "="))
        f2 = device.capture()
        self.assertIn("显示: 8", [e.text for e in f2.elements])

    def test_back_and_open_app(self):
        device = MockDevice()
        device.capture()
        device.execute(Action("open_app", {"package": "com.android.calculator2"}, "打开计算器"))
        self.assertEqual(device.screen, "calculator")
        device.capture()
        device.execute(Action("press_key", {"key": "back"}, "返回"))
        self.assertEqual(device.screen, "home")
        with self.assertRaises(DeviceError):
            device.open_app("com.unknown.app")

    def test_unknown_element(self):
        device = MockDevice()
        device.capture()
        with self.assertRaises(DeviceError):
            device.execute(Action("tap_element", {"element": "e99"}, "点不存在的元素"))

    def test_swipe_and_type_recorded(self):
        device = MockDevice()
        device.capture()
        device.execute(Action("swipe", {"x1": 100, "y1": 900, "x2": 100, "y2": 100}, "上滑"))
        self.assertEqual(device.actions[-1][0], "swipe")
        device.execute(Action("type_text", {"text": "hi"}, "输入"))
        self.assertEqual(device.actions[-1], ("type_text", {"text": "hi"}))

    def test_encode_png_small(self):
        png = encode_png(16, 8, [(0, 0, 8, 4, (255, 0, 0))], (0, 0, 0))
        self.assertEqual(png[:8], PNG_SIG)
        self.assertEqual(png_size(png), (16, 8))


if __name__ == "__main__":
    unittest.main()