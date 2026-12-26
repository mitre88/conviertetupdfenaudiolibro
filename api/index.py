from io import BytesIO
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import edge_tts
import pdfplumber
from cachetools import TTLCache
from fastapi import FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, StringConstraints

MAX_BYTES = 4 * 1024 * 1024
MAX_CHARS = 5000
MAX_AUDIO = 4 * 1024 * 1024
VOICES = {
    "es-MX-JorgeNeural": "Jorge · México",
    "es-MX-DaliaNeural": "Dalia · México",
    "es-ES-AlvaroNeural": "Álvaro · España",
    "es-ES-ElviraNeural": "Elvira · España",
    "es-AR-TomasNeural": "Tomás · Argentina",
    "es-AR-ElenaNeural": "Elena · Argentina",
}
DEFAULT_VOICE = next(iter(VOICES))
JobId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
app = FastAPI(title="PDF a Audiolibro")


class RequestLimit:
    """Limit the stream before multipart spooling, including chunked uploads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)

        remaining = 4096 if scope["path"] == "/convert" else MAX_BYTES + 65536

        async def limited_receive():
            nonlocal remaining
            message = await receive()
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(413, "La solicitud es demasiado grande.")
            return message

        await self.app(scope, limited_receive, send)


app.add_middleware(RequestLimit)
# Compatibility for clients using job IDs. Only accessed from async routes.
texts = TTLCache(maxsize=256, ttl=900)
audio = TTLCache(maxsize=32 * 1024 * 1024, ttl=900, getsizeof=len)


class Conversion(BaseModel):
    job_id: JobId
    voice: str = DEFAULT_VOICE


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {
        "voices": VOICES, "max_bytes": MAX_BYTES, "max_chars": MAX_CHARS,
    })


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)


def extract(file: UploadFile, ocr=None):
    mime = (file.content_type or "").partition(";")[0].strip().lower()
    if mime != "application/pdf" or not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(400, "Selecciona un archivo PDF.")
    if file.size is None or file.size > MAX_BYTES:
        raise HTTPException(413, "El PDF supera los 4 MiB.")
    if file.file.read(5) != b"%PDF-":
        raise HTTPException(400, "El archivo no tiene una cabecera PDF válida.")
    file.file.seek(0)
    text = ""
    try:
        if ocr:
            text = ocr(file.file.read(), MAX_CHARS)
        else:
            with pdfplumber.open(file.file) as pdf:
                for page in pdf.pages:
                    part = (page.extract_text() or "").strip()
                    page.close()
                    if part:
                        if text:
                            text += "\n\n"
                        text += part[:MAX_CHARS + 1 - len(text)]
                        if len(text) > MAX_CHARS:
                            break
        text.encode("utf-8")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "No se pudo leer el PDF. Comprueba si está dañado o protegido.") from exc
    if not text.strip():
        raise HTTPException(422, "Usa un PDF con texto seleccionable.")
    return text[:MAX_CHARS], len(text) > MAX_CHARS


@app.post("/upload")
async def upload_pdf(
    request: Request, file: UploadFile, use_ocr: bool = False, preview_only: bool = False
):
    ocr = getattr(request.app.state, "ocr", None) if use_ocr else None
    if use_ocr and not ocr:
        raise HTTPException(422, "OCR no disponible.")
    text, truncated = await run_in_threadpool(extract, file, ocr)
    job_id = uuid4().hex
    if not preview_only:
        texts[job_id] = text
    return {
        "job_id": None if preview_only else job_id, "filename": file.filename,
        "preview": text[:300] + ("…" if len(text) > 300 else ""),
        "total_chars": len(text), "truncated": truncated,
        "status": "text_extracted", "extraction_method": "OCR" if ocr else "auto",
    }


def lookup(cache, job_id):
    value = cache.get(job_id)
    if value is None:
        raise HTTPException(404, "Trabajo no encontrado. Vuelve a subir el PDF.")
    return value


@app.get("/preview/{job_id}")
async def preview(job_id: JobId, limit: int = Query(1000, ge=1, le=MAX_CHARS)):
    text = lookup(texts, job_id)
    return {"preview": text[:limit], "remaining": max(0, len(text) - limit), "total": len(text)}


async def synthesize(text, voice):
    if voice not in VOICES:
        raise HTTPException(400, "Voz no válida.")
    output = BytesIO()
    try:
        async for packet in edge_tts.Communicate(text, voice).stream():
            if packet["type"] == "audio":
                output.write(packet["data"])
                if output.tell() > MAX_AUDIO:
                    raise HTTPException(413, "El audio es demasiado grande. Prueba con menos texto.")
        if not output.tell():
            raise ValueError("Empty audio")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "No se pudo generar el audio. Inténtalo de nuevo.") from exc
    return output.getvalue()


@app.post("/convert")
async def convert(data: Conversion):
    text = lookup(texts, data.job_id)
    audio[data.job_id] = await synthesize(text, data.voice)
    return {"job_id": data.job_id, "audio_url": f"/download/{data.job_id}", "status": "completed"}


def mp3(content, job_id):
    return Response(content, media_type="audio/mpeg", headers={
        "Content-Disposition": f'attachment; filename="audiolibro_{job_id}.mp3"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/download/{job_id}")
async def download(job_id: JobId):
    return mp3(lookup(audio, job_id), job_id)


@app.post("/render")
async def render(file: UploadFile, voice: str = Form(DEFAULT_VOICE)):
    # Vercel may route each request to a different instance.
    text, _ = await run_in_threadpool(extract, file)
    return mp3(await synthesize(text, voice), uuid4().hex)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, port=8000)
