from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import handlers


def _text_pdf() -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=100)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 14 Tf 10 70 Td (Example document) Tj ET")
    page.replace_contents(content)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_pdf_handler_extracts_text_and_cleans_temporary_file(monkeypatch, valid):
    add_memory = AsyncMock()
    monkeypatch.setattr(handlers, "add_memory", add_memory)
    payload = _text_pdf() if valid else b"broken PDF"
    paths = []

    async def download_file(file_path, destination):
        path = Path(destination)
        paths.append(path)
        path.write_bytes(payload)

    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="documents/example.pdf")),
        download_file=download_file,
    )
    message = SimpleNamespace(
        bot=bot, from_user=SimpleNamespace(id=1),
        document=SimpleNamespace(file_id="test", file_name="example.pdf"),
        answer=AsyncMock(),
    )

    await handlers.handle_pdf(message)

    assert len(paths) == 1 and not paths[0].exists()
    if valid:
        user_id, memory_text = add_memory.await_args.args
        assert user_id == 1
        assert memory_text.strip() == "[PDF: example.pdf]\nExample document"
        assert add_memory.await_args.kwargs == {"tag": "документ"}
        assert "Прочитал PDF" in message.answer.await_args.args[0]
    else:
        add_memory.assert_not_awaited()
        message.answer.assert_awaited_once_with("❌ Не удалось прочитать PDF.")
