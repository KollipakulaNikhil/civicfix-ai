"""Image and voice complaint handling (kept deliberately honest about its limits).

Voice : browser Web Speech API supplies a transcript (preferred). An uploaded WAV/FLAC is transcribed with
        SpeechRecognition if a recogniser is reachable; otherwise the user is asked to type/confirm the text.
Image : sent to a vision-capable model through the gateway. In offline-sim mode only the caption/filename
        can be interpreted - the result says so explicitly instead of pretending to "see" the photo.
"""
import uuid
from pathlib import Path

from . import config

ALLOWED_IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_AUDIO = {".wav", ".flac", ".aiff", ".aif"}
MAX_BYTES = 8 * 1024 * 1024

def save_upload(data: bytes, filename: str, allowed: set[str]) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext not in allowed:
        raise ValueError(f"unsupported file type '{ext}', allowed: {sorted(allowed)}")
    if len(data) > MAX_BYTES:
        raise ValueError("file too large (max 8 MB)")
    path = config.UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
    path.write_bytes(data)
    return str(path)


def validate_image(path: str) -> dict:
    from PIL import Image
    with Image.open(path) as im:
        im.verify()
    with Image.open(path) as im:
        return {"width": im.width, "height": im.height, "format": im.format}


def transcribe_audio(path: str) -> tuple[str | None, str]:
    """Return (transcript or None, note)."""
    try:
        import speech_recognition as sr
    except ImportError:
        return None, "SpeechRecognition not installed"
    try:
        r = sr.Recognizer()
        with sr.AudioFile(path) as src:
            audio = r.record(src)
        return r.recognize_google(audio), "transcribed with SpeechRecognition (Google Web Speech)"
    except Exception as e:  # network down, unintelligible, unsupported encoding...
        return None, f"transcription unavailable: {type(e).__name__}"
