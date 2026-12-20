import json
import unittest

from mobiledive.brain.tools import (
    TOOL_NAMES,
    TOOL_SPECS,
    ToolError,
    action_from_content,
    extract_json_object,
    parse_action,
)


class ToolsTest(unittest.TestCase):
    def test_tool_specs_are_openai_functions(self):
        names = set()
        for spec in TOOL_SPECS:
            self.assertEqual(spec["type"], "function")
            fn = spec["function"]
            names.add(fn["name"])
            self.assertIn("parameters", fn)
            self.assertEqual(fn["parameters"]["type"], "object")
        self.assertEqual(names, TOOL_NAMES)
        self.assertIn("tap_element", names)

    def test_parse_tap_and_alias(self):
        a = parse_action("tap", {"x": 500, "y": 1000, "reason": "点确定"})
        self.assertEqual(a.name, "tap")
        self.assertEqual(a.args, {"x": 500, "y": 1000})
        self.assertEqual(a.reason, "点确定")
        alias = parse_action("click", '{"x": "10", "y": 20.0, "reason": "r"}')
        self.assertEqual(alias.name, "tap")
        self.assertEqual(alias.args, {"x": 10, "y": 20})

    def test_parse_invalid_values(self):
        with self.assertRaises(ToolError):
            parse_action("tap", {"x": 1001, "y": 0, "reason": "r"})
        with self.assertRaises(ToolError):
            parse_action("tap", {"x": True, "y": 0, "reason": "r"})
        with self.assertRaises(ToolError):
            parse_action("unknown_tool", {})
        with self.assertRaises(ToolError):
            parse_action("type_text", {"text": "a\nb", "reason": "r"})
        with self.assertRaises(ToolError):
            parse_action("press_key", {"key": "space", "reason": "r"})
        with self.assertRaises(ToolError):
            parse_action("open_app", {"package": "not a package", "reason": "r"})
        with self.assertRaises(ToolError):
            parse_action("tap_element", {"element": "", "reason": "r"})
        with self.assertRaises(ToolError):
            parse_action("tap", "{not json")

    def test_parse_other_tools(self):
        self.assertEqual(parse_action("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "reason": "r"}).args,
                         {"x1": 1, "y1": 2, "x2": 3, "y2": 4})
        self.assertEqual(parse_action("type_text", {"text": "你好", "reason": "r"}).args, {"text": "你好"})
        self.assertEqual(parse_action("press_key", {"key": "ENTER", "reason": "r"}).args, {"key": "enter"})
        self.assertEqual(parse_action("press_key", {"key": "WAKE", "reason": "点亮屏幕"}).args, {"key": "wake"})
        self.assertEqual(parse_action("open_app", {"package": "com.android.calculator2", "reason": "r"}).args,
                         {"package": "com.android.calculator2"})
        self.assertEqual(parse_action("wait", {"seconds": 1.5, "reason": "r"}).args, {"seconds": 1.5})
        self.assertEqual(parse_action("ask_user", {"question": "继续吗？"}).args, {"question": "继续吗？"})
        self.assertEqual(parse_action("done", {"summary": ""}).args, {"summary": "任务完成"})

    def test_extract_json_object_from_fence_and_prose(self):
        text = '好的，下一步：\n```json\n{"name": "tap_element", "arguments": {"element": "e3"}, "reason": "点它"}\n```'
        obj = extract_json_object(text)
        self.assertEqual(obj["name"], "tap_element")
        prose = '思考完毕 {"action": "tap", "x": 10, "y": 20, "reason": "点"} 尾巴'
        obj2 = extract_json_object(prose)
        self.assertEqual(obj2["action"], "tap")
        self.assertIsNone(extract_json_object("没有 JSON"))

    def test_action_from_content(self):
        action, err = action_from_content('```json\n{"name": "tap_element", "arguments": {"element": "e3"}, "reason": "点计算器"}\n```')
        self.assertEqual(err, "")
        self.assertEqual(action.name, "tap_element")
        self.assertEqual(action.args["element"], "e3")
        self.assertEqual(action.reason, "点计算器")

        action2, err2 = action_from_content('{"function": {"name": "tap", "arguments": {"x": 1, "y": 2, "reason": "点"}}}')
        self.assertEqual(action2.name, "tap")

        flat, err3 = action_from_content('{"action": "wait", "seconds": 2, "reason": "等加载"}')
        self.assertEqual(flat.name, "wait")
        self.assertEqual(flat.args["seconds"], 2.0)

        bad, err4 = action_from_content('{"name": "tap", "arguments": {"x": 2000, "y": 2, "reason": "点"}}')
        self.assertIsNone(bad)
        self.assertIn("超出范围", err4)

        none, err5 = action_from_content("就是一段普通文字")
        self.assertIsNone(none)
        self.assertEqual(err5, "")


if __name__ == "__main__":
    unittest.main()