import os
import tempfile
import unittest
from pathlib import Path

from mediatranscript.config import Settings


class ConfigTests(unittest.TestCase):
    def test_sqlite_settings_and_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            old = dict(os.environ)
            try:
                os.environ["MEDIATRANSCRIPT_DATA_DIR"] = str(Path(directory) / "data")
                os.environ["MEDIATRANSCRIPT_MODEL_DIR"] = str(Path(directory) / "models")
                os.environ["MEDIATRANSCRIPT_DB_PATH"] = str(Path(directory) / "sqlite" / "jobs.db")
                settings = Settings.from_environment()
                self.assertEqual(settings.db_backend, "sqlite")
                self.assertTrue(settings.data_dir.is_dir())
                self.assertTrue(settings.db_path.parent.is_dir())
            finally:
                os.environ.clear()
                os.environ.update(old)


if __name__ == "__main__":
    unittest.main()
