import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import exam_builder as eb


def _item(iid, number, options, kind="exam", correct=None, text=None, slug="s"):
    return {
        "id": iid,
        "slug": slug,
        "idx": int(iid.split("#")[1]) if "#" in iid else 0,
        "kind": kind,
        "base": Path("/tmp"),
        "page": 0,
        "number": number,
        "text": text if text is not None else f"question {number}",
        "options": options,
        "explanation": "",
        "correct": correct,
        "figure_image": None,
        "answer_figure_image": None,
        "answer_item_id": None,
        "match_status": None,
    }


class MatchingTests(unittest.TestCase):
    def test_unique_number_match(self):
        q = _item("q#0", 4, ["a", "b", "c", "d"])
        a = _item("a#0", 4, [], kind="answers", correct=3, text="")
        a["explanation"] = "گزینه ۳"
        issues = eb.match_answers([q], [a])
        self.assertEqual(issues, [])
        self.assertEqual(q["correct"], 3)
        self.assertEqual(q["explanation"], "گزینه ۳")
        self.assertEqual(q["match_status"], "matched")

    def test_ambiguous_number_reports_issue(self):
        q = _item("q#0", 1, ["a", "b", "c", "d"])
        a1 = _item("a#0", 1, [], kind="answers", correct=1, text="")
        a2 = _item("a#1", 1, [], kind="answers", correct=2, text="")
        issues = eb.match_answers([q], [a1, a2])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["reason"], "ambiguous")

    def test_duplicate_question_numbers_are_ambiguous(self):
        q1 = _item("q#0", 1, ["a", "b", "c", "d"])
        q2 = _item("q#1", 1, ["a", "b", "c", "d"])
        a = _item("a#0", 1, [], kind="answers", correct=1, text="")
        issues = eb.match_answers([q1, q2], [a])
        self.assertEqual(len(issues), 2)
        self.assertTrue(all(i["reason"] == "duplicate-question-numbers" for i in issues))

    def test_override_wins(self):
        q = _item("q#0", 1, ["a", "b", "c", "d"])
        a1 = _item("a#0", 1, [], kind="answers", correct=1, text="")
        a2 = _item("a#1", 1, [], kind="answers", correct=2, text="")
        issues = eb.match_answers([q], [a1, a2], {"q#0": "a#1"})
        self.assertEqual(issues, [])
        self.assertEqual(q["correct"], 2)


class VariantTests(unittest.TestCase):
    def test_variants_are_distinct_and_map_correct_option(self):
        qs = [
            _item("q#0", 1, ["a", "b", "c", "d"], correct=2),
            _item("q#1", 2, ["a", "b", "c", "d"], correct=4),
            _item("q#2", 3, ["a", "b", "c", "d"], correct=1),
        ]
        variants, seed = eb.make_variants(qs, count=4, seed=123)
        self.assertEqual(seed, 123)
        self.assertEqual(len(variants), 4)
        signatures = {(tuple(v["order"]), tuple(tuple(v["options"][i]) for i in v["order"]))
                      for v in variants}
        self.assertEqual(len(signatures), 4)
        for v in variants:
            for q in qs:
                perm = v["options"][q["id"]]
                self.assertEqual(v["correct"][q["id"]], perm.index(q["correct"] - 1) + 1)

    def test_ordered_numeric_options_are_locked(self):
        q = _item("q#0", 1, ["10", "20", "30", "40"])
        variants, _ = eb.make_variants([q], count=1, seed=1)
        self.assertEqual(variants[0]["options"]["q#0"], [0, 1, 2, 3])
        self.assertIn(q["id"], variants[0]["option_locks"])

    def test_remap_option_refs(self):
        text, changed = eb.remap_option_refs("بنابراین گزینه ۲ صحیح است", [1, 0, 2, 3])
        self.assertEqual(changed, 1)
        self.assertIn("گزینه ۱", text)


class BundleTests(unittest.TestCase):
    def _write_meta(self, root: Path, slug: str, kind: str, questions: list[dict]):
        d = root / slug
        d.mkdir(parents=True)
        meta = {"slug": slug, "file": slug + ".pdf", "kind": kind,
                "count": len(questions), "page_count": 1, "questions": questions}
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return meta

    def test_build_bundle_contains_all_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / "prep"
            self._write_meta(store, "exam1", "exam", [
                {"number": 1, "page": 0, "text": "Q1", "options": ["a", "b", "c", "d"]},
                {"number": 2, "page": 0, "text": "Q2", "options": ["a", "b", "c", "d"]},
            ])
            self._write_meta(store, "ans1", "answers", [
                {"number": 1, "page": 0, "text": "", "options": [],
                 "correct": 2, "explanation": "گزینه ۲"},
                {"number": 2, "page": 0, "text": "", "options": [],
                 "correct": 1, "explanation": "گزینه ۱"},
            ])
            selections = [
                {"slug": "exam1", "idx": 0, "page": 0, "number": 1},
                {"slug": "exam1", "idx": 1, "page": 0, "number": 2},
                {"slug": "ans1", "idx": 0, "page": 0, "number": 1},
                {"slug": "ans1", "idx": 1, "page": 0, "number": 2},
            ]
            out = Path(td) / "bundle.zip"
            result = eb.build_bundle(store, selections, out, title="Test",
                                     count=4, seed=9)
            with zipfile.ZipFile(out) as zf:
                names = set(zf.namelist())
                self.assertIn("manifest.json", names)
                for i in range(1, 5):
                    self.assertIn(f"exam-v{i}.docx", names)
                self.assertIn("answers-v1.docx", names)
                self.assertIn("answer-key.docx", names)
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["seed"], 9)
            self.assertEqual(len(manifest["variants"]), 4)
            self.assertTrue(result["files"])


if __name__ == "__main__":
    unittest.main()
