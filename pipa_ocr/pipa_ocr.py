"""PiPA's eyes for text, for nanobot: OCR on an image the person sent, on this machine.

  imagem_texto(caminho)   the text in that image (Tesseract, Portuguese and English)

nanobot keeps what arrives from a chat app in its media folder and puts "[image: <path>]" in
the message; the model passes that path here. It works with a model that can't see images
(nanobot then drops the picture and keeps the path) and with one that can, for exact text:
numbers, codes, small print.

Only files inside this nanobot's media folder are read, so a message can't make PiPA read any
other file on the machine. The tool loads only where `tesseract` is installed
(apt install tesseract-ocr tesseract-ocr-por). PIPA_OCR_LANGS changes the languages.
"""

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool

LANGS = os.environ.get("PIPA_OCR_LANGS", "por+eng")
MAX_BYTES = 20 * 1024 * 1024  # Telegram's bots get files up to 20 MB
MAX_CHARS = 6000
TIMEOUT = 90


def media_dir() -> Path:
    """This nanobot instance's media folder (next to its config: ~/.nanobot/media, or another one
    for `nanobot gateway --config`)."""
    try:
        from nanobot.config.paths import get_media_dir
        return Path(get_media_dir()).resolve()
    except Exception:
        return (Path.home() / ".nanobot" / "media").resolve()


def checked_path(raw: str) -> Path | str:
    """The image's real path, or an explanation of why it won't be read."""
    raw = raw.strip().removeprefix("[image:").removesuffix("]").strip()
    try:
        path = Path(raw).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return f"There's no file at {raw}. Use the path from the message's [image: ...] exactly."
    if not path.is_relative_to(media_dir()):
        return "Only images the person sent in this chat can be read (nanobot's media folder)."
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        return "That isn't an image file of up to 20 MB."
    return path


async def tesseract(path: Path) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "tesseract", str(path), "stdout", "-l", LANGS, "--psm", "3",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "OCR took too long"
    return proc.returncode, (out if proc.returncode == 0 else err).decode(errors="replace")


class ImageTextTool(Tool):
    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return shutil.which("tesseract") is not None

    @classmethod
    def create(cls, ctx: Any) -> "ImageTextTool":
        return cls()

    @property
    def name(self) -> str:
        return "imagem_texto"

    @property
    def description(self) -> str:
        return ("Reads the printed text in an image the person sent (a receipt, a document, a screenshot, a "
                "sign, a food label) with OCR on this machine. Pass the path exactly as the message shows it in "
                "[image: <path>]. Use it when they ask what an image says, and for exact numbers and codes in "
                "printed text even if you can see the image. Not for photos of food, and not for digital displays "
                "such as a scale's: OCR can't read those, look at the photo instead. OCR can misread characters: "
                "say so when it looks garbled.")

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {
            "caminho": {"type": "string", "description": "The image's path from the message's [image: <path>]"},
        }, "required": ["caminho"]}

    async def execute(self, caminho: str, **kwargs: Any) -> str:
        path = checked_path(caminho)
        if isinstance(path, str):
            return path
        code, out = await tesseract(path)
        if code != 0:
            return f"The OCR failed: {out.strip()[-200:]}"
        text = "\n".join(line.rstrip() for line in out.splitlines()).strip()
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        if not text:
            return "No text was found in the image (it may have none, or be too blurry or small)."
        cut = len(text) > MAX_CHARS
        return f"Text in the image (OCR):\n{text[:MAX_CHARS]}" + ("\n[cut: the rest was longer]" if cut else "")
