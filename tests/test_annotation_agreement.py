import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path


NOTEBOOK = Path(__file__).resolve().parents[1] / "notebooks" / "08_annotation_agreement.ipynb"
CELLS = json.loads(NOTEBOOK.read_text())["cells"]
LOAD_CELL = next("".join(cell["source"]) for cell in CELLS if cell["id"] == "cell-3")


@unittest.skipUnless(
    all(find_spec(package) for package in ("ipywidgets", "krippendorff", "numpy", "pandas")),
    "Requires the agreement notebook dependencies",
)
class AnnotationAgreementTests(unittest.TestCase):
    def load_export(self, records):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "export.json"
            path.write_text(json.dumps(records))
            source = LOAD_CELL.replace("EXPORT_PATH = None", f"EXPORT_PATH = {str(path)!r}", 1)
            state = {}
            exec(compile(source, f"{NOTEBOOK.name}:load", "exec"), state)
        return state["records_by_study"]

    def test_adjudicated_export_explains_how_to_get_coder_submissions(self):
        record = {"study": "pilot", "item_id": "one", "resolution": "consensus",
                  "source_record_ids": ["r1", "r2"], "answers": {"frame": "problem"}}
        with self.assertRaisesRegex(ValueError, "adjudicated export.*dashboard.*-annotations.json"):
            self.load_export([record])

    def test_empty_export_has_its_own_message(self):
        with self.assertRaisesRegex(ValueError, "contains no coder submissions"):
            self.load_export([])

    def test_coder_submissions_still_load(self):
        record = {"study": "pilot", "item_id": "one", "annotator": "coder",
                  "answers": {"frame": "problem"}}
        self.assertEqual(self.load_export([record]), {"pilot": [record]})
