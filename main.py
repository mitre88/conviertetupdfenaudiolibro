"""Local FastAPI entry point with opt-in support for existing OCR installations."""

from fastapi import HTTPException

from api.index import app


def local_ocr(content, limit):
    try:
        import pytesseract
        from pdf2image import convert_from_bytes, pdfinfo_from_bytes
    except ImportError as exc:
        raise HTTPException(422, "OCR no instalado. Usa un PDF con texto seleccionable.") from exc

    text = ""
    for number in range(1, pdfinfo_from_bytes(content)["Pages"] + 1):
        images = convert_from_bytes(content, first_page=number, last_page=number, size=2000)
        with images[0] as image:
            part = pytesseract.image_to_string(image, lang="spa", timeout=30).strip()
        if not part:
            continue
        if text:
            text += "\n"
        text += part
        if len(text) > limit:
            break
    return text


app.state.ocr = local_ocr

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
