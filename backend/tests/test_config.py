import os
import stat
import tempfile
import unittest
from pathlib import Path

from mobiledive.config import (
    AppConfig,
    ConfigError,
    apply_env_overrides,
    load_config,
    mini_toml_loads,
    write_default_config,
    DEFAULT_CONFIG_TEMPLATE,
)


class ConfigTest(unittest.TestCase):
    def test_mini_parser_matches_template(self):
        data = mini_toml_loads(DEFAULT_CONFIG_TEMPLATE)
        self.assertEqual(data["brain"]["provider"], "openai")
        self.assertEqual(data["brain"]["stream"], True)
        self.assertEqual(data["safety"]["extra_patterns"], [])
        self.assertEqual(data["image"]["max_side"], 1024)
        self.assertEqual(data["voice"]["speech_threshold"], 450)

    def test_mini_parser_dotted_section_and_escapes(self):
        data = mini_toml_loads('[brain]\nmodel = "a b"\n[brain.extra]\nreasoning = "high"\nlist = ["x", "y"]\n')
        self.assertEqual(data["brain"]["model"], "a b")
        self.assertEqual(data["brain"]["extra"]["reasoning"], "high")
        self.assertEqual(data["brain"]["extra"]["list"], ["x", "y"])

    def test_load_from_file_and_env(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text(
                '[brain]\nprovider = "openai"\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "vision-1"\napi_key = "k-file"\n'
                '[device]\nbackend = "mock"\n[voice]\nenabled = true\nstt = "none"\n[brain.extra]\neffort = "low"\n',
                encoding="utf-8",
            )
            cfg = load_config(path, env={})
            self.assertEqual(cfg.source_path, str(path))
            self.assertEqual(cfg.brain.model, "vision-1")
            self.assertEqual(cfg.brain.extra, {"effort": "low"})
            self.assertEqual(cfg.device.backend, "mock")
            self.assertTrue(cfg.voice.enabled)

            cfg2 = load_config(path, env={"MOBILEDIVE_MODEL": "env-model", "MOBILEDIVE_API_KEY": "k-env", "MOBILEDIVE_MAX_STEPS": "7"})
            self.assertEqual(cfg2.brain.model, "env-model")
            self.assertEqual(cfg2.brain.api_key, "k-env")
            self.assertEqual(cfg2.safety.max_steps, 7)

    def test_brain_headers_table(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text('[brain]\nmodel = "m"\n[brain.headers]\nUser-Agent = "mobiledive/1.0"\n', encoding="utf-8")
            cfg = load_config(path, env={})
            self.assertEqual(cfg.brain.headers, {"User-Agent": "mobiledive/1.0"})
            mini = mini_toml_loads(path.read_text(encoding="utf-8"))
            self.assertEqual(mini["brain"]["headers"]["User-Agent"], "mobiledive/1.0")

    def test_env_openai_fallback_only_when_empty(self):
        cfg = AppConfig()
        apply_env_overrides(cfg, {"OPENAI_API_KEY": "env"})
        self.assertEqual(cfg.brain.api_key, "env")
        cfg2 = AppConfig()
        cfg2.brain.api_key = "file"
        apply_env_overrides(cfg2, {"OPENAI_API_KEY": "env"})
        self.assertEqual(cfg2.brain.api_key, "file")

    def test_validation_clamps(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text('[safety]\nmax_steps = 0\n[image]\nmax_side = 10\njpeg_quality = 10\n[agent]\nmax_history = 0\n', encoding="utf-8")
            cfg = load_config(path, env={})
            self.assertEqual(cfg.safety.max_steps, 1)
            self.assertEqual(cfg.image.max_side, 128)
            self.assertEqual(cfg.image.jpeg_quality, 30)
            self.assertEqual(cfg.agent.max_history, 2)

    @unittest.skipIf(os.name == "nt", "POSIX file permissions are not enforced on Windows")
    def test_write_default_config(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sub" / "config.toml"
            out = write_default_config(path, force=False)
            self.assertEqual(out, path)
            self.assertTrue(path.is_file())
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode & 0o077, 0)
            with self.assertRaises(ConfigError):
                write_default_config(path, force=False)
            write_default_config(path, force=True)
            cfg = load_config(path, env={})
            self.assertEqual(cfg.brain.provider, "openai")


if __name__ == "__main__":
    unittest.main()