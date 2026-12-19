"""Regression tests for document lookup, page counts, and PDF rendering defaults."""

import asyncio
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from mcp import types

from remarkable_mcp.server import mcp


def _document(name: str, doc_id: str, parent: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        VissibleName=name,
        ID=doc_id,
        Parent=parent,
        ModifiedClient=None,
        is_folder=False,
        tags=[],
    )


def _extraction(
    *,
    pages: int,
    typed_text: list[str] | None = None,
    handwritten_text: list[str] | None = None,
) -> dict:
    return {
        "typed_text": typed_text or [],
        "highlights": [],
        "handwritten_text": handwritten_text,
        "pages": pages,
        "page_ids": [f"page-{i}" for i in range(1, pages + 1)],
        "annotated_pages": [],
        "ocr_backend": "tesseract" if handwritten_text else None,
        "tags": [],
    }


def _pdf_bytes() -> bytes:
    import pymupdf

    pdf = pymupdf.open()
    pdf.new_page(width=445, height=594)
    pdf_bytes = pdf.tobytes()
    pdf.close()
    return pdf_bytes


def _pdf_archive(*, annotated: bool, user_added: bool) -> bytes:
    from remarkable_mcp import notebooks

    pdf_bytes = _pdf_bytes()

    page = {"id": "page-1"}
    if not user_added:
        page["redir"] = {"value": 0}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "doc.content",
            json.dumps({"fileType": "pdf", "cPages": {"pages": [page]}}),
        )
        archive.writestr("doc.pdf", pdf_bytes)
        if annotated:
            archive.writestr("page-1.rm", notebooks.page_rm_bytes("PDF annotation"))
    return output.getvalue()


async def _call_tool(name: str, arguments: dict) -> types.CallToolResult:
    return await mcp.call_tool(name, arguments)


def _response_json(result: types.CallToolResult) -> dict:
    return json.loads(result.content[0].text)


@pytest.fixture(autouse=True)
def _clear_root_path(monkeypatch):
    monkeypatch.delenv("REMARKABLE_ROOT_PATH", raising=False)


class TestArchivedMetadataShapes:
    """The shared archive predicate supports every transport's metadata object."""

    def test_cloud_ssh_local_dir_and_usb_shapes(self):
        from remarkable_mcp.local_dir import Document as LocalDocument
        from remarkable_mcp.ssh import Document as SSHDocument
        from remarkable_mcp.sync import Document as CloudDocument
        from remarkable_mcp.tools import _is_cloud_archived
        from remarkable_mcp.usb_web import Document as USBDocument

        cloud_trash = CloudDocument("cloud", "", "Cloud", "DocumentType", parent="trash")
        cloud_live = CloudDocument("cloud-live", "", "Cloud live", "DocumentType")
        ssh_trash = SSHDocument("ssh", "", "SSH", "DocumentType", parent="trash")
        local_trash = LocalDocument("local", "", "Local", "DocumentType", parent="trash")
        local_unsynced = LocalDocument(
            "local-live",
            "",
            "Local live",
            "DocumentType",
            synced=False,
        )
        usb_parent_named_trash = USBDocument(
            "usb",
            "",
            "USB",
            "DocumentType",
            parent="trash",
        )

        assert _is_cloud_archived(cloud_trash) is True
        assert _is_cloud_archived(cloud_live) is False
        assert _is_cloud_archived(ssh_trash) is True
        assert _is_cloud_archived(local_trash) is True
        assert _is_cloud_archived(local_unsynced) is False
        assert _is_cloud_archived(usb_parent_named_trash) is False


def _folder(name: str, folder_id: str, parent: str = "") -> SimpleNamespace:
    folder = _document(name, folder_id, parent=parent)
    folder.is_folder = True
    return folder


class TestTrashedAncestorFolders:
    """Trashing a folder leaves its children's Parent pointing at the folder."""

    def _collection(self):
        trashed_folder = _folder("Old Work", "old-work", parent="trash")
        nested = _document("Nested Notes", "nested", parent="old-work")
        live = _document("Live Notes", "live")
        return trashed_folder, nested, live

    def test_archive_predicate_follows_ancestors(self):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.tools import _is_cloud_archived
        from remarkable_mcp.usb_web import Document as USBDocument

        trashed_folder, nested, live = self._collection()
        items_by_id = get_items_by_id([trashed_folder, nested, live])

        assert _is_cloud_archived(nested, items_by_id) is True
        assert _is_cloud_archived(live, items_by_id) is False
        # Without the lookup only the item's own parent can be checked.
        assert _is_cloud_archived(nested) is False

        # USB never exposes trash, even under a folder whose parent id is "trash".
        usb_folder = USBDocument("usb-folder", "", "Folder", "CollectionType", parent="trash")
        usb_child = USBDocument("usb-child", "", "Child", "DocumentType", parent="usb-folder")
        usb_by_id = get_items_by_id([usb_folder, usb_child])
        assert _is_cloud_archived(usb_child, usb_by_id) is False

    def test_lookup_ignores_documents_in_trashed_folders(self):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.tools import _find_target_document

        collection = list(self._collection())
        items_by_id = get_items_by_id(collection)

        assert _find_target_document(collection, items_by_id, "Nested Notes") is None
        assert (
            _find_target_document(collection, items_by_id, "/trash/Old Work/Nested Notes") is None
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "arguments", "key"),
        [
            ("remarkable_browse", {"query": "Notes"}, "results"),
            ("remarkable_recent", {}, "documents"),
        ],
    )
    async def test_search_and_recent_hide_documents_in_trashed_folders(
        self, tool_name, arguments, key
    ):
        import remarkable_mcp.tools as tools

        client = Mock()
        client.get_meta_items.return_value = list(self._collection())

        with patch.object(tools, "get_rmapi", return_value=client):
            result = await _call_tool(tool_name, arguments)

        names = [entry["name"] for entry in _response_json(result)[key]]
        assert names == ["Live Notes"]

    @pytest.mark.asyncio
    async def test_browse_cannot_navigate_or_suggest_archived_folders(self):
        import remarkable_mcp.tools as tools

        old = _folder("Old", "old")
        old.is_cloud_archived = True
        child = _folder("Nested", "nested", parent="old")
        client = Mock()
        client.get_meta_items.return_value = [old, child]
        with patch.object(tools, "get_rmapi", return_value=client):
            result = await _call_tool("remarkable_browse", {"path": "/Old/Nested"})
        error = _response_json(result)["_error"]
        assert error["type"] == "folder_not_found"
        assert not error.get("did_you_mean")


class TestStatusDocumentCount:
    @pytest.mark.asyncio
    async def test_status_count_excludes_trashed_documents(self):
        import remarkable_mcp.tools as tools

        collection = [
            _document("Trashed", "trashed", parent="trash"),
            _folder("Old Work", "old-work", parent="trash"),
            _document("Nested", "nested", parent="old-work"),
            _document("Live", "live"),
        ]
        client = Mock()
        client.get_meta_items.return_value = collection

        with patch.object(tools, "get_rmapi", return_value=client):
            result = await _call_tool("remarkable_status", {})

        assert _response_json(result)["document_count"] == 1


class TestRootedTrashWrites:
    @pytest.mark.parametrize("root_path", ["/Work", "/trash/Work"])
    def test_rooted_lookup_rejects_trash_and_spoofed_paths(self, monkeypatch, root_path):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.write_tools import (
            _document_not_found,
            _folder_suggestions,
            _resolve_document,
            _resolve_parent_id,
        )

        monkeypatch.setenv("REMARKABLE_ROOT_PATH", root_path)
        user_trash = _folder("trash", "user-trash")
        root = _folder("Work", "root", parent="user-trash" if "/trash/" in root_path else "")
        old_root = _folder("Work", "old-root", parent="trash")
        old_folder = _folder("Archive", "old-folder", parent="old-root")
        old_notes = _document("Notes", "old-notes", parent="old-folder")
        spoofed = _document(root_path.strip("/") + "/Notes", "spoofed")
        live = _document("Notes", "live", parent="root")
        archive = _folder("Archive", "archive", parent="root")
        # Archived metadata can also mark an item without reparenting it.
        archived = _folder("Hidden", "hidden", parent="root")
        archived.is_cloud_archived = True
        hidden_child = _document("Hidden Notes", "hidden-child", parent="hidden")
        collection = [
            old_root,
            old_folder,
            old_notes,
            spoofed,
            archived,
            hidden_child,
            user_trash,
            root,
            live,
            archive,
        ]
        by_id = get_items_by_id(collection)

        assert _resolve_document("Notes", collection, by_id) is live
        assert _resolve_document("/Notes", collection, by_id) is live
        for path in ["/trash/Work/Archive/Notes", "Archive/Notes", "Hidden Notes", "Work", "/"]:
            assert _resolve_document(path, collection, by_id) is None
        assert _resolve_parent_id("/", by_id, collection) == "root"
        assert _resolve_parent_id("/Archive", by_id, collection) == "archive"
        assert _resolve_parent_id("/Hidden", by_id, collection) is None
        assert _resolve_parent_id("/trash/Work/Archive", by_id, collection) is None
        assert _folder_suggestions(collection, by_id) == ["/Archive"]
        with patch("remarkable_mcp.extract.find_similar_documents", return_value=[]) as similar:
            _document_not_found("Missing", collection, by_id)
        assert similar.call_args.args[1] == [live, archive]

    @pytest.mark.parametrize("archived_ancestor", [False, True])
    def test_archived_configured_root_is_not_writable(self, monkeypatch, archived_ancestor):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.write_tools import _resolve_document, _resolve_parent_id

        monkeypatch.setenv("REMARKABLE_ROOT_PATH", "/Work/Project")
        work = _folder("Work", "work")
        project = _folder("Project", "project", parent="work")
        doc = _document("Notes", "notes", parent="project")
        (work if archived_ancestor else project).is_cloud_archived = True
        collection = [work, project, doc]
        by_id = get_items_by_id(collection)
        assert _resolve_document("Notes", collection, by_id) is None
        assert _resolve_parent_id("/", by_id, collection) is None

    def test_unrooted_explicit_trash_path_reaches_nested_item_only(self):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.write_tools import _resolve_document, _resolve_parent_id

        old = _folder("Old", "old", parent="trash")
        notes = _document("Notes", "notes", parent="old")
        collection = [old, notes]
        by_id = get_items_by_id(collection)
        assert _resolve_document("/trash/Old/Notes", collection, by_id) is notes
        assert _resolve_document("trash/Old/Notes", collection, by_id) is None
        assert _resolve_document("Notes", collection, by_id) is None
        assert _resolve_parent_id("/trash/Old", by_id, collection) is None


class TestLiveDocumentLookup:
    def test_live_namesake_wins_and_trash_only_is_hidden(self):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.tools import _find_target_document

        trashed = _document("Shared name", "trashed", parent="trash")
        live = _document("Shared name", "live")
        collection = [trashed, live]

        assert _find_target_document(collection, get_items_by_id(collection), "Shared name") is live
        assert _find_target_document([trashed], get_items_by_id([trashed]), "Shared name") is None

    @pytest.mark.asyncio
    async def test_read_and_image_resolve_the_live_namesake(self):
        import remarkable_mcp.tools as tools

        trashed = _document("Shared name", "trashed", parent="trash")
        live = _document("Shared name", "live")
        client = Mock()
        client.get_meta_items.return_value = [trashed, live]
        client.download.return_value = b"document archive"

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="notebook"),
            patch.object(tools, "get_cached_ocr_result", return_value=None),
            patch.object(
                tools,
                "extract_text_from_document_zip",
                return_value=_extraction(pages=1, typed_text=["live content"]),
            ),
        ):
            read_result = await _call_tool(
                "remarkable_read",
                {"document": "Shared name", "include_ocr": True},
            )

        assert _response_json(read_result)["content"] == "live content"
        client.download.assert_called_once_with(live)

        client.reset_mock()
        client.get_meta_items.return_value = [trashed, live]
        client.download.return_value = b"document archive"
        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_document_page_count", return_value=1),
            patch.object(tools, "get_document_file_type", return_value="notebook"),
            patch.object(tools, "render_page_from_document_zip", return_value=b"png"),
        ):
            image_result = await _call_tool(
                "remarkable_image",
                {
                    "document": "Shared name",
                    "render_merged": False,
                    "compatibility": True,
                },
            )

        assert "_error" not in _response_json(image_result)
        client.download.assert_called_once_with(live)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "arguments"),
        [
            ("remarkable_read", {"document": "Meting Notes"}),
            ("remarkable_image", {"document": "Meting Notes"}),
        ],
    )
    async def test_trashed_documents_are_excluded_from_suggestions(self, tool_name, arguments):
        import remarkable_mcp.tools as tools

        trashed = _document("Meeting Notes Trash", "trashed", parent="trash")
        live = _document("Meeting Notes Live", "live")
        client = Mock()
        client.get_meta_items.return_value = [trashed, live]

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(
                tools,
                "find_similar_documents",
                return_value=["Meeting Notes Live"],
            ) as find_similar,
        ):
            result = await _call_tool(tool_name, arguments)

        candidates = find_similar.call_args.args[1]
        assert candidates == [live]
        assert _response_json(result)["_error"]["did_you_mean"] == ["Meeting Notes Live"]


class TestReadPageCounts:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("metadata", "expected"),
        [
            ({"cPages": {"pages": [{"id": "deleted", "deleted": {"value": 1}}]}}, 0),
            ({"pages": []}, 0),
            ({"formatVersion": 1}, None),
        ],
    )
    async def test_real_archive_distinguishes_empty_from_unknown(self, metadata, expected):
        import remarkable_mcp.tools as tools

        document = _document("Empty notebook", "empty-notebook")
        client = Mock()
        client.get_meta_items.return_value = [document]
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("doc.content", json.dumps(metadata))
            if expected == 0:
                archive.writestr("deleted.rm", b"deleted data")
        client.download.return_value = output.getvalue()

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="notebook"),
            patch.object(tools, "get_cached_ocr_result", return_value=None),
        ):
            result = await _call_tool(
                "remarkable_read", {"document": document.VissibleName, "include_ocr": True}
            )

        data = _response_json(result)
        assert data["total_pages"] == expected
        assert data["total_pages_known"] is (expected is not None)
        assert data["content"] == ""

    @pytest.mark.asyncio
    async def test_raw_epub_preserves_authoritative_zero(self):
        import remarkable_mcp.tools as tools

        document = _document("Empty EPUB", "empty-epub")
        client = Mock()
        client.get_meta_items.return_value = [document]
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("doc.content", json.dumps({"cPages": {"pages": []}}))
        client.download.return_value = output.getvalue()
        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="epub"),
            patch.object(tools, "download_raw_file", return_value=b"source"),
            patch.object(tools, "extract_text_from_epub", return_value="source text"),
        ):
            result = await _call_tool(
                "remarkable_read", {"document": document.VissibleName, "content_type": "raw"}
            )
        data = _response_json(result)
        assert data["content"] == "source text"
        assert data["total_pages"] == 0
        assert data["total_pages_known"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("label", "typed_text", "handwritten_text", "expected_content_pages", "expected_more"),
        [
            ("typed", ["typed notes"], None, 1, False),
            ("handwritten", [], ["ink one", "ink two"], 2, True),
            ("mixed", ["typed notes"], ["ink"], 1, False),
            ("blank", [], None, 1, False),
        ],
    )
    async def test_notebook_total_pages_are_physical(
        self,
        label,
        typed_text,
        handwritten_text,
        expected_content_pages,
        expected_more,
    ):
        import remarkable_mcp.tools as tools

        document = _document(f"{label} notebook", f"{label}-id")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"
        extraction = _extraction(
            pages=7,
            typed_text=typed_text,
            handwritten_text=handwritten_text,
        )

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="notebook"),
            patch.object(tools, "get_cached_ocr_result", return_value=None),
            patch.object(tools, "extract_text_from_document_zip", return_value=extraction),
        ):
            result = await _call_tool(
                "remarkable_read",
                {"document": document.VissibleName, "include_ocr": True},
            )

        data = _response_json(result)
        assert data["total_pages"] == 7
        assert data["content_pages"] == expected_content_pages
        assert data["more"] is expected_more
        assert data.get("next_page") == (2 if expected_more else None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_type", ["pdf", "epub"])
    async def test_pdf_and_epub_keep_text_pagination_separate(self, file_type):
        import remarkable_mcp.tools as tools

        document = _document(f"Long {file_type}", f"{file_type}-id")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"
        long_text = "x" * (tools.DEFAULT_PAGE_SIZE + 1)

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value=file_type),
            patch.object(tools, "download_raw_file", return_value=b"source"),
            patch.object(tools, "extract_text_from_pdf", return_value=long_text),
            patch.object(tools, "extract_text_from_epub", return_value=long_text),
            patch.object(
                tools,
                "extract_text_from_document_zip",
                return_value=_extraction(pages=5),
            ),
        ):
            result = await _call_tool("remarkable_read", {"document": document.VissibleName})

        data = _response_json(result)
        assert data["total_pages"] == 5
        assert data["content_pages"] == 2
        assert data["more"] is True
        assert data["next_page"] == 2

    @pytest.mark.asyncio
    async def test_raw_epub_uses_archive_page_count(self):
        import remarkable_mcp.tools as tools

        document = _document("Raw epub", "raw-epub")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="epub"),
            patch.object(tools, "download_raw_file", return_value=b"source"),
            patch.object(tools, "extract_text_from_epub", return_value="source text"),
            patch.object(tools, "get_document_page_count", return_value=6),
        ):
            result = await _call_tool(
                "remarkable_read",
                {"document": document.VissibleName, "content_type": "raw"},
            )

        data = _response_json(result)
        assert data["total_pages"] == 6
        assert data["total_pages_known"] is True
        assert data["content_pages"] == 1
        assert data["more"] is False
        client.download.assert_called_once_with(document)

    @pytest.mark.asyncio
    async def test_raw_pdf_counts_source_without_archive_download(self):
        import remarkable_mcp.tools as tools

        document = _document("Raw PDF", "raw-pdf")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.side_effect = AssertionError("raw PDF must not fetch the archive")
        pdf_bytes = _pdf_bytes()

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="pdf"),
            patch.object(tools, "download_raw_file", return_value=pdf_bytes) as download_raw,
            patch.object(tools, "extract_text_from_pdf", return_value="source text"),
        ):
            result = await _call_tool(
                "remarkable_read",
                {"document": document.VissibleName, "content_type": "raw"},
            )

        data = _response_json(result)
        assert "_error" not in data
        assert data["total_pages"] == 1
        assert data["total_pages_known"] is True
        assert data["content_pages"] == 1
        download_raw.assert_called_once_with(client, document, "pdf")
        client.download.assert_not_called()

    @pytest.mark.asyncio
    async def test_raw_epub_archive_failure_preserves_content(self):
        import remarkable_mcp.tools as tools

        document = _document("Offline EPUB", "offline-epub")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.side_effect = RuntimeError("archive unavailable")

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value="epub"),
            patch.object(tools, "download_raw_file", return_value=b"source"),
            patch.object(tools, "extract_text_from_epub", return_value="preserved raw text"),
        ):
            result = await _call_tool(
                "remarkable_read",
                {"document": document.VissibleName, "content_type": "raw"},
            )

        data = _response_json(result)
        assert "_error" not in data
        assert data["content"] == "preserved raw text"
        assert data["total_pages"] is None
        assert data["total_pages_known"] is False
        assert "archive could not be read" in data["page_count_note"]
        assert data["page_count_note"] in data["_hint"]
        client.download.assert_called_once_with(document)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("metadata_file_type", ["pdf", "notebook"])
    async def test_text_read_native_pdf_skips_unavailable_annotations(
        self,
        metadata_file_type,
    ):
        import remarkable_mcp.tools as tools

        document = _document("Native PDF text", "native-pdf-text")
        client = Mock()
        client.get_meta_items.return_value = [document]
        pdf_bytes = _pdf_bytes()
        client.download.return_value = pdf_bytes

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value=metadata_file_type),
            patch.object(tools, "download_raw_file", return_value=pdf_bytes),
            patch.object(tools, "extract_text_from_pdf", return_value="source text"),
            patch.object(
                tools,
                "extract_text_from_document_zip",
                side_effect=AssertionError("native PDF must not be parsed as a zip"),
            ),
        ):
            result = await _call_tool(
                "remarkable_read",
                {"document": document.VissibleName, "content_type": "text"},
            )

        data = _response_json(result)
        assert "_error" not in data
        assert data["content"] == "source text"
        assert data["total_pages"] == 1
        assert data["total_pages_known"] is True
        client.download.assert_called_once_with(document)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("metadata_file_type", ["pdf", "notebook"])
    async def test_annotations_read_native_pdf_is_explicitly_unavailable(
        self,
        metadata_file_type,
    ):
        import remarkable_mcp.tools as tools

        document = _document("Native PDF annotations", "native-pdf-annotations")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = _pdf_bytes()

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_file_type", return_value=metadata_file_type),
            patch.object(
                tools,
                "extract_text_from_document_zip",
                side_effect=AssertionError("native PDF must not be parsed as a zip"),
            ),
        ):
            result = await _call_tool(
                "remarkable_read",
                {"document": document.VissibleName, "content_type": "annotations"},
            )

        data = _response_json(result)
        assert data["_error"]["type"] == "annotations_not_available"
        assert "native PDF" in data["_error"]["message"]


class TestPdfRenderingDefault:
    @pytest.mark.asyncio
    async def test_schema_exposes_nullable_auto_default(self):
        tools = await mcp.list_tools()
        image_tool = next(tool for tool in tools if tool.name == "remarkable_image")
        schema = image_tool.input_schema["properties"]["render_merged"]

        assert schema["default"] is None
        assert {"type": "boolean"} in schema["anyOf"]
        assert {"type": "null"} in schema["anyOf"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("file_type", "render_merged", "expected_merged"),
        [
            ("pdf", None, True),
            ("notebook", None, False),
            ("pdf", False, False),
        ],
    )
    async def test_auto_mode_only_merges_pdf_backed_png(
        self,
        file_type,
        render_merged,
        expected_merged,
    ):
        import remarkable_mcp.tools as tools

        document = _document("Visual", "visual")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"
        arguments = {"document": "Visual", "compatibility": True}
        if render_merged is not None:
            arguments["render_merged"] = render_merged

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_document_page_count", return_value=1),
            patch.object(tools, "get_document_file_type", return_value=file_type),
            patch.object(
                tools,
                "render_merged_page_from_document_zip",
                return_value=(b"merged png", None),
            ) as merged_renderer,
            patch.object(
                tools, "render_page_from_document_zip", return_value=b"strokes"
            ) as strokes,
        ):
            result = await _call_tool("remarkable_image", arguments)

        data = _response_json(result)
        assert data["merged"] is expected_merged
        if expected_merged:
            merged_renderer.assert_called_once()
            strokes.assert_not_called()
        else:
            merged_renderer.assert_not_called()
            strokes.assert_called_once()

    @pytest.mark.asyncio
    async def test_auto_mode_preserves_user_added_pdf_page_annotation_fallback(self):
        import remarkable_mcp.tools as tools

        document = _document("PDF with added page", "pdf-added")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"
        note = "Page has no PDF underlay (user-added page); annotation-only render."

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_document_page_count", return_value=2),
            patch.object(tools, "get_document_file_type", return_value="pdf"),
            patch.object(
                tools,
                "render_merged_page_from_document_zip",
                return_value=(b"annotation png", note),
            ),
        ):
            result = await _call_tool(
                "remarkable_image",
                {"document": document.VissibleName, "page": 2, "compatibility": True},
            )

        data = _response_json(result)
        assert data["merged"] is False
        assert "user-added page" in data["_hint"]

    @pytest.mark.asyncio
    async def test_explicit_annotation_only_skips_pdf_underlay_fallback(self):
        import remarkable_mcp.tools as tools

        document = _document("Annotation only", "annotation-only")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_document_page_count", return_value=1),
            patch.object(tools, "get_document_file_type", return_value="pdf"),
            patch.object(tools, "render_page_from_document_zip", return_value=None),
            patch.object(
                tools,
                "render_mapped_pdf_page_from_document_zip",
                return_value=(b"pdf underlay", True),
            ) as pdf_fallback,
            patch.object(
                tools,
                "render_page_full_page_from_document_zip",
                return_value=(b"blank annotation page", (1404.0, 1872.0)),
            ) as blank_page,
        ):
            result = await _call_tool(
                "remarkable_image",
                {
                    "document": document.VissibleName,
                    "render_merged": False,
                    "compatibility": True,
                },
            )

        data = _response_json(result)
        assert "_error" not in data
        assert data["merged"] is False
        assert data["render_source"] == "strokes"
        pdf_fallback.assert_not_called()
        blank_page.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("annotated", "user_added", "expected_merged"),
        [
            (False, False, True),
            (True, False, True),
            (False, True, False),
            (True, True, False),
        ],
    )
    async def test_auto_mode_renders_imported_and_user_added_pdf_pages(
        self,
        annotated,
        user_added,
        expected_merged,
    ):
        import remarkable_mcp.tools as tools

        document = _document("PDF variants", "pdf-variants")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = _pdf_archive(
            annotated=annotated,
            user_added=user_added,
        )

        with patch.object(tools, "get_rmapi", return_value=client):
            result = await _call_tool(
                "remarkable_image",
                {"document": document.VissibleName, "compatibility": True},
            )

        data = _response_json(result)
        assert "_error" not in data
        assert data["image_base64"]
        assert data["merged"] is expected_merged

    @pytest.mark.asyncio
    async def test_svg_auto_mode_remains_annotation_only_without_warning(self):
        import remarkable_mcp.tools as tools

        document = _document("PDF SVG", "pdf-svg")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = b"document archive"

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(tools, "get_document_page_count", return_value=1),
            patch.object(tools, "get_document_file_type", return_value="pdf"),
            patch.object(
                tools,
                "render_page_from_document_zip_svg",
                return_value="<svg></svg>",
            ),
        ):
            result = await _call_tool(
                "remarkable_image",
                {
                    "document": document.VissibleName,
                    "output_format": "svg",
                    "compatibility": True,
                },
            )

        data = _response_json(result)
        assert data["merged"] is False
        assert "render_merged is only supported" not in data["_hint"]

    @pytest.mark.asyncio
    async def test_native_pdf_download_renders_png_without_zip_parsing(self):
        import remarkable_mcp.tools as tools

        document = _document("Native PDF image", "native-pdf-image")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = _pdf_bytes()

        with (
            patch.object(tools, "get_rmapi", return_value=client),
            patch.object(
                tools,
                "get_document_page_count",
                side_effect=AssertionError("native PDF must not use zip page counting"),
            ),
            patch.object(
                tools,
                "get_document_file_type",
                side_effect=AssertionError("native PDF must not use zip type detection"),
            ),
        ):
            result = await _call_tool(
                "remarkable_image",
                {"document": document.VissibleName, "compatibility": True},
            )

        data = _response_json(result)
        assert "_error" not in data
        assert data["total_pages"] == 1
        assert data["render_source"] == "tablet_pdf"
        assert data["merged"] is False
        assert data["image_base64"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "error_type"),
        [
            ({"output_format": "svg"}, "svg_not_available"),
            ({"render_merged": False}, "annotation_only_not_available"),
        ],
    )
    async def test_native_pdf_download_rejects_archive_only_render_modes(
        self,
        arguments,
        error_type,
    ):
        import remarkable_mcp.tools as tools

        document = _document("Native PDF limits", "native-pdf-limits")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = _pdf_bytes()

        with patch.object(tools, "get_rmapi", return_value=client):
            result = await _call_tool(
                "remarkable_image",
                {"document": document.VissibleName, **arguments},
            )

        data = _response_json(result)
        assert data["_error"]["type"] == error_type


class TestCanvasArchivedLookup:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("metadata", "error_type"),
        [
            ({"fileType": "pdf", "formatVersion": 1}, "page_count_unavailable"),
            (
                {"fileType": "pdf", "cPages": {"pages": [{"id": "d", "deleted": {"value": 1}}]}},
                "no_pages",
            ),
        ],
    )
    async def test_canvas_public_tool_distinguishes_unknown_and_empty(self, metadata, error_type):
        import remarkable_mcp.api as api

        document = _document("Canvas PDF", "canvas-pdf")
        client = Mock()
        client.get_meta_items.return_value = [document]
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("doc.content", json.dumps(metadata))
            archive.writestr("doc.pdf", _pdf_bytes())
            if error_type == "no_pages":
                archive.writestr("d.rm", b"deleted data")
        client.download.return_value = archive_bytes.getvalue()
        with (
            patch.object(api, "get_rmapi", return_value=client),
            patch.object(api, "download_raw_file") as raw_pdf,
        ):
            result = await _call_tool("remarkable_canvas", {"document": document.VissibleName})
        assert _response_json(result)["_error"]["type"] == error_type
        raw_pdf.assert_not_called()

    @pytest.mark.asyncio
    async def test_canvas_public_tool_preserves_mapped_pdf_fallback(self):
        import remarkable_mcp.api as api
        import remarkable_mcp.extract as extract

        document = _document("Canvas PDF", "canvas-pdf")
        client = Mock()
        client.get_meta_items.return_value = [document]
        client.download.return_value = _pdf_archive(annotated=False, user_added=False)
        with (
            patch.object(api, "get_rmapi", return_value=client),
            patch.object(api, "get_active_transport", return_value="cloud"),
            patch.object(extract, "render_page_full_page_from_document_zip", return_value=None),
        ):
            result = await _call_tool("remarkable_canvas", {"document": document.VissibleName})
        assert result.structured_content["total_pages"] == 1
        assert result.structured_content["render_source"] == "tablet_pdf"

    @pytest.mark.asyncio
    async def test_canvas_resolves_live_namesake(self, monkeypatch):
        from PIL import Image

        import remarkable_mcp.api as api
        import remarkable_mcp.extract as extract
        from remarkable_mcp.app_canvas import _render_canvas_page

        image = io.BytesIO()
        Image.new("RGB", (12, 16), "white").save(image, "PNG")
        trashed = _document("Canvas notes", "trash", parent="trash")
        live = _document("Canvas notes", "live")
        client = Mock()
        client.get_meta_items.return_value = [trashed, live]
        client.download.return_value = b"document archive"

        monkeypatch.setattr(api, "get_rmapi", lambda: client)
        monkeypatch.setattr(api, "get_items_by_id", lambda items: {item.ID: item for item in items})
        monkeypatch.setattr(api, "get_item_path", lambda doc, items: f"/{doc.VissibleName}")
        monkeypatch.setattr(api, "get_active_transport", lambda: "cloud")
        monkeypatch.setattr(api, "download_raw_file", lambda client, doc, ext: None)
        monkeypatch.setattr(extract, "get_background_color", lambda: "#FBFBFB")
        monkeypatch.setattr(extract, "get_document_page_count", lambda path: 1)
        monkeypatch.setattr(extract, "get_document_file_type", lambda path: "notebook")
        monkeypatch.setattr(
            extract,
            "render_page_full_page_from_document_zip",
            lambda path, page, **kwargs: (image.getvalue(), (820.0, 1458.0)),
        )

        result = await _render_canvas_page("Canvas notes", 1, None)

        assert isinstance(result, types.CallToolResult)
        assert result.structured_content["document_name"] == "Canvas notes"
        client.download.assert_called_once_with(live)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("nested", [False, True])
    async def test_canvas_excludes_trash_from_suggestions(self, monkeypatch, nested):
        import remarkable_mcp.api as api
        import remarkable_mcp.extract as extract
        from remarkable_mcp.app_canvas import _render_canvas_page

        folder = _folder("Old", "old", parent="trash")
        trashed = _document("Meeting notes trash", "trashed", parent="old" if nested else "trash")
        live = _document("Meeting notes live", "live")
        client = Mock()
        client.get_meta_items.return_value = [folder, trashed, live]
        candidates = []

        monkeypatch.setattr(api, "get_rmapi", lambda: client)
        monkeypatch.setattr(api, "get_items_by_id", lambda items: {item.ID: item for item in items})
        monkeypatch.setattr(extract, "get_background_color", lambda: "#FBFBFB")

        def find_similar(query, documents):
            candidates.extend(documents)
            return ["Meeting notes live"]

        monkeypatch.setattr(extract, "find_similar_documents", find_similar)

        result = await _render_canvas_page("Meting notes", 1, None)

        assert isinstance(result, str)
        assert candidates == [live]
        assert json.loads(result)["_error"]["did_you_mean"] == ["Meeting notes live"]


class _ResourceRecorder:
    def __init__(self):
        self.uris: list[str] = []

    def resource(self, uri, **kwargs):
        self.uris.append(uri)

        def register(function):
            return function

        return register


@pytest.fixture
def resource_registry(monkeypatch):
    import remarkable_mcp.resources as resources

    recorder = _ResourceRecorder()
    monkeypatch.setattr(resources, "mcp", recorder)
    monkeypatch.setattr(resources, "_registered_docs", set())
    monkeypatch.setattr(resources, "_registered_raw", set())
    monkeypatch.setattr(resources, "_registered_img", set())
    monkeypatch.setattr(resources, "_registered_uris", set())
    monkeypatch.setattr(resources, "_img_uri_to_doc", {})
    return resources, recorder


class TestArchivedResourceRegistration:
    @pytest.mark.parametrize("nested", [False, True])
    def test_synchronous_registration_skips_trash(self, monkeypatch, resource_registry, nested):
        import remarkable_mcp.api as api

        resources, recorder = resource_registry
        folder = _folder("Old", "old", parent="trash")
        trashed = _document("Duplicate", "trashed", parent="old" if nested else "trash")
        live = _document("Duplicate", "live")
        client = Mock()
        client.get_meta_items.return_value = [folder, trashed, live]
        client.get_all_file_types.return_value = {"trashed": "notebook", "live": "notebook"}
        monkeypatch.setattr(api, "get_rmapi", lambda: client)

        assert resources.load_all_documents_sync() == 1
        assert resources._registered_docs == {"live"}
        assert all("_1" not in uri for uri in recorder.uris)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("nested", [False, True])
    async def test_background_registration_skips_trash(
        self, monkeypatch, resource_registry, nested
    ):
        import remarkable_mcp.api as api

        resources, recorder = resource_registry
        folder = _folder("Old", "old", parent="trash")
        trashed = _document("Archived notes", "trashed", parent="old" if nested else "trash")
        live = _document("Live notes", "live")
        client = Mock()
        client.get_meta_items.return_value = [folder, trashed, live]
        monkeypatch.setattr(api, "get_rmapi", lambda: client)

        await resources._load_documents_background(asyncio.Event())

        assert resources._registered_docs == {"live"}
        assert all(
            "Archived%20notes" not in uri and "Archived notes" not in uri for uri in recorder.uris
        )
