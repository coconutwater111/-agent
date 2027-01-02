import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ModelServerLaunchTests(unittest.TestCase):
    def test_wsl_launcher_creates_private_directory_before_starting_router(self):
        source = (ROOT / "start_gemma_wsl.sh").read_text(encoding="utf-8")
        self.assertIn('cache_dir="${HOME:?HOME must be set}/.cache/llama-slot-cache"', source)
        self.assertIn("umask 077", source)
        self.assertIn('[[ -L "$cache_dir" ]]', source)
        self.assertIn('mkdir -p -- "$cache_dir"', source)
        self.assertIn('chmod 700 -- "$cache_dir"', source)
        self.assertLess(source.index("mkdir -p --"), source.index("exec llama serve"))
        self.assertLess(source.index("chmod 700 --"), source.index("exec llama serve"))
        self.assertIn("--parallel 1", source)
        self.assertIn("--cache-ram 0", source)
        self.assertIn('--slot-save-path "$cache_dir"', source)

    def test_windows_launcher_checks_local_directory_and_passes_slot_save_path(self):
        source = (ROOT / "start_gemma.bat").read_text(encoding="utf-8")
        self.assertIn('set "SLOT_CACHE_DIR=%LOCALAPPDATA%\\llama-slot-cache"', source)
        self.assertIn('mkdir "%SLOT_CACHE_DIR%"', source)
        self.assertIn('if not exist "%SLOT_CACHE_DIR%\\."', source)
        self.assertLess(source.index('mkdir "%SLOT_CACHE_DIR%"'), source.index("llama-server -hf"))
        self.assertIn("--parallel 1", source)
        self.assertIn("--cache-ram 0", source)
        self.assertIn('--slot-save-path "%SLOT_CACHE_DIR%"', source)


if __name__ == "__main__":
    unittest.main()
