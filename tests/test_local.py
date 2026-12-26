import sys
from unittest.mock import MagicMock, Mock

import main


def test_ocr_blank_page_before_limit(monkeypatch):
    # With 4999 characters and a blank page, the next page must still
    # be examined to distinguish exact fit from truncated output.
    renderer = Mock()
    renderer.pdfinfo_from_bytes.return_value = {"Pages": 3}
    renderer.convert_from_bytes.return_value = [MagicMock()]
    ocr = Mock()
    ocr.image_to_string.side_effect = ["a" * 4999, "  ", "fin"]
    monkeypatch.setitem(sys.modules, "pdf2image", renderer)
    monkeypatch.setitem(sys.modules, "pytesseract", ocr)

    assert main.local_ocr(b"pdf", 5000) == "a" * 4999 + "\nfin"
