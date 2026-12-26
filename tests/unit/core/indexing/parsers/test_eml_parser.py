"""Tests for EmlParser — focused on the parser-bomb fan-out cap."""

from __future__ import annotations

import base64
import email.message

import pytest
from core.indexing.parsers import eml_parser as module
from core.indexing.parsers.eml_parser import _MAX_EML_ATTACHMENTS, EmlParser
from core.indexing.parsers.html_parser import HtmlParser
from core.models.document import Document, DocumentType, TextBlock


def _eml_with_attachments(n: int) -> bytes:
    msg = email.message.EmailMessage()
    msg["Subject"] = "bomb"
    msg["From"] = "a@b.com"
    msg["To"] = "c@d.com"
    msg.set_content("body text")
    for i in range(n):
        msg.add_attachment(
            b"x" * 8,
            maintype="application",
            subtype="octet-stream",
            filename=f"file{i}.bin",
        )
    return msg.as_bytes()


def _eml_with_unnamed_attachments(n: int) -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["Subject"] = "malformed bomb"
    msg["From"] = "a@b.com"
    msg["To"] = "c@d.com"
    msg.set_content("body text")
    msg.make_mixed()
    for _ in range(n):
        part = email.message.EmailMessage()
        part.set_content("payload")
        part.replace_header("Content-Type", "application/octet-stream")
        part["Content-Disposition"] = "attachment"
        msg.attach(part)
    return msg


@pytest.mark.asyncio
async def test_eml_caps_attachment_fanout():
    # A malicious email with far more than the cap must process at most the cap.
    raw = _eml_with_attachments(_MAX_EML_ATTACHMENTS + 25)
    doc = Document(filename="bomb.eml", content_type=DocumentType.EML, raw_bytes=raw)
    processed = await EmlParser().parse(doc)
    assert processed.metadata["email_attachment_count"] == _MAX_EML_ATTACHMENTS


@pytest.mark.asyncio
async def test_eml_under_cap_processes_all():
    raw = _eml_with_attachments(3)
    doc = Document(filename="ok.eml", content_type=DocumentType.EML, raw_bytes=raw)
    processed = await EmlParser().parse(doc)
    assert processed.metadata["email_attachment_count"] == 3


def test_eml_streams_tabular_attachment_without_calling_parse(monkeypatch):
    class StreamingParser:
        def __init__(self):
            self.parse_called = False
            self.closed = False

        async def parse(self, _document):
            self.parse_called = True
            raise AssertionError("tabular attachments must not be materialized through parse()")

        def iter_batches(self, _document):
            try:
                yield TextBlock(text="first")
                yield TextBlock(text="s" * 100)
                yield TextBlock(text="third")
            finally:
                self.closed = True

    parser = StreamingParser()
    marker = "[attachment content truncated at the safe text limit]"
    limit = len("first\n\n" + "s" * 10 + "\n\n" + marker)
    monkeypatch.setattr(module, "_MAX_EML_ATTACHMENT_TEXT_BYTES", limit)

    rendered = EmlParser._render_tabular_attachment(parser, Document(filename="table.xlsx"))

    assert parser.parse_called is False
    assert parser.closed is True
    # The marker counts inside the bound.
    assert rendered == "first\n\n" + "s" * 10 + "\n\n" + marker
    assert len(rendered.encode()) == limit


def test_eml_tabular_attachments_share_one_text_budget_per_email(monkeypatch):
    class StreamingParser:
        def iter_batches(self, _document):
            yield TextBlock(text="x" * 60)
            yield TextBlock(text="y" * 60)

    monkeypatch.setattr(module, "_MAX_EML_ATTACHMENT_TEXT_BYTES", 200)
    budget = module._AttachmentTextBudget(200)

    rendered = [
        EmlParser._render_tabular_attachment(StreamingParser(), Document(filename=f"t{index}.xlsx"), budget)
        for index in range(5)
    ]

    assert rendered[0] == "x" * 60 + "\n\n" + "y" * 60
    assert rendered[1].endswith("[attachment content truncated at the safe text limit]")
    assert sum(len(text.encode()) for text in rendered) <= 200
    assert rendered[2:] == ["", "", ""]


def test_eml_tabular_attachment_at_exact_limit_is_not_marked_truncated(monkeypatch):
    class StreamingParser:
        def iter_batches(self, _document):
            yield TextBlock(text="first")
            yield TextBlock(text="three")

    monkeypatch.setattr(module, "_MAX_EML_ATTACHMENT_TEXT_BYTES", 12)

    rendered = EmlParser._render_tabular_attachment(StreamingParser(), Document(filename="table.xlsx"))

    assert rendered == "first\n\nthree"
    assert "truncated" not in rendered


@pytest.mark.asyncio
async def test_html_only_body_extracts_images_without_leaking_base64():
    encoded = base64.b64encode(b"email-image").decode()
    msg = email.message.EmailMessage()
    msg["Subject"] = "HTML report"
    msg.set_content(
        f'<p>Report</p><img alt="chart" src="data:image/png;base64,{encoded}">',
        subtype="html",
    )

    processed = await EmlParser().parse(
        Document(filename="report.eml", content_type=DocumentType.EML, raw_bytes=msg.as_bytes())
    )

    assert len(processed.images) == 1
    assert processed.images[0].image_bytes == b"email-image"
    assert "data:image" not in processed.text_blocks[0].text


@pytest.mark.asyncio
async def test_plain_text_alternative_remains_preferred_over_html_body():
    encoded = base64.b64encode(b"unused-image").decode()
    msg = email.message.EmailMessage()
    msg["Subject"] = "Alternative report"
    msg.set_content("Plain report")
    msg.add_alternative(
        f'<p>HTML report</p><img src="data:image/png;base64,{encoded}">',
        subtype="html",
    )

    processed = await EmlParser().parse(
        Document(filename="report.eml", content_type=DocumentType.EML, raw_bytes=msg.as_bytes())
    )

    assert processed.images == []
    assert processed.text_blocks[0].text == "Plain report"


@pytest.mark.asyncio
async def test_body_and_attachment_images_have_distinct_markdown_refs():
    encoded = base64.b64encode(b"shared-logo").decode()
    image_html = f'<img alt="logo" src="data:image/png;base64,{encoded}">'
    msg = email.message.EmailMessage()
    msg["Subject"] = "Logos"
    msg.set_content(image_html, subtype="html")
    msg.add_attachment(
        image_html.encode(),
        maintype="text",
        subtype="html",
        filename="inner.html",
    )

    processed = await EmlParser(attachment_parsers={"html": HtmlParser()}).parse(
        Document(filename="logos.eml", content_type=DocumentType.EML, raw_bytes=msg.as_bytes())
    )

    refs = [image.metadata["markdown_ref"] for image in processed.images]
    assert len(refs) == 2
    assert len(set(refs)) == 2
    assert all(processed.text_blocks[0].text.count(ref) == 1 for ref in refs)


def test_eml_caps_attachment_candidates_before_decoding(monkeypatch):
    msg = _eml_with_unnamed_attachments(_MAX_EML_ATTACHMENTS + 25)
    original_get_payload = email.message.Message.get_payload
    attachment_decodes = 0

    def counting_get_payload(self, *args, **kwargs):
        nonlocal attachment_decodes
        if kwargs.get("decode") and self.get_content_disposition() in ("attachment", "inline"):
            attachment_decodes += 1
        return original_get_payload(self, *args, **kwargs)

    monkeypatch.setattr(email.message.Message, "get_payload", counting_get_payload)

    _, attachments = EmlParser._walk_parts(msg)

    assert attachments == []
    assert attachment_decodes == _MAX_EML_ATTACHMENTS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parameter",
    [b"filename*=utf-8\x00''a.csv", b"filename*", b"filename*0*"],
    ids=["charset-with-nul", "truncated", "truncated-continuation"],
)
async def test_eml_skips_part_with_unreadable_content_disposition(parameter):
    raw = (
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\nbody text\r\n"
        b"--b\r\nContent-Disposition: attachment; " + parameter + b"\r\n\r\nx\r\n"
        b"--b--\r\n"
    )
    doc = Document(filename="mail.eml", content_type=DocumentType.EML, raw_bytes=raw)
    processed = await EmlParser().parse(doc)
    assert processed.text_blocks[0].text == "body text"
    assert processed.metadata["email_attachment_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("extract_images", [True, False])
async def test_an_attachment_is_parsed_with_the_emails_image_hint(extract_images):
    """#1533: a PDF attached to an email reaches Marker like an uploaded one, so it
    is told the same thing about its images as the email it came in."""
    from core.models.document import ProcessedDocument

    seen: list[bool] = []

    class RecordingParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            seen.append(document.extract_images)
            return ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="attached")])

    msg = email.message.EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("see attached")
    msg.add_attachment(b"%PDF-1.4\n%%EOF\n", maintype="application", subtype="pdf", filename="report.pdf")

    await EmlParser(attachment_parsers={"pdf": RecordingParser()}).parse(
        Document(
            filename="mail.eml",
            content_type=DocumentType.EML,
            raw_bytes=msg.as_bytes(),
            extract_images=extract_images,
        )
    )

    assert seen == [extract_images]


def _eml_with_a_pdf() -> bytes:
    msg = email.message.EmailMessage()
    msg["Subject"] = "Report"
    msg.set_content("see attached")
    msg.add_attachment(b"%PDF-1.4\n%%EOF\n", maintype="application", subtype="pdf", filename="report.pdf")
    return msg.as_bytes()


def _raising(error: BaseException):
    class FailingParser:
        async def parse(self, document: Document):
            raise error

    return FailingParser()


def _email(raw: bytes) -> Document:
    return Document(filename="mail.eml", content_type=DocumentType.EML, raw_bytes=raw)


def _outages() -> list[BaseException]:
    """What ``classify_failure`` calls ``dependency_unavailable``, as an attachment's parser raises it."""
    from core.utils.exceptions import InferenceConnectionError, InferenceTimeoutError
    from services.workers.parsers.pdf_engine import PdfEngineClosed

    return [
        PdfEngineClosed("the PDF engine is closed"),
        InferenceConnectionError("the speech-to-text endpoint is down"),
        InferenceTimeoutError("the speech-to-text endpoint did not answer"),
        # Wrapped, as a Ray call or a converter re-raises it: the cause decides.
        _wrapped(InferenceConnectionError("down")),
    ]


def _wrapped(cause: BaseException) -> RuntimeError:
    try:
        raise RuntimeError("conversion failed") from cause
    except RuntimeError as wrapper:
        return wrapper


def _attachment_failures() -> list[BaseException]:
    """What fails one attachment, not what parses it: skipped, the email parses."""
    from core.utils.exceptions import WorkerUnavailableError

    return [
        ValueError("not a PDF after all"),
        # A Ray parser worker that died may have been killed by this very file.
        WorkerUnavailableError("the Marker pool restarted"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _outages(), ids=lambda error: type(error).__name__)
async def test_on_the_queue_an_attachment_whose_parser_is_down_fails_the_email(error) -> None:
    """Completed without it, the email would keep no trace of the attachment; the queue retries it instead."""
    with pytest.raises(type(error)):
        await EmlParser(attachment_parsers={"pdf": _raising(error)}, outage_fails_the_email=True).parse(
            _email(_eml_with_a_pdf())
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("outage_fails_the_email", [True, False], ids=["queue", "ray"])
@pytest.mark.parametrize("error", _attachment_failures(), ids=lambda error: type(error).__name__)
async def test_an_attachment_that_fails_to_parse_is_skipped_and_the_email_parses(error, outage_fails_the_email) -> None:
    processed = await EmlParser(
        attachment_parsers={"pdf": _raising(error)}, outage_fails_the_email=outage_fails_the_email
    ).parse(_email(_eml_with_a_pdf()))

    assert "see attached" in processed.text_blocks[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _outages(), ids=lambda error: type(error).__name__)
async def test_on_ray_an_attachment_whose_parser_is_down_is_skipped_as_before(error) -> None:
    """Nothing retries a failed email on Ray: it completes without the attachment, by default."""
    processed = await EmlParser(attachment_parsers={"pdf": _raising(error)}).parse(_email(_eml_with_a_pdf()))

    assert "see attached" in processed.text_blocks[0].text


@pytest.mark.asyncio
async def test_on_the_queue_an_outage_in_a_nested_email_fails_the_outer_one() -> None:
    from core.utils.exceptions import InferenceConnectionError

    outer = email.message.EmailMessage()
    outer["Subject"] = "Fwd: Report"
    outer.set_content("forwarded")
    outer.add_attachment(_eml_with_a_pdf(), maintype="application", subtype="octet-stream", filename="report.eml")
    nested = EmlParser(
        attachment_parsers={"pdf": _raising(InferenceConnectionError("down"))}, outage_fails_the_email=True
    )

    with pytest.raises(InferenceConnectionError):
        await EmlParser(attachment_parsers={"eml": nested}, outage_fails_the_email=True).parse(_email(outer.as_bytes()))
