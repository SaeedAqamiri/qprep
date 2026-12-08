import base64
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qprep


class MarkerTests(unittest.TestCase):
    def test_separate_and_combined_dash_tokens(self):
        words = [
            (520, 70, 525, 80, "-"),    # dash
            (527, 70, 540, 80, "3"),    # number -> marker 3
            (520, 170, 540, 180, "-4"),  # combined -> marker 4
            (300, 300, 315, 310, "5"),  # middle of page -> ignored
            (520, 250, 540, 260, "6"),  # no dash -> ignored
        ]
        marks = qprep.markers_from_words(600, 800, words)
        self.assertEqual([m["number"] for m in marks], [3, 4])

    def test_duplicate_numbers_keep_topmost(self):
        words = [
            (520, 200, 540, 210, "-7"),
            (520, 100, 540, 110, "-7"),
        ]
        marks = qprep.markers_from_words(600, 800, words)
        self.assertEqual(len(marks), 1)
        self.assertLess(marks[0]["y"], 0.2)


class BandPlanTests(unittest.TestCase):
    def test_continuation_and_numbering(self):
        markers = {
            0: [{"number": 1, "y": 0.1}, {"number": 2, "y": 0.5}],
            1: [{"number": 3, "y": 0.1}, {"number": 4, "y": 0.6}],
        }
        bands = qprep.plan_bands(markers, {1})
        self.assertEqual([b["number"] for b in bands], [1, 2, 2, 3, 4])
        self.assertEqual([b["continuation"] for b in bands],
                         [False, False, True, False, False])
        cont = bands[2]
        self.assertEqual(cont["page"], 1)
        self.assertEqual(cont["y0"], 0.0)
        self.assertAlmostEqual(cont["y1"], 0.097, places=3)

    def test_no_continuation_on_first_page(self):
        markers = {0: [{"number": 1, "y": 0.2}]}
        bands = qprep.plan_bands(markers, {0})
        self.assertEqual(len(bands), 1)
        self.assertFalse(bands[0]["continuation"])


class TableQualityTests(unittest.TestCase):
    def test_accepts_plain_two_by_two_table(self):
        self.assertTrue(qprep._table_is_useful(
            [["نام", "مقدار"], ["جرم", "۲۰"]]))

    def test_rejects_garbled_presentation_forms(self):
        self.assertFalse(qprep._table_is_useful(
            [["ﻪﺤﻔﺻ", "ﯽﺤﯾﺮﺸﺗ"], ["ﻥﻮﻣﺯﺁ", "x"]]))

    def test_rejects_tiny_table(self):
        self.assertFalse(qprep._table_is_useful([["a", "b"]]))


class RenumberTests(unittest.TestCase):
    def test_renumber_in_pdf_order(self):
        records = [
            {"number": 91, "page": 0, "question_bbox": [0, 0.5, 1, 0.6]},
            {"number": 3, "page": 0, "question_bbox": [0, 0.1, 1, 0.2]},
            {"number": 12, "page": 1, "question_bbox": [0, 0.2, 1, 0.3]},
        ]
        out = qprep.renumber_sequential(records)
        self.assertEqual([r["number"] for r in out], [1, 2, 3])
        self.assertEqual(out[0]["page"], 0)
        self.assertEqual(out[2]["page"], 1)


class ImageListTests(unittest.TestCase):
    def test_old_single_image_is_migrated(self):
        rec = {"figure_image": "figures/a.jpg"}
        qprep._ensure_image_lists([rec])
        self.assertEqual(rec["figure_images"], ["figures/a.jpg"])
        self.assertEqual(rec["figure_image"], "figures/a.jpg")

    def test_existing_list_is_preserved(self):
        rec = {"figure_image": "figures/b.jpg",
               "figure_images": ["figures/a.jpg", "figures/b.jpg"]}
        qprep._ensure_image_lists([rec])
        self.assertEqual(rec["figure_images"], ["figures/a.jpg", "figures/b.jpg"])
        self.assertEqual(rec["figure_image"], "figures/a.jpg")


class FigureGalleryTests(unittest.TestCase):
    def _png_b64(self) -> str:
        from PIL import Image

        buf = io.BytesIO()
        img = Image.new("RGB", (64, 64))
        for x in range(64):
            for y in range(64):
                img.putpixel((x, y), (x * 4 % 256, y * 4 % 256, (x + y) * 2 % 256))
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    def test_add_replace_and_delete_figure(self):
        with tempfile.TemporaryDirectory() as td:
            store = Path(td)
            slug = "s"
            d = store / slug
            d.mkdir(parents=True)
            meta = {
                "slug": slug, "file": "s.pdf", "source": "s.pdf",
                "kind": "exam", "count": 1, "page_count": 1, "pages": [],
                "questions": [{"number": 1, "page": 0, "text": "Q",
                               "options": [], "figure_images": []}],
            }
            (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False),
                                         encoding="utf-8")
            png = self._png_b64()

            q = qprep.add_figure_image(store, slug, 0, 1, png)
            self.assertEqual(len(q["figure_images"]), 1)
            rel = q["figure_images"][0]
            self.assertTrue((store / slug / rel).is_file())

            q = qprep.add_figure_image(store, slug, 0, 1, png)
            self.assertEqual(len(q["figure_images"]), 2)

            q = qprep.delete_figure_image(store, slug, 0, 1, rel)
            self.assertEqual(len(q["figure_images"]), 1)
            self.assertFalse((store / slug / rel).exists())


if __name__ == "__main__":
    unittest.main()
