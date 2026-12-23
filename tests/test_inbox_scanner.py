"""
tests/test_inbox_scanner.py
Tests for tools/inbox_scanner.py.
"""

from pathlib import Path

import pytest

from loci.tools import inbox_scanner as scanner


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def stage_root(tmp_path):
    """Create a minimal loci-stage/ structure."""
    root = tmp_path / "loci-stage"
    root.mkdir()
    return root


def _write_bytes_of_size(path: Path, size: int) -> None:
    """Create a file of exactly `size` bytes without materialising a big buffer."""
    with path.open("wb") as fh:
        fh.seek(size - 1)
        fh.write(b"\0")


# The bug report's "~1MB" boundary. Content extraction reads a file as text, so
# anything past this must route to the file batch instead of the content batch.
_ONE_MIB = 1024 * 1024


# ---------------------------------------------------------------------------
# classify tests (via scan_stage)
# ---------------------------------------------------------------------------

def test_epub_classifies_as_file_asset_book(stage_root):
    (stage_root / "book.epub").write_bytes(b"fake epub")
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    item = items[0]
    assert item["category"] == "file"
    assert item["action"] == "ingest-asset"
    assert item["type"] == "asset"
    assert item["subtype"] == "book"
    assert item["format"] == "epub"
    assert item["path"] == "book.epub"


def test_mobi_classifies_as_ebook(stage_root):
    (stage_root / "book.mobi").write_bytes(b"fake mobi")
    result = scanner.scan_stage(stage_root)
    assert len(result["items"]) == 1
    assert result["items"][0]["subtype"] == "book"


def test_pdf_classifies_as_file_asset(stage_root):
    # PDFs are binary, so they route to the file batch (asset node) at any size.
    (stage_root / "thesis.pdf").write_bytes(b"fake pdf")
    result = scanner.scan_stage(stage_root)
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["category"] == "file"
    assert item["action"] == "ingest-asset"
    assert item["type"] == "asset"
    assert item["subtype"] == "book"
    assert item["path"] == "thesis.pdf"


def test_md_in_root_classifies_as_content_document(stage_root):
    (stage_root / "note.md").write_text("# My Note\n", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    item = items[0]
    assert item["category"] == "content"
    assert item["action"] == "save-document"
    assert item["type"] == "document"
    assert item["path"] == "note.md"


def test_txt_in_root_classifies_as_content_document(stage_root):
    (stage_root / "notes.txt").write_text("plain text", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert any(it["type"] == "document" for it in items)


def test_large_txt_routes_to_file_batch(stage_root):
    # >1MB text files are opaque assets, not text to extract.
    _write_bytes_of_size(stage_root / "big.txt", _ONE_MIB + 1)
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    assert items[0]["category"] == "file"
    assert items[0]["action"] == "ingest-asset"
    assert items[0]["type"] == "asset"
    assert result["summary"]["total_files"] == 1
    assert result["summary"]["total_content"] == 0


def test_large_md_routes_to_file_batch(stage_root):
    _write_bytes_of_size(stage_root / "big.md", _ONE_MIB + 1)
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    assert items[0]["category"] == "file"


def test_large_pdf_routes_to_file_batch(stage_root):
    _write_bytes_of_size(stage_root / "big.pdf", _ONE_MIB + 1)
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    assert items[0]["category"] == "file"
    assert result["summary"]["total_files"] == 1
    assert result["summary"]["total_content"] == 0


def test_large_html_routes_to_file_batch(stage_root):
    # The size guard applies to article suffixes too, not just documents.
    _write_bytes_of_size(stage_root / "big.html", _ONE_MIB + 1)
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    assert items[0]["category"] == "file"
    assert result["summary"]["total_files"] == 1
    assert result["summary"]["total_content"] == 0


def test_file_exactly_one_mib_stays_content(stage_root):
    # The threshold is a strict `>`: exactly 1 MiB is still text to extract.
    _write_bytes_of_size(stage_root / "exact.md", _ONE_MIB)
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    assert items[0]["category"] == "content"
    assert items[0]["action"] == "save-document"
    assert result["summary"]["total_content"] == 1
    assert result["summary"]["total_files"] == 0


def test_small_md_and_txt_stay_content_when_large_file_present(stage_root):
    # The >1MB threshold must not push small text files into the file bucket.
    (stage_root / "small.md").write_text("hi", encoding="utf-8")
    (stage_root / "small.txt").write_text("hi", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    assert result["summary"]["total_content"] == 2
    assert result["summary"]["total_files"] == 0


def test_html_in_root_classifies_as_content_article(stage_root):
    (stage_root / "page.html").write_text("<html/>", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    items = result["items"]
    assert len(items) == 1
    item = items[0]
    assert item["category"] == "content"
    assert item["action"] == "save-content"
    assert item["type"] == "article"




def test_inbox_plan_yaml_is_skipped(stage_root):
    (stage_root / ".inbox-plan.yaml").write_text("version: 1\n", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    assert len(result["items"]) == 0


def test_hidden_files_are_skipped(stage_root):
    (stage_root / ".hidden-file.md").write_text("secret", encoding="utf-8")
    (stage_root / ".hidden.epub").write_bytes(b"hidden")
    result = scanner.scan_stage(stage_root)
    assert len(result["items"]) == 0


def test_unknown_extension_is_skipped_with_warning(stage_root):
    (stage_root / "file.xyz").write_bytes(b"unknown")
    result = scanner.scan_stage(stage_root)
    assert len(result["items"]) == 0
    assert len(result["extraction_warnings"]) == 1
    assert ".xyz" in result["extraction_warnings"][0]["error"]


def test_summary_counts_are_correct(stage_root):
    (stage_root / "book1.epub").write_bytes(b"epub")
    (stage_root / "book2.epub").write_bytes(b"epub")
    (stage_root / "note.md").write_text("content", encoding="utf-8")
    (stage_root / "thesis.pdf").write_bytes(b"pdf")

    result = scanner.scan_stage(stage_root)
    summary = result["summary"]
    assert summary["total_files"] == 3   # 2 epubs + 1 pdf
    assert summary["total_content"] == 1  # 1 md


def test_runs_estimated_calculated_correctly(stage_root):
    # Create 51 epub files to exceed one run of 50
    for i in range(51):
        (stage_root / f"book{i:03d}.epub").write_bytes(b"epub")
    result = scanner.scan_stage(stage_root)
    assert result["summary"]["runs_estimated"]["files"] == 2  # ceil(51/50)


def test_items_have_sequential_ids(stage_root):
    (stage_root / "book1.epub").write_bytes(b"epub")
    (stage_root / "book2.epub").write_bytes(b"epub")
    (stage_root / "note.md").write_text("content", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    ids = [it["id"] for it in result["items"]]
    assert ids == list(range(1, len(ids) + 1))


def test_scan_empty_stage(stage_root):
    result = scanner.scan_stage(stage_root)
    assert result["items"] == []
    assert result["summary"]["total_files"] == 0
    assert result["summary"]["total_content"] == 0


def test_subdirs_in_root_are_skipped_with_warning(stage_root):
    subdir = stage_root / "otherdir"
    subdir.mkdir()
    (subdir / "note.md").write_text("content", encoding="utf-8")
    result = scanner.scan_stage(stage_root)
    paths = [it["path"] for it in result["items"]]
    assert not any("otherdir" in p for p in paths)
    assert any("otherdir/" in w["path"] for w in result["extraction_warnings"])


def test_azw3_classifies_as_ebook(stage_root):
    (stage_root / "book.azw3").write_bytes(b"azw3")
    result = scanner.scan_stage(stage_root)
    assert len(result["items"]) == 1
    assert result["items"][0]["subtype"] == "book"


