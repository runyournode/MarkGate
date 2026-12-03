"""Tests for doc_header (build/parse of the Markdown header) and services._stamp_source (metadata
and header of process responses, including a re-ingested MarkGate export)."""

from enum import Enum

import doc_header
import services
from backends.foil import FoilConfig, FoilQueryParams
from backends.xberg import XbergConfig
from schemas import Metadata, ProcessedDocument

SHA_PDF = "a" * 64
SHA_MD = "b" * 64
MD_WITH_IMAGES = "# Title\n\n![](imgs/6f715daebc26828f.jpg)\n"

Version = Enum("Version", {"FOIL_QWEN": "foil-qwen-3.5-27b", "XBERG": "xberg"})


def foil_config() -> FoilConfig:
    return FoilConfig(
        backend_type="foil",
        description="test",
        upstream_url="http://foil-serve:8081/v1/process",
        authorized_api_key="key",
        query_params=FoilQueryParams(),
    )


def xberg_config() -> XbergConfig:
    return XbergConfig(
        backend_type="xberg",
        description="test",
        upstream_url="http://xberg:8083/extract",
        authorized_api_key="key",
    )


class TestBuildParse:
    def test_round_trip(self):
        header = doc_header.DocHeader(SHA_PDF, "foil", "foil-qwen-3.5-27b")
        assert doc_header.parse(doc_header.build(header) + "# Doc") == header

    def test_round_trip_without_conf(self):
        header = doc_header.DocHeader(SHA_PDF, "docling")
        assert doc_header.parse(doc_header.build(header)) == header

    def test_tolerates_bom_and_leading_blank_lines(self):
        header = doc_header.DocHeader(SHA_PDF, "foil")
        text = "\ufeff\n\n" + doc_header.build(header) + "body"
        assert doc_header.parse(text) == header

    def test_tolerates_reworded_free_text(self):
        text = f"<!-- markgate: source_sha256={SHA_PDF} extraction_engine=foil anything -->\nx"
        assert doc_header.parse(text) == doc_header.DocHeader(SHA_PDF, "foil")

    def test_rejects_bad_sha_and_mid_document_header(self):
        assert (
            doc_header.parse(
                "<!-- markgate: source_sha256=abc extraction_engine=foil -->"
            )
            is None
        )
        text = "# Doc\n" + doc_header.build(doc_header.DocHeader(SHA_PDF, "foil"))
        assert doc_header.parse(text) is None

    def test_apply_never_duplicates(self):
        header = doc_header.DocHeader(SHA_PDF, "foil")
        once = doc_header.apply(MD_WITH_IMAGES, header)
        assert doc_header.apply(once, header) == once
        assert once.count("<!-- markgate:") == 1

    def test_parse_upload_ignores_binary(self):
        data = doc_header.build(doc_header.DocHeader(SHA_PDF, "foil")).encode()
        assert doc_header.parse_upload(data, "application/pdf") is None
        assert doc_header.parse_upload(data, "text/plain") is not None


class TestStampSource:
    def stamp(
        self,
        page_content,
        file_content,
        mime,
        config,
        version,
        monkeypatch,
        enabled=True,
    ):
        monkeypatch.setattr(services.settings, "markdown_header", enabled)
        monkeypatch.setattr(
            services,
            "VERSION_CONFIGS",
            {Version.FOIL_QWEN: foil_config(), Version.XBERG: xberg_config()},
        )
        doc = ProcessedDocument(
            page_content=page_content,
            metadata=Metadata({"extraction_engine": config.backend_type, "pages": 3}),
        )
        file_hash = services.compute_hash(file_content)
        services._stamp_source(doc, file_hash, mime, file_content, config, version)
        return doc, file_hash

    def test_regular_document(self, monkeypatch):
        doc, file_hash = self.stamp(
            MD_WITH_IMAGES,
            b"%PDF-1.7",
            "application/pdf",
            foil_config(),
            Version.FOIL_QWEN,
            monkeypatch,
        )
        assert doc.metadata.root == {
            "pages": 3,
            "source_sha256": file_hash,
            "extraction_engine": "foil",
            "extraction_engine_conf": "foil-qwen-3.5-27b",
        }
        assert doc_header.parse(doc.page_content) == doc_header.DocHeader(
            file_hash, "foil", "foil-qwen-3.5-27b"
        )
        assert doc.page_content.endswith(MD_WITH_IMAGES)

    def test_no_header_without_image_refs(self, monkeypatch):
        doc, _ = self.stamp(
            "# No image\n",
            b"%PDF",
            "application/pdf",
            foil_config(),
            Version.FOIL_QWEN,
            monkeypatch,
        )
        assert doc.page_content == "# No image\n"
        assert doc.metadata.root["extraction_engine_conf"] == "foil-qwen-3.5-27b"

    def test_no_header_for_backend_without_image_lookup(self, monkeypatch):
        doc, _ = self.stamp(
            MD_WITH_IMAGES,
            b"%PDF",
            "application/pdf",
            xberg_config(),
            Version.XBERG,
            monkeypatch,
        )
        assert doc.page_content == MD_WITH_IMAGES

    def test_no_header_when_disabled(self, monkeypatch):
        doc, _ = self.stamp(
            MD_WITH_IMAGES,
            b"%PDF",
            "application/pdf",
            foil_config(),
            Version.FOIL_QWEN,
            monkeypatch,
            enabled=False,
        )
        assert doc.page_content == MD_WITH_IMAGES

    def test_reingested_export_points_at_original_document(self, monkeypatch):
        original = doc_header.DocHeader(SHA_PDF, "foil", "foil-ministral-3-3b")
        exported = doc_header.build(original) + MD_WITH_IMAGES
        # Processed by another Version (xberg, no image lookup), passthrough content.
        doc, md_hash = self.stamp(
            exported,
            exported.encode(),
            "text/plain",
            xberg_config(),
            Version.XBERG,
            monkeypatch,
        )
        assert doc.metadata.root == {
            "pages": 3,
            "source_sha256": SHA_PDF,
            "extraction_engine": "foil",
            "extraction_engine_conf": "foil-ministral-3-3b",
            "input_sha256": md_hash,
        }
        assert doc_header.parse(doc.page_content) == original
        assert doc.page_content.count("<!-- markgate:") == 1
