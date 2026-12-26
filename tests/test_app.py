import os
from io import BytesIO
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen.canvas import Canvas

import main
from api import index as api


def pdf(*pages):
    buffer = BytesIO()
    canvas = Canvas(buffer)
    for text in pages:
        canvas.drawString(50, 750, text)
        canvas.showPage()
    canvas.save()
    return buffer.getvalue()


@pytest.fixture
def client():
    api.texts.clear()
    api.audio.clear()
    with TestClient(api.app) as client:
        yield client


def upload(client, content, name="libro.PDF", mime="application/pdf", path="/upload", **fields):
    return client.post(path, files={"file": (name, content, mime)}, data=fields)


def assert_error(response, status):
    assert response.status_code == status
    assert response.json()["detail"]


def test_routes(client):
    assert main.app is api.app
    page = client.get("/")
    assert page.status_code == 200
    assert 'lang="es"' in page.text
    assert 'aria-live="polite"' in page.text
    assert all(voice in page.text for voice in api.VOICES)
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/favicon.ico").status_code == 204


@pytest.mark.parametrize("path", ["/upload", "/render"])
@pytest.mark.parametrize("content,name,mime,status", [
    (b"", "a.pdf", "application/pdf", 400),
    (b"hello", "a.pdf", "application/pdf", 400),
    (pdf("ok"), "a.pdf.exe", "application/pdf", 400),
    (pdf("ok"), "a.pdf", "text/plain", 400),
    (b"%PDF-broken", "a.pdf", "application/pdf", 422),
    (pdf("   "), "a.pdf", "application/pdf", 422),
    (pdf(), "a.pdf", "application/pdf", 422),
    (b"%PDF-" + bytes(api.MAX_BYTES), "a.pdf", "application/pdf", 413),
    (bytes(api.MAX_BYTES + 70000), "a.pdf", "application/pdf", 413),
])
def test_rejections(client, path, content, name, mime, status):
    assert_error(upload(client, content, name, mime, path), status)
    assert not api.audio and not api.texts


def test_required_fields(client):
    assert_error(client.post("/upload"), 422)
    assert_error(client.post("/convert", json={}), 422)
    assert_error(client.post("/convert", json={"job_id": "../../etc"}), 422)
    assert_error(client.get("/download/bad%22name"), 422)
    assert_error(client.get("/download/" + "0" * 32), 404)


@pytest.fixture
def offline(monkeypatch):
    async def stream():
        yield {"type": "WordBoundary"}
        yield {"type": "audio", "data": b"ID3"}
        yield {"type": "audio", "data": b"test"}

    communicate = Mock()
    communicate.return_value.stream = stream
    monkeypatch.setattr(api.edge_tts, "Communicate", communicate)
    return communicate


def test_job_flow(client, offline):
    result = upload(client, pdf("Hola", "México")).json()
    job = result["job_id"]
    assert result["preview"] == "Hola\n\nMéxico"
    assert not result["truncated"]
    assert client.get(f"/preview/{job}?limit=4").json() == {
        "preview": "Hola", "remaining": 8, "total": 12,
    }
    converted = client.post("/convert", json={"job_id": job})
    offline.assert_called_once_with(result["preview"], api.DEFAULT_VOICE)
    url = converted.json()["audio_url"]
    assert url == f"/download/{job}"
    for _ in range(2):
        response = client.get(url)
        assert response.content == b"ID3test"
        assert response.headers["content-type"] == "audio/mpeg"
        assert response.headers["content-disposition"] == f'attachment; filename="audiolibro_{job}.mp3"'


def test_stateless_render(client, offline):
    voice = "es-AR-ElenaNeural"
    response = upload(client, pdf("Hola"), "../a;evil.pdf", path="/render", voice=voice)
    offline.assert_called_once_with("Hola", voice)
    assert response.content == b"ID3test"
    assert "evil" not in response.headers["content-disposition"]
    assert not api.audio and not api.texts


def test_bound(client, offline):
    result = upload(client, pdf(*(["palabra " * 10] * 70))).json()
    assert result["total_chars"] == 5000 and result["truncated"]
    assert client.post("/convert", json={"job_id": result["job_id"]}).is_success
    assert len(offline.call_args.args[0]) == 5000


def test_invalid_voice(client, offline):
    content = pdf("Hola")
    job = upload(client, content).json()["job_id"]
    assert_error(client.post("/convert", json={"job_id": job, "voice": "unknown"}), 400)
    assert_error(upload(client, content, path="/render", voice="unknown"), 400)
    offline.assert_not_called()


def test_partial_audio_failure(client, offline):
    async def broken():
        yield {"type": "audio", "data": b"partial"}
        raise OSError("private info")

    offline.return_value.stream = broken
    job = upload(client, pdf("Hola")).json()["job_id"]
    response = client.post("/convert", json={"job_id": job})
    assert_error(response, 502)
    assert "private" not in response.text
    assert not api.audio
    assert_error(client.get(f"/download/{job}"), 404)


@pytest.mark.skipif(os.getenv("LIVE_TTS") != "1", reason="External Microsoft edge-tts request")
def test_external_edge_tts(client):
    response = upload(client, pdf("Hola mundo"), path="/render")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "audio/mpeg"
    assert len(response.content) > 1000


def test_preview_only(client):
    response = upload(client, pdf("Hola"), path="/upload?preview_only=true")
    assert response.json()["preview"] == "Hola"
    assert not api.texts


def test_chunked_limit(client):
    chunks = iter([b" " * 3000, b" " * 3000])
    response = client.post("/convert", content=chunks, headers={"content-type": "application/json"})
    assert_error(response, 413)
