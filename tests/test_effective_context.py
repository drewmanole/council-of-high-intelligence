"""A participant can raise the logical input budget before context assembly."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.runner import run_council
from test_config import valid_config


class EffectiveContextTests(unittest.TestCase):
    def test_materials_use_the_largest_effective_participant_budget(self):
        config = valid_config()
        config["limits"] = {"max_context_bytes": 2048}
        for participant in config["participants"]:
            participant["limits"] = {"max_context_bytes": 20000}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            material = root / "material.txt"
            material.write_text("a" * 3000, encoding="utf-8")
            with patch("council_runtime.runner.run_stage", return_value=[]) as dispatch:
                run_council(config, question="Compare the supplied evidence.", mode="architecture",
                            repo=None, materials=[material], diff_ref=None, include=[], output=root / "run")
            self.assertEqual(dispatch.call_count, 1)
            prompt = dispatch.call_args.args[2]
            self.assertIn("a" * 3000, prompt)
            self.assertGreater(len(prompt.encode("utf-8")), 2048)
            self.assertLess(len(prompt.encode("utf-8")), 20000)


if __name__ == "__main__":
    unittest.main()
