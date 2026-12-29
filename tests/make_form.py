"""Make a small fillable form for the form-filling acceptance test: samples/test_form.pdf.

    python tests/make_form.py [out.pdf]

The sample PDF from Word has no form fields, so this builds one page with a
text field, a checkbox and a combo box, all in Helvetica (as most forms are),
with Latin labels so no Chinese font is needed.
"""
import sys
from pathlib import Path

import pymupdf as fitz


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "samples" / "test_form.pdf")
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((36, 60), "Order form", fontname="helv", fontsize=16)
    rows = [("Name", fitz.PDF_WIDGET_TYPE_TEXT, "name", (120, 90, 360, 110)),
            ("Paid", fitz.PDF_WIDGET_TYPE_CHECKBOX, "paid", (120, 130, 132, 142)),
            ("City", fitz.PDF_WIDGET_TYPE_COMBOBOX, "city", (120, 160, 360, 180))]
    for label, kind, name, rect in rows:
        page.insert_text((36, rect[3] - 4), label, fontname="helv", fontsize=11)
        w = fitz.Widget()
        w.field_type, w.field_name, w.rect = kind, name, fitz.Rect(rect)
        w.text_font, w.text_fontsize = "Helv", 11
        if name == "city":
            w.choice_values = ["Beijing", "Shanghai", "上海"]
        page.add_widget(w)
    doc.save(out)
    print(out)


if __name__ == "__main__":
    main()
