#!/usr/bin/env python3
"""
Tests for reMarkable MCP Server

Focused handler tests call MCPServer directly. Dual-era protocol behavior is
covered through SDK v2's first-class in-memory Client in test_mcp_v2.py.
"""

import json
import os
import sys
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
import requests
from mcp import Client

from remarkable_mcp.api import (
    get_item_path,
    get_items_by_id,
    register_and_get_token,
)
from remarkable_mcp.extract import (
    extract_text_from_document_zip,
    extract_text_from_rm_file,
    find_similar_documents,
)
from remarkable_mcp.responses import (
    make_error,
    make_response,
)
from remarkable_mcp.server import mcp


async def _call_tool(name: str, arguments: dict):
    """Call a tool directly for focused handler tests."""
    return await mcp.call_tool(name, arguments)


async def _list_tools():
    """List registered tools for focused schema tests."""
    return await mcp.list_tools()


async def _list_resources():
    """List registered resources for focused schema tests."""
    return await mcp.list_resources()


@pytest.fixture(autouse=True)
def _restore_tool_registry():
    """Restore the import-time tool registry after every test.

    Tests re-register write tools under patched transports and pop them in
    cleanup. Popping a tool the default cloud import also registers (e.g.
    ``remarkable_mkdir``) would otherwise shrink the surface seen by every
    later test, and make later assertions depend on test order.
    """
    tools = mcp._tool_manager._tools
    snapshot = dict(tools)
    yield
    tools.clear()
    tools.update(snapshot)


# =============================================================================
# Test Fixtures
# =============================================================================


@pytest.fixture
def mock_document():
    """Create a mock Document object."""
    doc = Mock()
    doc.VissibleName = "Test Document"
    doc.ID = "doc-123"
    doc.Parent = ""
    doc.ModifiedClient = "2024-01-15T10:30:00Z"
    return doc


@pytest.fixture
def mock_folder():
    """Create a mock Folder object."""
    folder = Mock()
    folder.VissibleName = "Test Folder"
    folder.ID = "folder-456"
    folder.Parent = ""
    return folder


@pytest.fixture
def mock_collection(mock_document, mock_folder):
    """Create a mock collection of items."""
    return [mock_document, mock_folder]


@pytest.fixture
def sample_zip_file():
    """Create a sample reMarkable document zip for testing."""
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        with zipfile.ZipFile(tmp.name, "w") as zf:
            # Add a sample text file
            zf.writestr("sample.txt", "This is sample text content")
            # Add a sample content json
            zf.writestr("metadata.content", '{"text": "Content metadata text"}')
        yield Path(tmp.name)
    Path(tmp.name).unlink(missing_ok=True)


# =============================================================================
# Test MCP Server Initialization
# =============================================================================


class TestMCPServerInitialization:
    """Test MCP server initialization and basic functionality."""

    def test_server_name(self):
        """Test that server has correct name."""
        assert mcp.name == "remarkable"

    @pytest.mark.asyncio
    async def test_tools_registered(self):
        """Test that all expected tools are registered."""
        tools = await _list_tools()
        tool_names = [tool.name for tool in tools]

        expected_tools = [
            "remarkable_read",
            "remarkable_browse",
            "remarkable_recent",
            "remarkable_search",
            "remarkable_status",
            "remarkable_image",
            "remarkable_export",
            "remarkable_canvas",
        ]

        for tool_name in expected_tools:
            assert tool_name in tool_names, f"Tool {tool_name} not found"

    @pytest.mark.asyncio
    async def test_tools_count(self):
        """Cloud default: 7 read/export tools + always-on canvas + 7 write tools.

        The write tools include ``remarkable_author``, so the default cloud
        surface is 15 tools.
        """
        tools = await _list_tools()
        assert len(tools) == 15, f"Expected 15 tools, got {len(tools)}"

    @pytest.mark.asyncio
    async def test_tool_schemas(self):
        """Test that tools have proper schemas."""
        tools = await _list_tools()

        for tool in tools:
            assert tool.name, "Tool should have a name"
            assert tool.description, "Tool should have a description"
            assert hasattr(tool, "input_schema"), "Tool should have input_schema"

    @pytest.mark.asyncio
    async def test_all_tools_have_xml_docstrings(self):
        """Test that all tools have XML-structured documentation."""
        tools = await _list_tools()

        for tool in tools:
            # Check for XML tags in description
            desc = tool.description
            assert "<usecase>" in desc, f"Tool {tool.name} missing <usecase> tag"


# =============================================================================
# Test Helper Functions
# =============================================================================


class TestHelperFunctions:
    """Test helper functions."""

    def test_make_response(self):
        """Test response creation with hint."""
        data = {"key": "value"}
        result = make_response(data, "This is a hint")
        parsed = json.loads(result)

        assert parsed["key"] == "value"
        assert parsed["_hint"] == "This is a hint"

    def test_make_error(self):
        """Test error creation with suggestions."""
        result = make_error(
            error_type="test_error",
            message="Something went wrong",
            suggestion="Try this instead",
            did_you_mean=["option1", "option2"],
        )
        parsed = json.loads(result)

        assert parsed["_error"]["type"] == "test_error"
        assert parsed["_error"]["message"] == "Something went wrong"
        assert parsed["_error"]["suggestion"] == "Try this instead"
        assert parsed["_error"]["did_you_mean"] == ["option1", "option2"]

    def test_make_error_without_did_you_mean(self):
        """Test error creation without did_you_mean."""
        result = make_error(
            error_type="test_error", message="Error message", suggestion="Suggestion"
        )
        parsed = json.loads(result)

        assert "did_you_mean" not in parsed["_error"]

    def test_find_similar_documents(self):
        """Test fuzzy document matching."""
        docs = [
            Mock(VissibleName="Meeting Notes"),
            Mock(VissibleName="Project Plan"),
            Mock(VissibleName="Notes Daily"),
        ]

        # Exact partial match
        results = find_similar_documents("Notes", docs)
        assert "Meeting Notes" in results or "Notes Daily" in results

        # Fuzzy match
        results = find_similar_documents("Meating", docs, limit=3)
        assert len(results) <= 3

    def test_get_items_by_id(self, mock_collection):
        """Test building ID lookup dict."""
        items_by_id = get_items_by_id(mock_collection)

        assert "doc-123" in items_by_id
        assert "folder-456" in items_by_id

    def test_get_item_path(self, mock_document, mock_collection):
        """Test getting full item path."""
        items_by_id = get_items_by_id(mock_collection)
        path = get_item_path(mock_document, items_by_id)

        assert path == "/Test Document"

    def test_get_item_path_nested(self, mock_folder):
        """Test getting path for nested item."""
        # Create nested structure
        child_doc = Mock()
        child_doc.VissibleName = "Child Doc"
        child_doc.ID = "child-789"
        child_doc.Parent = mock_folder.ID

        items_by_id = {mock_folder.ID: mock_folder, child_doc.ID: child_doc}

        path = get_item_path(child_doc, items_by_id)
        assert path == "/Test Folder/Child Doc"

    def test_get_item_path_trashed_document(self):
        """A trashed document must not look like a root-level document."""
        doc = Mock(VissibleName="Morning Pages", ID="doc-trash", Parent="trash", is_folder=False)

        path = get_item_path(doc, {doc.ID: doc})
        assert path == "/trash/Morning Pages"

    def test_get_item_path_inside_trashed_folder(self):
        """Items nested in a trashed folder are reported under /trash."""
        folder = Mock(VissibleName="Old Work", ID="folder-trash", Parent="trash", is_folder=True)
        doc = Mock(VissibleName="Notes", ID="doc-nested", Parent=folder.ID, is_folder=False)

        path = get_item_path(doc, {folder.ID: folder, doc.ID: doc})
        assert path == "/trash/Old Work/Notes"


# =============================================================================
# Test Text Extraction
# =============================================================================


class TestTextExtraction:
    """Test text extraction functions."""

    def test_extract_text_from_document_zip(self, sample_zip_file):
        """Test extracting text from a zip file."""
        result = extract_text_from_document_zip(sample_zip_file)

        assert "typed_text" in result
        assert "highlights" in result
        assert "handwritten_text" in result
        assert "pages" in result

        # Should have extracted text from txt file
        assert any("sample text" in text.lower() for text in result["typed_text"])

    def test_extract_text_from_rm_file_no_rmscene(self):
        """Test graceful fallback when rmscene not available."""
        # Create a dummy file
        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as tmp:
            tmp.write(b"dummy data")
            tmp_path = Path(tmp.name)

        try:
            # This should return empty list if rmscene fails
            result = extract_text_from_rm_file(tmp_path)
            assert isinstance(result, list)
        finally:
            tmp_path.unlink(missing_ok=True)


# =============================================================================
# Test remarkable_status Tool
# =============================================================================


class TestRemarkableStatus:
    """Test remarkable_status tool."""

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_status_authenticated(self, mock_get_rmapi):
        """Test status when authenticated."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_status", {})
        data = json.loads(result.content[0].text)

        assert data["authenticated"] is True
        assert "transport" in data
        assert "connection" in data
        assert data["status"] == "connected"
        assert "_hint" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_status_capability_matrix(self, mock_get_rmapi):
        """Status exposes per-transport and effective capability matrices."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_status", {})
        data = json.loads(result.content[0].text)

        assert "write_enabled" in data
        assert "capabilities" in data
        assert "capabilities_by_transport" in data

        matrix = data["capabilities_by_transport"]
        # All four transports are described.
        assert set(matrix) == {"cloud", "ssh", "usb-web", "local-dir"}
        # Read/render/export are universal.
        for caps in matrix.values():
            assert caps["read"] is True
            assert caps["render"] is True
            assert caps["export"] is True
        # Cloud and SSH have full write surface; USB web is upload-only.
        for mode in ("cloud", "ssh"):
            assert all(matrix[mode][op] for op in ("upload", "mkdir", "move", "rename", "delete"))
        assert matrix["usb-web"]["upload"] is True
        assert not any(matrix["usb-web"][op] for op in ("mkdir", "move", "rename", "delete"))
        # Local directory is strictly read-only.
        assert not any(
            matrix["local-dir"][op] for op in ("upload", "mkdir", "move", "rename", "delete")
        )

        # Effective capabilities always cover read/render/export.
        assert data["capabilities"]["read"] is True
        assert data["capabilities"]["render"] is True
        assert data["capabilities"]["export"] is True

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_status_not_authenticated(self, mock_get_rmapi):
        """Test status when not authenticated."""
        mock_get_rmapi.side_effect = RuntimeError("Failed to authenticate")

        result = await _call_tool("remarkable_status", {})
        data = json.loads(result.content[0].text)

        assert data["authenticated"] is False
        assert "error" in data
        assert "_hint" in data
        # Hint should include registration instructions or SSH mode
        assert "register" in data["_hint"].lower() or "ssh" in data["_hint"].lower()

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_status_reports_cloud_after_fallback(self, mock_get_rmapi, monkeypatch):
        """When USB/SSH falls back to cloud, status reports the effective transport."""
        import remarkable_mcp.api as api

        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", True)
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", False)
        # Simulate that get_rmapi() already resolved to a cloud fallback.
        monkeypatch.setattr(api, "get_active_transport", lambda: "cloud")

        mock_client = Mock()
        mock_client.get_meta_items.return_value = []
        mock_get_rmapi.return_value = mock_client

        result = await _call_tool("remarkable_status", {})
        data = json.loads(result.content[0].text)

        assert data["authenticated"] is True
        assert data["transport"] == "cloud"
        assert data["fell_back_to_cloud"] is True
        # Effective capabilities reflect cloud (full write surface when enabled).
        assert data["capabilities"]["read"] is True
        assert "usb-web" in data["_hint"]  # mentions what it fell back from
        assert "fell back" in data["_hint"].lower()


# =============================================================================
# Test remarkable_browse Tool
# =============================================================================


class TestRemarkableBrowse:
    """Test remarkable_browse tool."""

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_browse_root(self, mock_get_rmapi):
        """Test browsing root folder."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_browse", {"path": "/"})
        data = json.loads(result.content[0].text)

        assert data["mode"] == "browse"
        assert data["path"] == "/"
        assert "_hint" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_browse_search_mode(self, mock_get_rmapi):
        """Test search mode."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client

        # Create mock items that have VissibleName
        mock_doc = Mock()
        mock_doc.VissibleName = "Test Document"
        mock_doc.ID = "doc-123"
        mock_doc.Parent = ""
        mock_doc.ModifiedClient = "2024-01-15"
        mock_doc.is_folder = False
        mock_doc.is_cloud_archived = False
        mock_doc.tags = []

        mock_client.get_meta_items.return_value = [mock_doc]

        result = await _call_tool("remarkable_browse", {"query": "Test"})
        data = json.loads(result.content[0].text)

        assert data["mode"] == "search"
        assert data["query"] == "Test"
        assert "results" in data
        assert "_hint" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_browse_error_handling(self, mock_get_rmapi):
        """Test error handling in browse."""
        mock_get_rmapi.side_effect = RuntimeError("Connection failed")

        result = await _call_tool("remarkable_browse", {"path": "/"})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "browse_failed"


# =============================================================================
# Test remarkable_recent Tool
# =============================================================================


class TestRemarkableRecent:
    """Test remarkable_recent tool."""

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_recent_default_limit(self, mock_get_rmapi):
        """Test getting recent documents with default limit."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_recent", {})
        data = json.loads(result.content[0].text)

        assert "count" in data
        assert "documents" in data
        assert "_hint" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_recent_custom_limit(self, mock_get_rmapi):
        """Test getting recent documents with custom limit."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_recent", {"limit": 5})
        data = json.loads(result.content[0].text)

        assert "count" in data
        assert "documents" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_recent_limit_clamped(self, mock_get_rmapi):
        """Test that limit is clamped to valid range."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        # Test with limit > 50
        result = await _call_tool("remarkable_recent", {"limit": 100})
        # Should not raise an error
        data = json.loads(result.content[0].text)
        assert "count" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_recent_error_handling(self, mock_get_rmapi):
        """Test error handling in recent."""
        mock_get_rmapi.side_effect = RuntimeError("Connection failed")

        result = await _call_tool("remarkable_recent", {})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "recent_failed"

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_recent_include_preview_does_not_crash(self, mock_get_rmapi):
        """Test that include_preview=True works without AttributeError on download result.

        This is a regression test for the bug where client.download() returns bytes
        but the code called raw_doc.content (treating it like a requests.Response).
        """
        import io

        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client

        # Create a PDF document mock
        doc = Mock()
        doc.VissibleName = "My PDF"
        doc.ID = "pdf-123"
        doc.Parent = ""
        doc.ModifiedClient = "2024-01-15T10:30:00Z"
        doc.is_folder = False
        doc.tags = []

        mock_client.get_meta_items.return_value = [doc]

        # download() returns bytes (not a requests.Response)
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            zf.writestr("pdf-123.content", '{"fileType": "pdf"}')
        mock_client.download.return_value = zip_buffer.getvalue()

        # Simulate get_file_type returning "pdf"
        with patch("remarkable_mcp.tools.get_file_type", return_value="pdf"):
            result = await _call_tool("remarkable_recent", {"include_preview": True})
        data = json.loads(result.content[0].text)

        # Should not crash with AttributeError; may return empty preview but no error
        assert "_error" not in data
        assert "documents" in data

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_recent_handles_null_and_mixed_modified_dates(self, mock_get_rmapi):
        """Regression test for #96: remarkable_recent must not crash when documents
        have a null modified date, nor when modified dates mix tz-aware (USB) and
        tz-naive (cloud/SSH) datetimes.

        Previously the sort key returned "" (str) for missing dates and a datetime
        otherwise, raising TypeError ('<' not supported between str and datetime).
        A tz-aware sentinel would still crash cloud/SSH (naive vs aware compare).
        """
        from datetime import datetime, timezone

        class FakeDoc:
            def __init__(self, doc_id, name, modified):
                self.ID = doc_id
                self.VissibleName = name
                self.Parent = ""
                self.is_folder = False
                self.tags = []
                self.ModifiedClient = modified

        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        # newest: tz-aware (USB style); middle: tz-naive (cloud style); oldest: None
        mock_client.get_meta_items.return_value = [
            FakeDoc("a", "Naive Middle", datetime(2024, 6, 1, 12, 0, 0)),
            FakeDoc("b", "Fresh Notebook", None),
            FakeDoc("c", "Aware Newest", datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)),
        ]

        result = await _call_tool("remarkable_recent", {})
        data = json.loads(result.content[0].text)

        assert "_error" not in data
        names = [d["name"] for d in data["documents"]]
        assert names == ["Aware Newest", "Naive Middle", "Fresh Notebook"]


# =============================================================================
# Test remarkable_search Tool
# =============================================================================


class TestRemarkableSearch:
    """Test remarkable_search tool."""

    @pytest.fixture(autouse=True)
    def _clear_root_path(self, monkeypatch):
        # Ensure tests are independent of any ambient REMARKABLE_ROOT_PATH
        monkeypatch.delenv("REMARKABLE_ROOT_PATH", raising=False)

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_search_awaits_remarkable_read(self, mock_get_rmapi):
        """Regression test: remarkable_search must await the async remarkable_read.

        Previously remarkable_search was a sync function calling the async
        remarkable_read without awaiting it, resulting in per-document errors:
            'the JSON object must be str, bytes or bytearray, not coroutine'
        because json.loads() was called on a coroutine object.
        """
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client

        doc = Mock()
        doc.VissibleName = "mcp notes"
        doc.ID = "doc-mcp-1"
        doc.Parent = ""
        doc.ModifiedClient = "2024-01-15T10:30:00Z"
        doc.is_folder = False
        doc.is_cloud_archived = False
        doc.tags = []

        mock_client.get_meta_items.return_value = [doc]

        # Minimal zip so remarkable_read can succeed end-to-end
        import io

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            zf.writestr("doc-mcp-1.content", '{"fileType": "notebook"}')
        mock_client.download.return_value = zip_buffer.getvalue()

        result = await _call_tool("remarkable_search", {"query": "mcp", "limit": 2})
        data = json.loads(result.content[0].text)

        # Top-level call must succeed (not surface a coroutine TypeError)
        assert "_error" not in data, f"Unexpected top-level error: {data.get('_error')}"
        assert "documents" in data
        assert data["count"] >= 1

        # No per-document result should contain the coroutine error
        for doc_result in data["documents"]:
            err = doc_result.get("error", "")
            assert "coroutine" not in err, f"Per-document coroutine error leaked through: {err}"

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_search_no_documents_found(self, mock_get_rmapi):
        """Test search returns clean error when no documents match."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_search", {"query": "nonexistent-xyz"})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "no_documents_found"


# =============================================================================
# Test remarkable_read Tool
# =============================================================================


class TestRemarkableRead:
    """Test remarkable_read tool."""

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_read_document_not_found(self, mock_get_rmapi):
        """Test reading a non-existent document."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_read", {"document": "NonExistent"})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "document_not_found"
        assert "suggestion" in data["_error"]

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_read_error_handling(self, mock_get_rmapi):
        """Test error handling in read."""
        mock_get_rmapi.side_effect = RuntimeError("Connection failed")

        result = await _call_tool("remarkable_read", {"document": "Test"})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "read_failed"

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_read_provides_suggestions(self, mock_get_rmapi, mock_document):
        """Test that read provides 'did you mean' suggestions."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = [mock_document]

        # Search for something similar but not exact
        result = await _call_tool("remarkable_read", {"document": "Test Doc"})
        data = json.loads(result.content[0].text)

        # Should get a not found error with suggestions
        assert "_error" in data
        assert data["_error"]["type"] == "document_not_found"

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_read_notebook_empty_content_ocr_retry(self, mock_get_rmapi):
        """Test that remarkable_read correctly awaits the OCR auto-retry for empty notebooks.

        This is a regression test for the bug where the recursive call to
        remarkable_read() was missing 'await', causing a coroutine object to be
        passed to json.loads() with the error:
        'the JSON object must be str, bytes or bytearray, not coroutine'
        """
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client

        # Create a notebook document mock
        doc = Mock()
        doc.VissibleName = "Quick sheets"
        doc.ID = "notebook-123"
        doc.Parent = ""
        doc.ModifiedClient = "2024-01-15T10:30:00Z"
        doc.is_folder = False
        doc.tags = []

        mock_client.get_meta_items.return_value = [doc]

        # Create a minimal zip with no typed text (simulates a handwritten notebook)
        import io

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w") as zf:
            # Add empty content file (no text field) to simulate notebook
            zf.writestr("notebook-123.content", '{"fileType": "notebook"}')
        zip_bytes = zip_buffer.getvalue()

        mock_client.download.return_value = zip_bytes

        # This should NOT raise "the JSON object must be str, bytes or bytearray, not coroutine"
        # Previously failed because remarkable_read() was called without 'await'
        with patch("remarkable_mcp.tools.get_file_type", return_value="notebook"):
            result = await _call_tool("remarkable_read", {"document": "Quick sheets"})
        data = json.loads(result.content[0].text)

        # Should return a valid response (not a coroutine error)
        assert (
            "_error" not in data
            or data["_error"]["type"] != "read_failed"
            or ("coroutine" not in data["_error"].get("message", ""))
        ), f"Got coroutine error: {data}"
        assert data["_ocr_auto_enabled"] is True

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.extract_text_from_document_zip")
    @patch("remarkable_mcp.tools.get_file_type")
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_read_legacy_highlights_shown_alongside_annotated_pages(
        self, mock_get_rmapi, mock_get_file_type, mock_extract
    ):
        """Legacy-JSON highlights must still be listed when annotated_pages exists.

        Regression test: highlights without page attribution (older-firmware
        .highlights JSON) were suppressed whenever the per-page annotated_pages
        index was non-empty (e.g. a page with pen strokes but no GlyphRange).
        """
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client

        doc = Mock()
        doc.VissibleName = "Annotated PDF"
        doc.ID = "pdf-123"
        doc.Parent = ""
        doc.ModifiedClient = "2024-01-15T10:30:00Z"
        doc.is_folder = False
        doc.tags = []
        mock_client.get_meta_items.return_value = [doc]
        mock_client.download.return_value = b"zip-bytes-unused-by-mocked-extraction"

        mock_get_file_type.return_value = "pdf"
        mock_extract.return_value = {
            "typed_text": [],
            "highlights": ["A legacy highlighted sentence."],
            "handwritten_text": None,
            "pages": 3,
            "page_ids": [],
            "annotated_pages": [
                {"page": 2, "page_id": "p2", "has_handwriting": True, "highlights": []}
            ],
            "ocr_backend": None,
            "tags": [],
        }

        result = await _call_tool(
            "remarkable_read", {"document": "Annotated PDF", "content_type": "annotations"}
        )
        data = json.loads(result.content[0].text)

        assert "_error" not in data, f"Unexpected error: {data}"
        assert "Page 2: handwritten notes" in data["content"]
        assert "A legacy highlighted sentence." in data["content"]

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.extract_text_from_document_zip")
    @patch("remarkable_mcp.tools.get_file_type")
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_read_annotations_lists_page_highlights(
        self, mock_get_rmapi, mock_get_file_type, mock_extract
    ):
        """Annotation-only reads expose highlighted text under its real page."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client

        doc = Mock()
        doc.VissibleName = "Annotated PDF"
        doc.ID = "pdf-123"
        doc.Parent = ""
        doc.ModifiedClient = "2024-01-15T10:30:00Z"
        doc.is_folder = False
        doc.tags = []
        mock_client.get_meta_items.return_value = [doc]
        mock_client.download.return_value = b"zip-bytes-unused-by-mocked-extraction"

        mock_get_file_type.return_value = "pdf"
        mock_extract.return_value = {
            "typed_text": [],
            "highlights": ["Selected passage"],
            "handwritten_text": None,
            "pages": 4,
            "page_ids": ["p1", "p2", "p3", "p4"],
            "annotated_pages": [
                {
                    "page": 3,
                    "page_id": "p3",
                    "has_handwriting": True,
                    "highlights": ["Selected passage"],
                }
            ],
            "ocr_backend": None,
            "tags": [],
        }

        result = await _call_tool(
            "remarkable_read", {"document": "Annotated PDF", "content_type": "annotations"}
        )
        data = json.loads(result.content[0].text)

        assert "_error" not in data
        assert "Page 3: handwritten notes, 1 highlight" in data["content"]
        assert "Selected passage" in data["content"]


# =============================================================================
# Test remarkable_image Tool
# =============================================================================


class TestRemarkableImage:
    """Test remarkable_image tool."""

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_document_not_found(self, mock_get_rmapi):
        """Test getting image from non-existent document."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_image", {"document": "NonExistent"})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "document_not_found"
        assert "suggestion" in data["_error"]

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_error_handling(self, mock_get_rmapi):
        """Test error handling in image tool."""
        mock_get_rmapi.side_effect = RuntimeError("Connection failed")

        result = await _call_tool("remarkable_image", {"document": "Test"})
        data = json.loads(result.content[0].text)

        assert "_error" in data
        assert data["_error"]["type"] == "image_failed"

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_provides_suggestions(self, mock_get_rmapi, mock_document):
        """Test that image tool provides 'did you mean' suggestions."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = [mock_document]

        # Search for something similar but not exact
        result = await _call_tool("remarkable_image", {"document": "Test Doc"})
        data = json.loads(result.content[0].text)

        # Should get a not found error with suggestions
        assert "_error" in data
        assert data["_error"]["type"] == "document_not_found"

    @pytest.mark.asyncio
    async def test_image_compatibility_parameter_in_schema(self):
        """Test that remarkable_image tool has the compatibility parameter in its schema."""
        tools = await _list_tools()
        image_tool = next(t for t in tools if t.name == "remarkable_image")

        # Check that compatibility parameter exists in the input schema
        assert "compatibility" in image_tool.input_schema.get("properties", {})
        compat_schema = image_tool.input_schema["properties"]["compatibility"]
        assert compat_schema.get("type") == "boolean"
        assert compat_schema.get("default") is False

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_response_formats_work_without_cairo(self, mock_get_rmapi, mock_document):
        """Cairo-free rendering preserves embedded and compatibility responses."""
        from mcp.types import EmbeddedResource

        from remarkable_mcp import notebooks

        document_zip = _make_notebook_zip(notebooks.page_rm_bytes("Portable rendering"))
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = document_zip

        with _cairo_unavailable():
            embedded = await _call_tool(
                "remarkable_image",
                {"document": "Test Document"},
            )
            compatible = await _call_tool(
                "remarkable_image",
                {"document": "Test Document", "compatibility": True},
            )

        assert any(isinstance(content, EmbeddedResource) for content in embedded.content)
        compatible_data = json.loads(compatible.content[0].text)
        assert compatible_data["mime_type"] == "image/png"
        assert compatible_data["image_base64"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("backend", "expected_backend"),
        [("google", "google"), ("tesseract", "tesseract")],
    )
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_ocr_uses_configured_backend(
        self,
        mock_get_rmapi,
        mock_document,
        monkeypatch,
        backend,
        expected_backend,
    ):
        """Image OCR uses only the selected provider."""
        from remarkable_mcp import notebooks

        document_zip = _make_notebook_zip(notebooks.page_rm_bytes("OCR source"))
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = document_zip
        monkeypatch.setenv("REMARKABLE_OCR_BACKEND", backend)

        with (
            patch(
                "remarkable_mcp.tools._ocr_png_google_vision",
                return_value="google text",
            ) as google_ocr,
            patch(
                "remarkable_mcp.tools._ocr_png_tesseract",
                return_value="tesseract text",
            ) as tesseract_ocr,
        ):
            result = await _call_tool(
                "remarkable_image",
                {
                    "document": "Test Document",
                    "include_ocr": True,
                    "compatibility": True,
                },
            )

        data = json.loads(result.content[0].text)
        assert data["ocr_backend"] == expected_backend
        assert data["ocr_text"] == f"{expected_backend} text"
        if backend == "google":
            google_ocr.assert_called_once()
            tesseract_ocr.assert_not_called()
        else:
            google_ocr.assert_not_called()
            tesseract_ocr.assert_called_once()

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_google_ocr_failure_falls_back_to_tesseract(
        self,
        mock_get_rmapi,
        mock_document,
        monkeypatch,
    ):
        """Explicit Google OCR remains usable when Google is unavailable."""
        from remarkable_mcp import notebooks

        document_zip = _make_notebook_zip(notebooks.page_rm_bytes("OCR source"))
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = document_zip
        monkeypatch.setenv("REMARKABLE_OCR_BACKEND", "google")

        with (
            patch(
                "remarkable_mcp.tools._ocr_png_google_vision",
                return_value=None,
            ) as google_ocr,
            patch(
                "remarkable_mcp.tools._ocr_png_tesseract",
                return_value="tesseract fallback",
            ) as tesseract_ocr,
        ):
            result = await _call_tool(
                "remarkable_image",
                {
                    "document": "Test Document",
                    "include_ocr": True,
                    "compatibility": True,
                },
            )

        data = json.loads(result.content[0].text)
        assert data["ocr_backend"] == "tesseract"
        assert data["ocr_text"] == "tesseract fallback"
        google_ocr.assert_called_once()
        tesseract_ocr.assert_called_once()


# =============================================================================
# Test Merged Rendering
# =============================================================================


class TestMergedRendering:
    """Test render_merged parameter for remarkable_image."""

    @pytest.mark.asyncio
    async def test_render_merged_parameter_in_schema(self):
        """Test that remarkable_image tool has the render_merged parameter in its schema."""
        tools = await _list_tools()
        image_tool = next(t for t in tools if t.name == "remarkable_image")

        # Check that render_merged parameter exists in the input schema
        assert "render_merged" in image_tool.input_schema.get("properties", {})
        merged_schema = image_tool.input_schema["properties"]["render_merged"]
        assert merged_schema.get("default") is None
        assert {"type": "boolean"} in merged_schema.get("anyOf", [])
        assert {"type": "null"} in merged_schema.get("anyOf", [])

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    @patch("remarkable_mcp.tools.render_merged_page_from_document_zip")
    @patch("remarkable_mcp.tools.get_document_page_count")
    async def test_render_merged_fallback_no_pdf(
        self,
        mock_page_count,
        mock_render_merged,
        mock_get_rmapi,
        mock_document,
    ):
        """Test render_merged falls back when document has no PDF underlay."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = b"fake zip"
        mock_page_count.return_value = 3
        # Simulate merged function returning annotation-only with a note (no PDF)
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 50
        mock_render_merged.return_value = (
            fake_png,
            "No PDF underlay found; returned annotation-only render.",
        )

        with patch("tempfile.NamedTemporaryFile") as mock_tmpfile:
            mock_tmp = Mock()
            mock_tmp.__enter__ = Mock(return_value=mock_tmp)
            mock_tmp.__exit__ = Mock(return_value=False)
            mock_tmp.name = "/tmp/test.zip"
            mock_tmpfile.return_value = mock_tmp
            with patch("pathlib.Path.unlink"):
                result = await _call_tool(
                    "remarkable_image",
                    {
                        "document": "Test Document",
                        "render_merged": True,
                        "compatibility": True,
                    },
                )

        data = json.loads(result.content[0].text)
        # Should fall back to annotation-only since no PDF underlay
        assert data.get("merged") is False

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_render_merged_svg_ignored(self, mock_get_rmapi, mock_document):
        """Test that SVG format ignores render_merged gracefully."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = b"fake zip"

        with (
            patch("tempfile.NamedTemporaryFile") as mock_tmpfile,
            patch("remarkable_mcp.tools.get_document_page_count", return_value=2),
            patch(
                "remarkable_mcp.tools.render_page_from_document_zip_svg",
                return_value='<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            ),
        ):
            mock_tmp = Mock()
            mock_tmp.__enter__ = Mock(return_value=mock_tmp)
            mock_tmp.__exit__ = Mock(return_value=False)
            mock_tmp.name = "/tmp/test.zip"
            mock_tmpfile.return_value = mock_tmp
            with patch("pathlib.Path.unlink"):
                result = await _call_tool(
                    "remarkable_image",
                    {
                        "document": "Test Document",
                        "output_format": "svg",
                        "render_merged": True,
                        "compatibility": True,
                    },
                )

        data = json.loads(result.content[0].text)
        # SVG should return successfully but merged=False
        assert data.get("merged") is False
        assert "render_merged is only supported with PNG" in data.get("_hint", "")

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    @patch("remarkable_mcp.tools.render_merged_page_from_document_zip")
    @patch("remarkable_mcp.tools.get_document_page_count")
    async def test_render_merged_success_path(
        self,
        mock_page_count,
        mock_render_merged,
        mock_get_rmapi,
        mock_document,
    ):
        """Test render_merged success path: returns merged PNG with .merged.png URI."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = b"fake zip"
        mock_page_count.return_value = 5
        # Simulate successful merged render (no fallback note)
        composited_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
        mock_render_merged.return_value = (composited_png, None)

        with patch("tempfile.NamedTemporaryFile") as mock_tmpfile:
            mock_tmp = Mock()
            mock_tmp.__enter__ = Mock(return_value=mock_tmp)
            mock_tmp.__exit__ = Mock(return_value=False)
            mock_tmp.name = "/tmp/test.zip"
            mock_tmpfile.return_value = mock_tmp
            with patch("pathlib.Path.unlink"):
                result = await _call_tool(
                    "remarkable_image",
                    {
                        "document": "Test Document",
                        "render_merged": True,
                        "compatibility": True,
                    },
                )

        data = json.loads(result.content[0].text)
        assert data.get("merged") is True
        assert data.get("resource_uri", "").endswith(".merged.png")
        hint = data.get("_hint", "")
        assert "PDF" in hint and "annotation" in hint.lower()
        # The merged renderer should have been called once for this page
        assert mock_render_merged.called


def _make_synthetic_pdf(pages: int = 2) -> bytes:
    """Build a small multi-page PDF in memory for fallback tests."""
    import pymupdf

    doc = pymupdf.open()
    for _ in range(pages):
        # reMarkable-ish portrait page dimensions in points
        doc.new_page(width=445, height=594)
    data = doc.tobytes()
    doc.close()
    return data


def _make_notebook_zip(rm_bytes: bytes, pdf_bytes: bytes | None = None) -> bytes:
    """Build a one-page native notebook archive, optionally with a PDF underlay."""
    import io

    output = io.BytesIO()
    page_entry = {"id": "page-1"}
    if pdf_bytes is not None:
        page_entry["redir"] = {"value": 0}
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("doc.content", json.dumps({"cPages": {"pages": [page_entry]}}))
        archive.writestr("page-1.rm", rm_bytes)
        if pdf_bytes is not None:
            archive.writestr("doc.pdf", pdf_bytes)
    return output.getvalue()


@contextmanager
def _cairo_unavailable():
    """Fail any accidental Cairo import while allowing all other imports."""
    import builtins

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.split(".", 1)[0].lower() in {"cairo", "cairocffi", "cairosvg"}:
            raise ImportError(f"{name} intentionally unavailable")
        return original_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=guarded_import):
        yield


class TestCairoFreeRasterization:
    """SVG-to-PNG paths must work with no Cairo installation."""

    def test_svg_stream_preserves_dimensions_background_and_alpha(self):
        import io

        from PIL import Image

        from remarkable_mcp.extract import _svg_string_to_png

        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80" '
            'viewBox="0 0 120 80"><rect x="30" y="20" width="60" height="40" '
            'fill="#D02030"/></svg>'
        )
        with _cairo_unavailable():
            opaque = _svg_string_to_png(svg, 360, 240, "#FBFBFB")
            transparent = _svg_string_to_png(svg, 180, 120, None)

        assert opaque is not None and opaque.startswith(b"\x89PNG\r\n\x1a\n")
        opaque_image = Image.open(io.BytesIO(opaque))
        assert opaque_image.size == (360, 240)
        assert opaque_image.mode == "RGB"
        assert opaque_image.getpixel((0, 0)) == (251, 251, 251)
        red, green, blue = opaque_image.getpixel((180, 120))
        assert red > 150 and green < 100 and blue < 100

        assert transparent is not None and transparent.startswith(b"\x89PNG\r\n\x1a\n")
        transparent_image = Image.open(io.BytesIO(transparent))
        assert transparent_image.size == (180, 120)
        assert transparent_image.mode == "RGBA"
        assert transparent_image.getpixel((0, 0))[3] == 0

    def test_native_notebook_page_rasterizes_without_cairo(self, tmp_path):
        import io

        from PIL import Image

        from remarkable_mcp import notebooks
        from remarkable_mcp.extract import (
            CONTENT_MARGIN,
            render_page_from_document_zip,
            render_page_from_document_zip_svg,
        )

        archive_path = tmp_path / "notebook.zip"
        archive_path.write_bytes(_make_notebook_zip(notebooks.page_rm_bytes("Notebook page")))

        with _cairo_unavailable():
            svg = render_page_from_document_zip_svg(archive_path, page=1)
            png = render_page_from_document_zip(
                archive_path,
                page=1,
                background_color="#FFFFFF",
            )

        assert svg is not None
        assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")
        image = Image.open(io.BytesIO(png))
        viewbox = svg.split('viewBox="', 1)[1].split('"', 1)[0].split()
        expected_size = (
            int(float(viewbox[2])) + 2 * CONTENT_MARGIN,
            int(float(viewbox[3])) + 2 * CONTENT_MARGIN,
        )
        assert image.size == expected_size
        assert image.mode == "RGB"
        assert sum(image.convert("L").histogram()[:128]) > 0

    def test_annotated_pdf_overlay_rasterizes_without_cairo(self, tmp_path):
        import io

        from PIL import Image, ImageChops

        from remarkable_mcp import notebooks
        from remarkable_mcp.extract import (
            _render_pdf_page_to_png,
            render_merged_page_from_document_zip,
        )

        pdf = _make_synthetic_pdf(1)
        archive_path = tmp_path / "annotated.zip"
        archive_path.write_bytes(
            _make_notebook_zip(
                notebooks.page_rm_bytes("Overlay"),
                pdf_bytes=pdf,
            )
        )

        with _cairo_unavailable():
            png, note = render_merged_page_from_document_zip(archive_path, page=1)
            bare_pdf_png = _render_pdf_page_to_png(pdf, 0, 890, 1188)

        assert note is None
        assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")
        image = Image.open(io.BytesIO(png))
        assert image.size == (890, 1188)
        assert image.mode == "RGB"
        assert bare_pdf_png is not None
        bare_pdf_image = Image.open(io.BytesIO(bare_pdf_png)).convert("RGB")
        assert ImageChops.difference(image, bare_pdf_image).getbbox() is not None


class TestRenderTabletPdfFallback:
    """Tests for the portable tablet-PDF render fallback (issue #95/#102/#94)."""

    def test_render_tablet_pdf_page_to_png_returns_png(self):
        """A valid PDF page rasterizes to PNG bytes."""
        from remarkable_mcp.extract import render_tablet_pdf_page_to_png

        pdf = _make_synthetic_pdf(2)
        png = render_tablet_pdf_page_to_png(pdf, page=1)
        assert png is not None
        assert png.startswith(b"\x89PNG\r\n\x1a\n")

    def test_render_tablet_pdf_page_out_of_range(self):
        """Out-of-range page returns None rather than raising."""
        from remarkable_mcp.extract import render_tablet_pdf_page_to_png

        pdf = _make_synthetic_pdf(1)
        assert render_tablet_pdf_page_to_png(pdf, page=5) is None
        assert render_tablet_pdf_page_to_png(pdf, page=0) is None

    def test_render_tablet_pdf_invalid_bytes(self):
        """Invalid PDF bytes return None rather than raising."""
        from remarkable_mcp.extract import render_tablet_pdf_page_to_png

        assert render_tablet_pdf_page_to_png(b"not a pdf", page=1) is None

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.download_raw_file")
    @patch("remarkable_mcp.tools.render_page_from_document_zip")
    @patch("remarkable_mcp.tools.get_document_page_count")
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_falls_back_to_tablet_pdf(
        self,
        mock_get_rmapi,
        mock_page_count,
        mock_render,
        mock_download_raw,
        mock_document,
    ):
        """When local stroke render returns None, fall back to the tablet PDF."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = b"fake zip"
        mock_page_count.return_value = 2
        # Local stroke renderer fails (for example, an empty page).
        mock_render.return_value = None
        # Tablet exposes a natively-rendered PDF
        mock_download_raw.return_value = _make_synthetic_pdf(2)

        with patch("tempfile.NamedTemporaryFile") as mock_tmpfile:
            mock_tmp = Mock()
            mock_tmp.__enter__ = Mock(return_value=mock_tmp)
            mock_tmp.__exit__ = Mock(return_value=False)
            mock_tmp.name = "/tmp/test.zip"
            mock_tmpfile.return_value = mock_tmp
            with patch("pathlib.Path.unlink"):
                result = await _call_tool(
                    "remarkable_image",
                    {"document": "Test Document", "page": 2, "compatibility": True},
                )

        data = json.loads(result.content[0].text)
        assert "_error" not in data
        assert data.get("render_source") == "tablet_pdf"
        assert data.get("image_base64")
        assert "native PDF export" in data.get("_hint", "")
        mock_download_raw.assert_called_once()

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.render_page_full_page_from_document_zip")
    @patch("remarkable_mcp.tools.download_raw_file")
    @patch("remarkable_mcp.tools.render_page_from_document_zip")
    @patch("remarkable_mcp.tools.get_document_page_count")
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_render_failed_when_no_fallback(
        self,
        mock_get_rmapi,
        mock_page_count,
        mock_render,
        mock_download_raw,
        mock_full,
        mock_document,
    ):
        """With no local render, no tablet PDF, and no blank-page render, report render_failed."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = b"fake zip"
        mock_page_count.return_value = 1
        mock_render.return_value = None
        mock_download_raw.return_value = None  # cloud: no native export
        mock_full.return_value = None  # full-page blank render also unavailable

        with patch("tempfile.NamedTemporaryFile") as mock_tmpfile:
            mock_tmp = Mock()
            mock_tmp.__enter__ = Mock(return_value=mock_tmp)
            mock_tmp.__exit__ = Mock(return_value=False)
            mock_tmp.name = "/tmp/test.zip"
            mock_tmpfile.return_value = mock_tmp
            with patch("pathlib.Path.unlink"):
                result = await _call_tool(
                    "remarkable_image",
                    {"document": "Test Document", "page": 1, "compatibility": True},
                )

        data = json.loads(result.content[0].text)
        assert data["_error"]["type"] == "render_failed"
        # The misleading "v5 / rmc" message is gone; guidance is actionable
        suggestion = data["_error"]["suggestion"].lower()
        assert "v5" not in suggestion
        assert "pymupdf" in suggestion

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.render_page_full_page_from_document_zip")
    @patch("remarkable_mcp.tools.download_raw_file")
    @patch("remarkable_mcp.tools.render_page_from_document_zip")
    @patch("remarkable_mcp.tools.get_document_page_count")
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_image_falls_back_to_blank_full_page(
        self,
        mock_get_rmapi,
        mock_page_count,
        mock_render,
        mock_download_raw,
        mock_full,
        mock_document,
    ):
        """A strokeless notebook page renders as a blank page (matches the canvas).

        When the stroke renderer returns None and there is no PDF underlay (a
        notebook), remarkable_image falls back to the full-page renderer used by
        remarkable_canvas so a blank/freshly-created page yields a blank image
        instead of render_failed.
        """
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_document.is_folder = False
        mock_client.get_meta_items.return_value = [mock_document]
        mock_client.download.return_value = b"fake zip"
        mock_page_count.return_value = 1
        mock_render.return_value = None  # no strokes -> stroke renderer None
        mock_download_raw.return_value = None  # notebook -> no PDF underlay
        mock_full.return_value = (b"\x89PNG-blank-page", (1404.0, 1872.0))

        with patch("tempfile.NamedTemporaryFile") as mock_tmpfile:
            mock_tmp = Mock()
            mock_tmp.__enter__ = Mock(return_value=mock_tmp)
            mock_tmp.__exit__ = Mock(return_value=False)
            mock_tmp.name = "/tmp/test.zip"
            mock_tmpfile.return_value = mock_tmp
            with patch("pathlib.Path.unlink"):
                result = await _call_tool(
                    "remarkable_image",
                    {"document": "Test Document", "page": 1, "compatibility": True},
                )

        data = json.loads(result.content[0].text)
        assert "_error" not in data
        assert data.get("image_base64")
        mock_full.assert_called_once()


# =============================================================================
# Test Registration
# =============================================================================


class TestRegistration:
    """Test registration functionality."""

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_register_and_get_token(self, mock_request, mock_sleep, monkeypatch, tmp_path):
        """Test registration process."""
        monkeypatch.setenv("HOME", str(tmp_path))

        # Mock successful API response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.text = "test_device_token_12345"
        mock_request.return_value = mock_response

        token = register_and_get_token("test_code")

        # Should return JSON with devicetoken
        import json

        token_data = json.loads(token)
        assert token_data["devicetoken"] == "test_device_token_12345"
        assert "usertoken" in token_data
        assert (tmp_path / ".rmapi").read_text() == token

        # Verify API was called
        mock_request.assert_called_once()
        call_args = mock_request.call_args
        assert "webapp-prod.cloud.remarkable.engineering" in call_args[0][1]

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_register_invalid_code(self, mock_request, mock_sleep):
        """Test registration with invalid/expired code."""
        # Mock 400 response (invalid code)
        mock_response = Mock()
        mock_response.status_code = 400
        mock_response.text = ""
        mock_request.return_value = mock_response

        with pytest.raises(RuntimeError, match="Registration failed"):
            register_and_get_token("invalid_code")


# =============================================================================
# End-to-End Tests
# =============================================================================


class TestE2E:
    """End-to-end tests for MCP server."""

    def test_server_can_initialize(self):
        """Test that server can be initialized."""
        assert mcp is not None
        assert mcp.name == "remarkable"

    @pytest.mark.asyncio
    async def test_server_lists_all_tools(self):
        """Test that server can list all tools (e2e)."""
        tools = await _list_tools()

        assert len(tools) == 15

        # Check each tool has required properties and starts with remarkable_
        for tool in tools:
            assert hasattr(tool, "name")
            assert hasattr(tool, "description")
            assert tool.name.startswith("remarkable_")

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_e2e_call_tool_flow(self, mock_get_rmapi):
        """Test end-to-end flow of calling a tool."""
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        # Call status tool
        result = await _call_tool("remarkable_status", {})

        # Verify we get valid JSON back
        data = json.loads(result.content[0].text)
        assert "authenticated" in data
        assert "_hint" in data

    @pytest.mark.asyncio
    async def test_tool_parameters_schema(self):
        """Test that tool parameters have proper schemas."""
        tools = await _list_tools()

        # Check specific tools exist
        browse_tool = next(t for t in tools if t.name == "remarkable_browse")
        assert browse_tool is not None

        read_tool = next(t for t in tools if t.name == "remarkable_read")
        assert read_tool is not None

        recent_tool = next(t for t in tools if t.name == "remarkable_recent")
        assert recent_tool is not None

        status_tool = next(t for t in tools if t.name == "remarkable_status")
        assert status_tool is not None

    @pytest.mark.asyncio
    async def test_all_tools_return_json_with_hint(self):
        """Test that all tools return JSON with _hint field."""
        with patch("remarkable_mcp.tools.get_rmapi") as mock_get_rmapi:
            mock_client = Mock()
            mock_get_rmapi.return_value = mock_client
            mock_client.get_meta_items.return_value = []

            # Test status
            result = await _call_tool("remarkable_status", {})
            data = json.loads(result.content[0].text)
            assert "_hint" in data

            # Test browse
            result = await _call_tool("remarkable_browse", {"path": "/"})
            data = json.loads(result.content[0].text)
            assert "_hint" in data or "_error" in data

            # Test recent
            result = await _call_tool("remarkable_recent", {})
            data = json.loads(result.content[0].text)
            assert "_hint" in data or "_error" in data


# =============================================================================
# Test Response Consistency
# =============================================================================


class TestResponseConsistency:
    """Test that responses follow consistent patterns."""

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_all_errors_have_required_fields(self, mock_get_rmapi):
        """Test that all error responses have required fields."""
        mock_get_rmapi.side_effect = RuntimeError("Test error")

        tools_to_test = [
            ("remarkable_status", {}),
            ("remarkable_browse", {"path": "/"}),
            ("remarkable_recent", {}),
            ("remarkable_read", {"document": "test"}),
        ]

        for tool_name, args in tools_to_test:
            result = await _call_tool(tool_name, args)
            data = json.loads(result.content[0].text)

            # Either success with _hint or error with _error
            has_hint = "_hint" in data
            has_error = "_error" in data

            assert has_hint or has_error, f"Tool {tool_name} response missing _hint or _error"

            if has_error:
                assert "type" in data["_error"], f"Error in {tool_name} missing type"
                assert "message" in data["_error"], f"Error in {tool_name} missing message"
                assert "suggestion" in data["_error"], f"Error in {tool_name} missing suggestion"


# =============================================================================
# Test Capability Checking
# =============================================================================


class TestCapabilityChecking:
    """Test capability checking utilities."""

    def test_get_client_capabilities_without_context(self):
        """Test get_client_capabilities returns None without valid context."""
        from remarkable_mcp.capabilities import get_client_capabilities

        mock_ctx = Mock()
        mock_ctx.client_capabilities = None

        result = get_client_capabilities(mock_ctx)
        assert result is None

    def test_get_client_capabilities_without_client_params(self):
        """Test get_client_capabilities returns None without client_params."""
        from remarkable_mcp.capabilities import get_client_capabilities

        mock_ctx = Mock()
        mock_ctx.client_capabilities = None

        result = get_client_capabilities(mock_ctx)
        assert result is None

    def test_get_client_capabilities_with_valid_context(self):
        """Test get_client_capabilities returns capabilities when available."""
        from mcp.types import ClientCapabilities, ElicitationCapability

        from remarkable_mcp.capabilities import get_client_capabilities

        mock_caps = ClientCapabilities(elicitation=ElicitationCapability())

        mock_ctx = Mock()
        mock_ctx.client_capabilities = mock_caps

        result = get_client_capabilities(mock_ctx)
        assert result is not None
        assert result.elicitation is not None

    def test_client_supports_elicitation(self):
        """Test client_supports_elicitation."""
        from mcp.types import ClientCapabilities, ElicitationCapability

        from remarkable_mcp.capabilities import client_supports_elicitation

        # Test with elicitation enabled
        mock_caps = ClientCapabilities(elicitation=ElicitationCapability())

        mock_ctx = Mock()
        mock_ctx.client_capabilities = mock_caps

        assert client_supports_elicitation(mock_ctx) is True

        # Test with elicitation disabled
        mock_caps = ClientCapabilities(elicitation=None)
        mock_ctx.client_capabilities = mock_caps

        assert client_supports_elicitation(mock_ctx) is False

    def test_client_supports_roots(self):
        """Test client_supports_roots."""
        from mcp.types import ClientCapabilities, RootsCapability

        from remarkable_mcp.capabilities import client_supports_roots

        # Test with roots enabled
        mock_caps = ClientCapabilities(roots=RootsCapability())

        mock_ctx = Mock()
        mock_ctx.client_capabilities = mock_caps

        assert client_supports_roots(mock_ctx) is True

        # Test with roots disabled
        mock_caps = ClientCapabilities(roots=None)
        mock_ctx.client_capabilities = mock_caps

        assert client_supports_roots(mock_ctx) is False

    def test_client_supports_experimental(self):
        """Test client_supports_experimental."""
        from mcp.types import ClientCapabilities

        from remarkable_mcp.capabilities import client_supports_experimental

        # Test with experimental feature present
        mock_caps = ClientCapabilities(experimental={"my_feature": {}})

        mock_ctx = Mock()
        mock_ctx.client_capabilities = mock_caps

        assert client_supports_experimental(mock_ctx, "my_feature") is True
        assert client_supports_experimental(mock_ctx, "other_feature") is False

        # Test with no experimental features
        mock_caps = ClientCapabilities(experimental=None)
        mock_ctx.client_capabilities = mock_caps

        assert client_supports_experimental(mock_ctx, "my_feature") is False

    def test_get_client_info(self):
        """Test get_client_info."""
        from remarkable_mcp.capabilities import get_client_info

        mock_ctx = Mock()
        mock_ctx.session = Mock()
        mock_ctx.session.client_params = Mock()
        mock_ctx.session.client_params.client_info = Mock()
        mock_ctx.session.client_params.client_info.name = "Test Client"
        mock_ctx.session.client_params.client_info.version = "1.0.0"
        mock_ctx.protocol_version = "2024-11-05"

        result = get_client_info(mock_ctx)
        assert result is not None
        assert result["name"] == "Test Client"
        assert result["version"] == "1.0.0"
        assert result["protocol_version"] == "2024-11-05"

    def test_get_client_info_without_client_info(self):
        """Test get_client_info when clientInfo is None."""
        from remarkable_mcp.capabilities import get_client_info

        mock_ctx = Mock()
        mock_ctx.session = Mock()
        mock_ctx.session.client_params = Mock()
        mock_ctx.session.client_params.client_info = None
        mock_ctx.protocol_version = "2024-11-05"

        result = get_client_info(mock_ctx)
        assert result is not None
        assert result["name"] is None
        assert result["version"] is None
        assert result["protocol_version"] == "2024-11-05"

    def test_get_protocol_version(self):
        """Test get_protocol_version."""
        from remarkable_mcp.capabilities import get_protocol_version

        mock_ctx = Mock()
        mock_ctx.protocol_version = "2024-11-05"

        result = get_protocol_version(mock_ctx)
        assert result == "2024-11-05"

    def test_get_protocol_version_without_context(self):
        """Test get_protocol_version returns None without valid context."""
        from remarkable_mcp.capabilities import get_protocol_version

        mock_ctx = Mock()
        mock_ctx.protocol_version = None

        result = get_protocol_version(mock_ctx)
        assert result is None

    def test_capability_imports_from_package(self):
        """Test that capability utilities can be imported from main package."""
        from remarkable_mcp import (
            client_supports_elicitation,
            client_supports_experimental,
            client_supports_roots,
            get_client_capabilities,
            get_client_info,
            get_protocol_version,
        )

        # Verify all functions are callable
        assert callable(get_client_capabilities)
        assert callable(client_supports_elicitation)
        assert callable(client_supports_roots)
        assert callable(client_supports_experimental)
        assert callable(get_client_info)
        assert callable(get_protocol_version)


# =============================================================================
# Test OCR Backend Configuration
# =============================================================================


class TestOCRBackendConfiguration:
    """Test OCR backend validation."""

    def test_get_ocr_backend_default(self, monkeypatch):
        """Test default OCR backend is auto."""
        from remarkable_mcp.extract import get_ocr_backend

        monkeypatch.delenv("REMARKABLE_OCR_BACKEND", raising=False)
        assert get_ocr_backend() == "auto"

    @pytest.mark.parametrize("backend", ["auto", "google", "tesseract"])
    def test_get_ocr_backend_accepts_supported_values(self, monkeypatch, backend):
        from remarkable_mcp.extract import get_ocr_backend

        monkeypatch.setenv("REMARKABLE_OCR_BACKEND", backend.upper())
        assert get_ocr_backend() == backend

    def test_get_ocr_backend_migrates_legacy_value(self, monkeypatch, caplog):
        from remarkable_mcp.extract import get_ocr_backend

        monkeypatch.setenv("REMARKABLE_OCR_BACKEND", "sampling")
        assert get_ocr_backend() == "auto"
        assert "has been removed" in caplog.text

    def test_get_ocr_backend_falls_back_for_unknown_value(self, monkeypatch, caplog):
        from remarkable_mcp.extract import get_ocr_backend

        monkeypatch.setenv("REMARKABLE_OCR_BACKEND", "unknown")
        assert get_ocr_backend() == "auto"
        assert "Unsupported REMARKABLE_OCR_BACKEND" in caplog.text

    @pytest.mark.parametrize("backend", ["auto", "google"])
    def test_google_handwriting_failure_falls_back_to_tesseract(
        self,
        monkeypatch,
        backend,
    ):
        from remarkable_mcp import extract

        monkeypatch.setenv("REMARKABLE_OCR_BACKEND", backend)
        if backend == "auto":
            monkeypatch.setenv("GOOGLE_VISION_API_KEY", "configured")

        with (
            patch.object(extract, "_ocr_google_vision", return_value=None) as google_ocr,
            patch.object(
                extract,
                "_ocr_tesseract",
                return_value=["tesseract fallback"],
            ) as tesseract_ocr,
        ):
            result, used_backend = extract.extract_handwriting_ocr([Path("page.rm")])

        assert result == ["tesseract fallback"]
        assert used_backend == "tesseract"
        google_ocr.assert_called_once()
        tesseract_ocr.assert_called_once()


# =============================================================================
# Test Tag Support
# =============================================================================


class TestTagSupport:
    """Test tag-related functionality."""

    @pytest.mark.asyncio
    async def test_document_has_tags_field(self):
        """Test that Document dataclass includes tags field."""
        from remarkable_mcp.sync import Document

        doc = Document(
            id="test-id",
            hash="test-hash",
            name="Test Doc",
            doc_type="DocumentType",
            tags=["work", "important"],
        )
        assert hasattr(doc, "tags")
        assert doc.tags == ["work", "important"]

    @pytest.mark.asyncio
    async def test_document_tags_default_empty(self):
        """Test that Document tags default to empty list."""
        from remarkable_mcp.sync import Document

        doc = Document(
            id="test-id",
            hash="test-hash",
            name="Test Doc",
            doc_type="DocumentType",
        )
        assert hasattr(doc, "tags")
        assert doc.tags == []

    @pytest.mark.asyncio
    async def test_browse_includes_tags(self):
        """Test that remarkable_browse includes tags in response."""
        mock_client = Mock()
        mock_doc = Mock()
        mock_doc.VissibleName = "Tagged Doc"
        mock_doc.ID = "doc-1"
        mock_doc.Parent = ""
        mock_doc.is_folder = False
        mock_doc.ModifiedClient = None
        mock_doc.tags = ["work", "project"]

        mock_client.get_meta_items.return_value = [mock_doc]

        with patch("remarkable_mcp.tools.get_rmapi", return_value=mock_client):
            with patch("remarkable_mcp.tools._is_cloud_archived", return_value=False):
                result = await _call_tool("remarkable_browse", {"path": "/"})
                data = json.loads(result.content[0].text)

                assert data["mode"] == "browse"
                assert len(data["documents"]) == 1
                assert data["documents"][0]["name"] == "Tagged Doc"
                assert "tags" in data["documents"][0]
                assert data["documents"][0]["tags"] == ["work", "project"]

    @pytest.mark.asyncio
    async def test_browse_filter_by_tags(self):
        """Test that remarkable_browse can filter documents by tags."""
        mock_client = Mock()

        mock_doc1 = Mock()
        mock_doc1.VissibleName = "Work Doc"
        mock_doc1.ID = "doc-1"
        mock_doc1.Parent = ""
        mock_doc1.is_folder = False
        mock_doc1.ModifiedClient = None
        mock_doc1.tags = ["work"]

        mock_doc2 = Mock()
        mock_doc2.VissibleName = "Personal Doc"
        mock_doc2.ID = "doc-2"
        mock_doc2.Parent = ""
        mock_doc2.is_folder = False
        mock_doc2.ModifiedClient = None
        mock_doc2.tags = ["personal"]

        mock_client.get_meta_items.return_value = [mock_doc1, mock_doc2]

        with patch("remarkable_mcp.tools.get_rmapi", return_value=mock_client):
            with patch("remarkable_mcp.tools._is_cloud_archived", return_value=False):
                result = await _call_tool("remarkable_browse", {"path": "/", "tags": ["work"]})
                data = json.loads(result.content[0].text)

                assert data["mode"] == "browse"
                assert len(data["documents"]) == 1
                assert data["documents"][0]["name"] == "Work Doc"
                assert "filter_tags" in data
                assert data["filter_tags"] == ["work"]

    @pytest.mark.asyncio
    async def test_browse_search_mode_includes_tags(self):
        """Test that remarkable_browse in search mode includes tags in results."""
        mock_client = Mock()
        mock_doc = Mock()
        mock_doc.VissibleName = "Meeting Notes"
        mock_doc.ID = "doc-1"
        mock_doc.Parent = ""
        mock_doc.is_folder = False
        mock_doc.ModifiedClient = None
        mock_doc.tags = ["meeting", "important"]

        mock_client.get_meta_items.return_value = [mock_doc]

        with patch("remarkable_mcp.tools.get_rmapi", return_value=mock_client):
            with patch("remarkable_mcp.tools._is_cloud_archived", return_value=False):
                result = await _call_tool("remarkable_browse", {"query": "meeting"})
                data = json.loads(result.content[0].text)

                assert data["mode"] == "search"
                assert len(data["results"]) == 1
                assert "tags" in data["results"][0]
                assert data["results"][0]["tags"] == ["meeting", "important"]

    @pytest.mark.asyncio
    async def test_browse_search_mode_filter_by_tags(self):
        """Test that remarkable_browse in search mode can filter by tags."""
        mock_client = Mock()

        mock_doc1 = Mock()
        mock_doc1.VissibleName = "Work Meeting"
        mock_doc1.ID = "doc-1"
        mock_doc1.Parent = ""
        mock_doc1.is_folder = False
        mock_doc1.ModifiedClient = None
        mock_doc1.tags = ["work", "meeting"]

        mock_doc2 = Mock()
        mock_doc2.VissibleName = "Personal Meeting"
        mock_doc2.ID = "doc-2"
        mock_doc2.Parent = ""
        mock_doc2.is_folder = False
        mock_doc2.ModifiedClient = None
        mock_doc2.tags = ["personal", "meeting"]

        mock_client.get_meta_items.return_value = [mock_doc1, mock_doc2]

        with patch("remarkable_mcp.tools.get_rmapi", return_value=mock_client):
            with patch("remarkable_mcp.tools._is_cloud_archived", return_value=False):
                result = await _call_tool(
                    "remarkable_browse", {"query": "meeting", "tags": ["work"]}
                )
                data = json.loads(result.content[0].text)

                assert data["mode"] == "search"
                assert len(data["results"]) == 1
                assert data["results"][0]["name"] == "Work Meeting"
                assert "filter_tags" in data
                assert data["filter_tags"] == ["work"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# =============================================================================
# Regression tests for fixed bugs
# =============================================================================


class TestIsCloudArchivedFix:
    """Regression tests for issue #65 — synced=false docs must not be hidden."""

    def test_synced_false_is_not_cloud_archived(self):
        """Documents with synced=false should be visible (not archived).

        The synced field means 'local changes pushed to cloud', NOT 'document
        is present on the device'. Chrome extension docs arrive with synced=false.
        """
        from remarkable_mcp.ssh import Document

        doc = Document(
            id="d1",
            hash="d1",
            name="Chrome Article",
            doc_type="DocumentType",
            parent="",
            synced=False,
        )
        assert doc.is_cloud_archived is False

    def test_trashed_doc_is_cloud_archived(self):
        """Documents in trash should still be hidden."""
        from remarkable_mcp.ssh import Document

        doc = Document(
            id="d2",
            hash="d2",
            name="Trashed",
            doc_type="DocumentType",
            parent="trash",
            synced=True,
        )
        assert doc.is_cloud_archived is True

    def test_normal_doc_is_not_cloud_archived(self):
        """Normal documents should be visible."""
        from remarkable_mcp.ssh import Document

        doc = Document(
            id="d3",
            hash="d3",
            name="Normal",
            doc_type="DocumentType",
            parent="",
            synced=True,
        )
        assert doc.is_cloud_archived is False

    def test_synced_false_in_trash_is_cloud_archived(self):
        """Documents that are both synced=false AND in trash should be hidden."""
        from remarkable_mcp.ssh import Document

        doc = Document(
            id="d4",
            hash="d4",
            name="Trashed Unsynced",
            doc_type="DocumentType",
            parent="trash",
            synced=False,
        )
        assert doc.is_cloud_archived is True


def _make_v6_rm_bytes() -> bytes:
    """Build a minimal current-firmware (v6) .rm file with a single line.

    Uses rmscene's own writer, which both produces a deterministic fixture and
    exercises the rmscene>=0.8.0 read/write round-trip our renderer relies on
    (the version that parses the current scene format — see #95 / PR #97).
    """
    import io
    import uuid

    from rmscene import scene_items as si
    from rmscene.crdt_sequence import CrdtSequenceItem
    from rmscene.scene_stream import (
        AuthorIdsBlock,
        MigrationInfoBlock,
        PageInfoBlock,
        SceneLineItemBlock,
        SceneTreeBlock,
        TreeNodeBlock,
        write_blocks,
    )
    from rmscene.tagged_block_common import CrdtId

    points = [
        si.Point(x=float(x), y=0.0, speed=0, direction=0, width=2, pressure=0) for x in (-50, 0, 50)
    ]
    line = si.Line(
        color=si.PenColor.BLACK,
        tool=si.Pen.BALLPOINT_1,
        points=points,
        thickness_scale=1.0,
        starting_length=0.0,
    )
    node_id = CrdtId(0, 11)
    blocks = [
        AuthorIdsBlock(author_uuids={1: uuid.uuid4()}),
        MigrationInfoBlock(migration_id=CrdtId(0, 1), is_device=True),
        PageInfoBlock(loads_count=1, merges_count=0, text_chars_count=0, text_lines_count=0),
        SceneTreeBlock(
            tree_id=node_id,
            node_id=CrdtId(0, 0),
            is_update=True,
            parent_id=CrdtId(0, 0),
        ),
        TreeNodeBlock(group=si.Group(node_id=node_id)),
        SceneLineItemBlock(
            parent_id=node_id,
            item=CrdtSequenceItem(
                item_id=CrdtId(0, 12),
                left_id=CrdtId(0, 0),
                right_id=CrdtId(0, 0),
                deleted_length=0,
                value=line,
            ),
        ),
    ]
    buf = io.BytesIO()
    write_blocks(buf, blocks)
    return buf.getvalue()


class TestRmToSvgRendering:
    """Regression tests for .rm -> SVG rendering after dropping rmc (PR #97).

    rmc transitively pinned rmscene<0.7.0, which cannot parse current-firmware
    .rm scene blocks (#95). _rm_to_svg now renders via the in-repo rmscene v6/v5
    renderers directly, with no rmc subprocess.
    """

    def test_rmc_dependency_removed(self):
        """The rmc subprocess helper is gone; rmscene is the modern (>=0.8) parser."""
        from importlib.metadata import version

        from packaging.version import Version

        from remarkable_mcp import extract

        assert not hasattr(extract, "_rmc_executable")
        assert Version(version("rmscene")) >= Version("0.8.0")

    def test_rm_to_svg_renders_v6_current_firmware(self):
        """_rm_to_svg renders a current-firmware (v6) file via rmscene (the #95 fix)."""
        from remarkable_mcp.extract import _rm_to_svg

        try:
            data = _make_v6_rm_bytes()
        except Exception as exc:  # pragma: no cover - guards rmscene API drift
            pytest.skip(f"could not synthesize a v6 fixture with rmscene: {exc}")

        assert data[:33] == b"reMarkable .lines file, version=6"

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(data)
            rm_path = Path(rm_tmp.name)
        with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as svg_tmp:
            svg_path = Path(svg_tmp.name)

        try:
            result = _rm_to_svg(rm_path, svg_path)
            assert result is True
            svg_content = svg_path.read_text()
            assert "<svg" in svg_content
            assert "<path" in svg_content
        finally:
            rm_path.unlink(missing_ok=True)
            svg_path.unlink(missing_ok=True)

    def test_rm_to_svg_renders_v5(self):
        """_rm_to_svg renders a v5 file via the built-in renderer (no rmc needed)."""
        import struct

        from remarkable_mcp.extract import _rm_to_svg

        # Build minimal v5 .rm file with one stroke
        buf = bytearray()
        header = b"reMarkable .lines file, version=5          "
        buf.extend(header[:43])
        buf.extend(struct.pack("<I", 1))  # 1 layer
        buf.extend(struct.pack("<I", 1))  # 1 stroke
        pen, color, pad, base_width = 0, 0, 0, 2.0
        segments = [(100, 100, 0, 0, 2.0, 0.5), (200, 200, 0, 0, 2.0, 0.5)]
        buf.extend(struct.pack("<IIIIfI", pen, color, pad, 0, base_width, len(segments)))
        for x, y, speed, tilt, width, pressure in segments:
            buf.extend(struct.pack("<ffffff", x, y, speed, tilt, width, pressure))

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(bytes(buf))
            rm_path = Path(rm_tmp.name)
        with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as svg_tmp:
            svg_path = Path(svg_tmp.name)

        try:
            result = _rm_to_svg(rm_path, svg_path)
            assert result is True
            svg_content = svg_path.read_text()
            assert "<svg" in svg_content
            assert "M 100.0 100.0" in svg_content
        finally:
            rm_path.unlink(missing_ok=True)
            svg_path.unlink(missing_ok=True)

    def test_rm_to_svg_returns_false_for_garbage(self):
        """_rm_to_svg should return False for unrecognized file formats."""
        from remarkable_mcp.extract import _rm_to_svg

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(b"this is not a valid rm file at all")
            rm_path = Path(rm_tmp.name)
        with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as svg_tmp:
            svg_path = Path(svg_tmp.name)

        try:
            result = _rm_to_svg(rm_path, svg_path)
            assert result is False
        finally:
            rm_path.unlink(missing_ok=True)
            svg_path.unlink(missing_ok=True)


# =============================================================================
# Test USB Web Interface
# =============================================================================


class TestUSBWebInterface:
    """Test USB web interface client."""

    @patch("requests.request")
    def test_usb_web_check_connection(self, mock_request):
        """Test USB web interface connection check."""
        from remarkable_mcp.usb_web import USBWebClient

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = []
        mock_request.return_value = mock_response

        client = USBWebClient()
        assert client.check_connection() is True

        # Verify request was made
        mock_request.assert_called_once()

    @patch("requests.request")
    def test_usb_web_connection_error(self, mock_request):
        """Test USB web interface connection error."""
        from remarkable_mcp.usb_web import USBWebClient

        # Mock connection error
        mock_request.side_effect = Exception("Connection refused")

        client = USBWebClient()
        assert client.check_connection() is False

    @patch("requests.request")
    def test_usb_web_get_meta_items(self, mock_request):
        """Test fetching documents via USB web interface."""
        from remarkable_mcp.usb_web import USBWebClient

        # Mock successful response with documents
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = [
            {"ID": "doc1", "VissibleName": "Test Doc", "Type": "DocumentType", "fileType": "pdf"},
            {"ID": "folder1", "VissibleName": "Test Folder", "Type": "CollectionType"},
        ]
        mock_request.return_value = mock_response

        client = USBWebClient()
        docs = client.get_meta_items()

        assert len(docs) >= 2
        assert any(d.name == "Test Doc" for d in docs)
        assert any(d.is_folder for d in docs)
        # fileType from API response is captured
        pdf_doc = next(d for d in docs if d.name == "Test Doc")
        assert pdf_doc.file_type == "pdf"
        assert client.get_file_type(pdf_doc) == "pdf"
        assert {request.args[0] for request in mock_request.call_args_list} == {"GET"}

    @patch("requests.request")
    def test_usb_web_download(self, mock_request):
        """Test downloading document via USB web interface."""
        from remarkable_mcp.usb_web import Document, USBWebClient

        # Mock successful download response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"fake zip content"
        mock_request.return_value = mock_response

        client = USBWebClient()
        doc = Document(id="doc1", hash="doc1", name="Test", doc_type="DocumentType")

        content = client.download(doc)
        assert content == b"fake zip content"

    @patch("remarkable_mcp.usb_web.time.sleep")
    @patch("requests.request")
    def test_usb_web_get_retries_408_until_success(self, mock_request, mock_sleep):
        """A transient xochitl 408 is retried for a safe GET request."""
        from remarkable_mcp.usb_web import USBWebClient

        timed_out = Mock(status_code=408)
        succeeded = Mock(status_code=200)
        mock_request.side_effect = [timed_out, succeeded]

        result = USBWebClient(timeout=37)._request("/documents/")

        assert result is succeeded
        assert mock_request.call_count == 2
        assert all(call.kwargs["timeout"] == 37 for call in mock_request.call_args_list)
        timed_out.close.assert_called_once_with()
        mock_sleep.assert_called_once_with(0.25)

    @patch("remarkable_mcp.usb_web.time.sleep")
    @patch("requests.request")
    def test_usb_web_get_408_exhaustion_is_educational(self, mock_request, mock_sleep):
        """Exhausted GET retries explain that xochitl may be temporarily busy."""
        from remarkable_mcp.usb_web import USBWebClient

        responses = [Mock(status_code=408) for _ in range(3)]
        mock_request.side_effect = responses

        with pytest.raises(
            RuntimeError,
            match=r"HTTP 408 after 3 GET attempts.*temporarily busy.*try again",
        ):
            USBWebClient()._request("/download/doc1/pdf", timeout=120)

        assert mock_request.call_count == 3
        assert all(call.kwargs["timeout"] == 120 for call in mock_request.call_args_list)
        assert mock_sleep.call_args_list == [call(0.25), call(0.5)]
        responses[0].close.assert_called_once_with()
        responses[1].close.assert_called_once_with()
        responses[2].close.assert_called_once_with()

    @patch("remarkable_mcp.usb_web.time.sleep")
    @patch("requests.request")
    def test_usb_web_does_not_retry_408_for_non_get(self, mock_request, mock_sleep):
        """Potentially mutating requests retain their single-attempt behavior."""
        from remarkable_mcp.usb_web import USBWebClient

        response = Mock(status_code=408)
        response.raise_for_status.side_effect = requests.HTTPError(
            "408 Client Error: Request Timeout"
        )
        mock_request.return_value = response

        with pytest.raises(RuntimeError, match="USB web interface request failed: 408"):
            USBWebClient()._request("/upload", method="POST")

        mock_request.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("remarkable_mcp.usb_web.time.sleep")
    @patch("requests.request")
    def test_usb_web_does_not_retry_non_transient_http_error(self, mock_request, mock_sleep):
        """Non-transient HTTP errors keep the existing error behavior."""
        from remarkable_mcp.usb_web import USBWebClient

        response = Mock(status_code=404)
        response.raise_for_status.side_effect = requests.HTTPError("404 Client Error: Not Found")
        mock_request.return_value = response

        with pytest.raises(RuntimeError, match="USB web interface request failed: 404"):
            USBWebClient()._request("/documents/missing")

        mock_request.assert_called_once()
        mock_sleep.assert_not_called()

    @patch("remarkable_mcp.usb_web.create_usb_web_client")
    def test_get_rmapi_usb_web_mode(self, mock_create_client):
        """Test get_rmapi in USB web mode."""
        import os
        import sys

        # Set USB web mode before importing
        os.environ["REMARKABLE_USE_USB_WEB"] = "1"

        # Reload the module to pick up the new env var
        if "remarkable_mcp.api" in sys.modules:
            import importlib

            import remarkable_mcp.api

            importlib.reload(remarkable_mcp.api)
            from remarkable_mcp.api import get_rmapi
        else:
            from remarkable_mcp.api import get_rmapi

        # Mock USB web client
        mock_client = Mock()
        mock_create_client.return_value = mock_client

        try:
            client = get_rmapi()
            assert client == mock_client
            mock_create_client.assert_called_once()
        finally:
            # Clean up
            if "REMARKABLE_USE_USB_WEB" in os.environ:
                del os.environ["REMARKABLE_USE_USB_WEB"]
            # Reload to reset
            if "remarkable_mcp.api" in sys.modules:
                import importlib

                import remarkable_mcp.api

                importlib.reload(remarkable_mcp.api)

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_status_usb_web_mode(self, mock_get_rmapi):
        """Test remarkable_status in USB web mode."""
        import os
        import sys

        # Set USB web mode before importing
        os.environ["REMARKABLE_USE_USB_WEB"] = "1"

        # Reload the modules to pick up the new env var
        if "remarkable_mcp.api" in sys.modules:
            import importlib

            import remarkable_mcp.api

            importlib.reload(remarkable_mcp.api)

        try:
            # Mock USB web client
            mock_client = Mock()
            mock_doc = Mock()
            mock_doc.is_folder = False
            mock_doc.VissibleName = "Test"
            mock_doc.ID = "doc1"
            mock_doc.Parent = ""
            mock_client.get_meta_items.return_value = [mock_doc]
            mock_get_rmapi.return_value = mock_client

            result = await _call_tool("remarkable_status", {})
            data = json.loads(result.content[0].text)

            assert data["authenticated"] is True
            assert data["transport"] == "usb-web"
            assert "USB web interface" in data["connection"]
        finally:
            # Clean up
            if "REMARKABLE_USE_USB_WEB" in os.environ:
                del os.environ["REMARKABLE_USE_USB_WEB"]
            # Reload to reset
            if "remarkable_mcp.api" in sys.modules:
                import importlib

                import remarkable_mcp.api

                importlib.reload(remarkable_mcp.api)

    @pytest.mark.asyncio
    async def test_usb_uploads_use_configured_operation_bound(self, monkeypatch, tmp_path):
        import asyncio
        import time

        from remarkable_mcp.usb_web import Document, USBWebClient

        monkeypatch.setenv("REMARKABLE_USE_USB_WEB", "1")
        monkeypatch.delenv("REMARKABLE_USE_SSH", raising=False)
        monkeypatch.setenv("REMARKABLE_USB_MAX_CONCURRENCY", "1")
        client = USBWebClient()
        cached = Document(
            id="cached",
            hash="cached",
            name="Cached",
            doc_type="DocumentType",
        )
        with client._metadata_lock:
            client._publish_metadata_locked([cached], loaded_all=True)
        initial_generation = client._metadata_generation
        active = 0
        max_active = 0
        lock = threading.Lock()

        def upload(*args, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return {"ok": True}

        files = []
        for index in range(3):
            path = tmp_path / f"{index}.pdf"
            path.write_bytes(b"%PDF")
            files.append(path)

        try:
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch(
                    "remarkable_mcp.write_tools._upload_via_usb_web",
                    side_effect=upload,
                ),
            ):
                results = await asyncio.gather(
                    *(
                        _call_tool(
                            "remarkable_upload",
                            {"file_path": str(path)},
                        )
                        for path in files
                    )
                )
            assert all(json.loads(result.content[0].text)["uploaded"] is True for result in results)
            assert max_active == 1
            with client._metadata_lock:
                assert client._documents == []
                assert client._documents_by_id == {}
                assert client._metadata_loaded_all is False
                assert client._metadata_generation == initial_generation + len(files)
        finally:
            client.close()

    @pytest.mark.asyncio
    async def test_usb_upload_refused_when_root_path_set(self, monkeypatch, tmp_path):
        monkeypatch.setenv("REMARKABLE_USE_USB_WEB", "1")
        monkeypatch.delenv("REMARKABLE_USE_SSH", raising=False)
        monkeypatch.setenv("REMARKABLE_ROOT_PATH", "/Claude")
        path = tmp_path / "doc.pdf"
        path.write_bytes(b"%PDF")

        with (
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=Mock()),
            patch("remarkable_mcp.write_tools._upload_via_usb_web") as upload,
        ):
            result = await _call_tool("remarkable_upload", {"file_path": str(path)})

        assert json.loads(result.content[0].text)["_error"]["type"] == "root_path_unsupported"
        upload.assert_not_called()


# =============================================================================
# Test Retry Backoff
# =============================================================================


class TestCloudSyncFileHeaders:
    """Regression tests for reMarkable cloud rm-filename header validation."""

    def _response(self, *, text="", content=b"", json_data=None):
        response = Mock()
        response.status_code = 200
        response.text = text
        response.content = content
        response.headers = {}
        response.raise_for_status = Mock()
        if json_data is not None:
            response.json.return_value = json_data
        return response

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_get_meta_items_sends_logical_rm_filename_headers(self, mock_request):
        """Cloud sync list requests must send the logical filename for each blob."""
        from remarkable_mcp.sync import FILES_URL, RemarkableClient

        root_hash = "root-hash"
        doc_id = "doc-123"
        doc_hash = "doc-hash"
        metadata_hash = "metadata-hash"

        mock_request.side_effect = [
            self._response(text='{"hash": "root-hash"}', json_data={"hash": root_hash}),
            self._response(content=f"3\n{doc_hash}:80000000:{doc_id}:1:123\n".encode("utf-8")),
            self._response(
                content=(f"3\n{metadata_hash}:0:{doc_id}.metadata:0:77\n").encode("utf-8")
            ),
            self._response(
                content=json.dumps(
                    {
                        "visibleName": "Header Test",
                        "type": "DocumentType",
                        "lastModified": "1710000000000",
                    }
                ).encode("utf-8")
            ),
        ]

        client = RemarkableClient(user_token="user-token")
        docs = client.get_meta_items()

        assert [doc.name for doc in docs] == ["Header Test"]
        file_headers = {
            call.args[1]: call.kwargs["headers"].get("rm-filename")
            for call in mock_request.call_args_list
            if call.args[1].startswith(FILES_URL)
        }
        assert file_headers == {
            f"{FILES_URL}/{root_hash}": "root.docSchema",
            f"{FILES_URL}/{doc_hash}": f"{doc_id}.docSchema",
            f"{FILES_URL}/{metadata_hash}": f"{doc_id}.metadata",
        }

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_download_sends_entry_ids_as_rm_filename_headers(self, mock_request):
        """Cloud sync downloads must pass each blob's index id as rm-filename."""
        from remarkable_mcp.sync import FILES_URL, Document, RemarkableClient

        doc_id = "doc-123"
        doc_hash = "doc-hash"
        content_hash = "content-hash"
        page_hash = "page-hash"

        index_bytes = (
            f"3\n{content_hash}:0:{doc_id}.content:0:18\n{page_hash}:0:{doc_id}/page-1.rm:0:9\n"
        ).encode("utf-8")

        # Key responses by hash: download() fetches the content blobs in
        # parallel, so a positional side_effect list would be consumed in a
        # nondeterministic order.
        blob_by_hash = {
            doc_hash: index_bytes,
            content_hash: b'{"fileType": "notebook"}',
            page_hash: b"rm-bytes",
        }

        def fake_request(method, url, **kwargs):
            return self._response(content=blob_by_hash[url.rsplit("/", 1)[-1]])

        mock_request.side_effect = fake_request

        client = RemarkableClient(user_token="user-token")
        doc = Document(id=doc_id, hash=doc_hash, name="Header Test", doc_type="DocumentType")
        payload = client.download(doc)

        import io

        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            assert zf.read(f"{doc_id}.content") == b'{"fileType": "notebook"}'
            assert zf.read(f"{doc_id}/page-1.rm") == b"rm-bytes"
        file_headers = {
            call.args[1]: call.kwargs["headers"].get("rm-filename")
            for call in mock_request.call_args_list
            if call.args[1].startswith(FILES_URL)
        }
        assert file_headers == {
            f"{FILES_URL}/{doc_hash}": f"{doc_id}.docSchema",
            f"{FILES_URL}/{content_hash}": f"{doc_id}.content",
            f"{FILES_URL}/{page_hash}": f"{doc_id}/page-1.rm",
        }


class TestRetryBackoff:
    """Test retry with exponential backoff for cloud API requests."""

    @pytest.fixture(autouse=True)
    def _clean_retry_env(self, monkeypatch):
        """Ensure retry env vars are unset so tests use defaults."""
        monkeypatch.delenv("REMARKABLE_RETRY_ATTEMPTS", raising=False)
        monkeypatch.delenv("REMARKABLE_RETRY_DELAY", raising=False)

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_retry_succeeds_after_transient_503(self, mock_request, mock_sleep):
        """Retry succeeds when a transient 503 clears on the second attempt."""
        from remarkable_mcp.sync import _http_request_with_retry

        fail_response = Mock()
        fail_response.status_code = 503
        fail_response.headers = {}

        ok_response = Mock()
        ok_response.status_code = 200

        mock_request.side_effect = [fail_response, ok_response]

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 200
        assert mock_request.call_count == 2
        mock_sleep.assert_called_once()

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_retry_exhaustion_raises_last_exception(self, mock_request, mock_sleep):
        """After exhausting retries on connection errors, the last exception is raised."""
        from remarkable_mcp.sync import _http_request_with_retry

        mock_request.side_effect = requests.ConnectionError("refused")

        with pytest.raises(requests.ConnectionError, match="refused"):
            _http_request_with_retry("GET", "https://example.com/api")

        assert mock_request.call_count == 3  # DEFAULT_RETRY_ATTEMPTS

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_no_retry_on_401(self, mock_request, mock_sleep):
        """401 is not retried - it is handled by the caller's token renewal."""
        from remarkable_mcp.sync import _http_request_with_retry

        response_401 = Mock()
        response_401.status_code = 401

        mock_request.return_value = response_401

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 401
        assert mock_request.call_count == 1
        mock_sleep.assert_not_called()

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_no_retry_on_400(self, mock_request, mock_sleep):
        """400 is not retried - client errors are not transient."""
        from remarkable_mcp.sync import _http_request_with_retry

        response_400 = Mock()
        response_400.status_code = 400

        mock_request.return_value = response_400

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 400
        assert mock_request.call_count == 1
        mock_sleep.assert_not_called()

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_retry_after_header_honoured(self, mock_request, mock_sleep):
        """Retry-After header value is used as the sleep duration."""
        from remarkable_mcp.sync import _http_request_with_retry

        rate_limited = Mock()
        rate_limited.status_code = 429
        rate_limited.headers = {"Retry-After": "5"}

        ok_response = Mock()
        ok_response.status_code = 200

        mock_request.side_effect = [rate_limited, ok_response]

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 200
        mock_sleep.assert_called_once_with(5.0)

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_retry_after_header_capped_at_max(self, mock_request, mock_sleep):
        """Retry-After values above MAX_RETRY_DELAY are capped."""
        from remarkable_mcp.sync import MAX_RETRY_DELAY, _http_request_with_retry

        rate_limited = Mock()
        rate_limited.status_code = 429
        rate_limited.headers = {"Retry-After": "999"}

        ok_response = Mock()
        ok_response.status_code = 200

        mock_request.side_effect = [rate_limited, ok_response]

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 200
        mock_sleep.assert_called_once_with(MAX_RETRY_DELAY)

    def test_compute_sleep_within_bounds(self):
        """_compute_sleep always returns a value between 0 and MAX_RETRY_DELAY."""
        from remarkable_mcp.sync import MAX_RETRY_DELAY, _compute_sleep

        for attempt in range(10):
            for _ in range(50):
                val = _compute_sleep(2.0, attempt)
                assert 0 <= val <= MAX_RETRY_DELAY

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_retry_exhaustion_returns_last_response(self, mock_request, mock_sleep):
        """When all retries return retryable status, the last response is returned."""
        from remarkable_mcp.sync import _http_request_with_retry

        response_503 = Mock()
        response_503.status_code = 503
        response_503.headers = {}

        mock_request.return_value = response_503

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 503
        assert mock_request.call_count == 3

    def test_parse_retry_after_seconds(self):
        """Numeric (delay-seconds) Retry-After is parsed as seconds."""
        from remarkable_mcp.sync import _parse_retry_after

        resp = Mock()
        resp.headers = {"Retry-After": "7"}
        assert _parse_retry_after(resp) == 7.0

    def test_parse_retry_after_http_date_future_capped(self):
        """HTTP-date Retry-After in the future is honoured and capped at MAX."""
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        from remarkable_mcp.sync import MAX_RETRY_DELAY, _parse_retry_after

        future = datetime.now(timezone.utc) + timedelta(hours=1)
        resp = Mock()
        resp.headers = {"Retry-After": format_datetime(future)}
        # An hour out is well beyond MAX_RETRY_DELAY, so it clamps to the cap.
        assert _parse_retry_after(resp) == MAX_RETRY_DELAY

    def test_parse_retry_after_http_date_past_returns_none(self):
        """An HTTP-date already in the past yields None (fall back to backoff)."""
        from remarkable_mcp.sync import _parse_retry_after

        resp = Mock()
        resp.headers = {"Retry-After": "Wed, 21 Oct 2020 07:28:00 GMT"}
        assert _parse_retry_after(resp) is None

    def test_parse_retry_after_invalid_and_missing_return_none(self):
        """Garbage or missing Retry-After yields None."""
        from remarkable_mcp.sync import _parse_retry_after

        garbage = Mock()
        garbage.headers = {"Retry-After": "soon-ish"}
        assert _parse_retry_after(garbage) is None

        missing = Mock()
        missing.headers = {}
        assert _parse_retry_after(missing) is None

    @patch("remarkable_mcp.sync.time.sleep")
    @patch("remarkable_mcp.sync._issue_request")
    def test_retry_after_http_date_honoured_through_wrapper(self, mock_request, mock_sleep):
        """A 429 with an HTTP-date Retry-After drives the backoff sleep."""
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        from remarkable_mcp.sync import MAX_RETRY_DELAY, _http_request_with_retry

        future = datetime.now(timezone.utc) + timedelta(hours=1)
        rate_limited = Mock()
        rate_limited.status_code = 429
        rate_limited.headers = {"Retry-After": format_datetime(future)}

        ok_response = Mock()
        ok_response.status_code = 200

        mock_request.side_effect = [rate_limited, ok_response]

        result = _http_request_with_retry("GET", "https://example.com/api")
        assert result.status_code == 200
        mock_sleep.assert_called_once_with(MAX_RETRY_DELAY)


# =============================================================================
# Test Write Tools
# =============================================================================


class TestWriteTools:
    """Test write tools default-on behavior, the read-only gate, and safety checks."""

    def test_write_enabled_default_on(self):
        """write_enabled() is True by default (write is the default mode)."""
        from remarkable_mcp.write_tools import read_only_enabled, write_enabled

        old = os.environ.pop("REMARKABLE_READ_ONLY", None)
        try:
            assert write_enabled() is True
            assert read_only_enabled() is False
        finally:
            if old is not None:
                os.environ["REMARKABLE_READ_ONLY"] = old

    def test_read_only_env_var_disables_write(self):
        """REMARKABLE_READ_ONLY disables write tools; falsy/unset leaves them on."""
        from remarkable_mcp.write_tools import read_only_enabled, write_enabled

        old = os.environ.get("REMARKABLE_READ_ONLY")
        try:
            for truthy in ("1", "true", "yes"):
                os.environ["REMARKABLE_READ_ONLY"] = truthy
                assert write_enabled() is False, truthy
                assert read_only_enabled() is True, truthy

            for falsy in ("0", "", "no"):
                os.environ["REMARKABLE_READ_ONLY"] = falsy
                assert write_enabled() is True, falsy
                assert read_only_enabled() is False, falsy
        finally:
            if old is not None:
                os.environ["REMARKABLE_READ_ONLY"] = old
            else:
                os.environ.pop("REMARKABLE_READ_ONLY", None)

    def test_legacy_write_env_var_is_noop(self):
        """The legacy REMARKABLE_ENABLE_WRITE var no longer affects write_enabled()."""
        from remarkable_mcp.write_tools import write_enabled

        old_enable = os.environ.get("REMARKABLE_ENABLE_WRITE")
        old_ro = os.environ.pop("REMARKABLE_READ_ONLY", None)
        try:
            # Even explicitly "disabling" via the legacy var keeps write on.
            os.environ["REMARKABLE_ENABLE_WRITE"] = "0"
            assert write_enabled() is True
            # Read-only still wins regardless of the legacy var.
            os.environ["REMARKABLE_ENABLE_WRITE"] = "1"
            os.environ["REMARKABLE_READ_ONLY"] = "1"
            assert write_enabled() is False
        finally:
            if old_enable is not None:
                os.environ["REMARKABLE_ENABLE_WRITE"] = old_enable
            else:
                os.environ.pop("REMARKABLE_ENABLE_WRITE", None)
            os.environ.pop("REMARKABLE_READ_ONLY", None)
            if old_ro is not None:
                os.environ["REMARKABLE_READ_ONLY"] = old_ro

    def test_read_only_blocks_write_transport(self):
        """In read-only mode, _require_write_transport returns an educational error."""
        import json

        from remarkable_mcp.write_tools import _require_write_transport

        old = os.environ.get("REMARKABLE_READ_ONLY")
        try:
            os.environ["REMARKABLE_READ_ONLY"] = "1"
            err = _require_write_transport()
            assert err is not None
            payload = json.loads(err)
            assert payload["_error"]["type"] == "write_disabled"
            assert "--read-only" in payload["_error"]["suggestion"]
        finally:
            if old is not None:
                os.environ["REMARKABLE_READ_ONLY"] = old
            else:
                os.environ.pop("REMARKABLE_READ_ONLY", None)

    @pytest.mark.asyncio
    async def test_write_tools_registered_by_default(self):
        """Write tools ARE registered by default (write-on); read-only would skip them.

        Includes ``remarkable_author``: the default import is cloud mode, which
        supports its create_document method. See
        ``test_author_registered_in_ssh_and_cloud_modes`` for its gating.
        """
        tools = await _list_tools()
        tool_names = [tool.name for tool in tools]

        write_tool_names = [
            "remarkable_upload",
            "remarkable_markdown_to_pdf",
            "remarkable_mkdir",
            "remarkable_move",
            "remarkable_rename",
            "remarkable_delete",
            "remarkable_author",
        ]

        for tool_name in write_tool_names:
            assert tool_name in tool_names, (
                f"Write tool {tool_name} should be registered by default"
            )

    @pytest.mark.asyncio
    async def test_write_tools_registered_when_enabled(self):
        """Write tools register in SSH mode (default-on, re-registered explicitly here)."""
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()

        try:
            tools = await _list_tools()
            tool_names = [tool.name for tool in tools]

            write_tool_names = [
                "remarkable_upload",
                "remarkable_markdown_to_pdf",
                "remarkable_mkdir",
                "remarkable_move",
                "remarkable_rename",
                "remarkable_delete",
            ]

            for tool_name in write_tool_names:
                assert tool_name in tool_names, f"Write tool {tool_name} should be registered"
        finally:
            # Clean up: remove registered tools to not affect other tests
            for name in [
                "remarkable_upload",
                "remarkable_markdown_to_pdf",
                "remarkable_mkdir",
                "remarkable_move",
                "remarkable_rename",
                "remarkable_delete",
            ]:
                mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_delete_moves_document_to_trash(self):
        """SSH delete mirrors current-firmware Trash metadata semantics."""
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()

        try:
            mock_doc = Mock()
            mock_doc.VissibleName = "Test Doc"
            mock_doc.ID = "doc-123"
            mock_doc.Parent = ""
            mock_doc.is_folder = False
            mock_doc.is_cloud_archived = False

            with (
                patch("remarkable_mcp.write_tools.get_rmapi") as mock_get_rmapi,
                patch("remarkable_mcp.write_tools._write_metadata") as mock_write_meta,
                patch("remarkable_mcp.write_tools._restart_xochitl"),
                patch.dict(
                    os.environ,
                    {"REMARKABLE_USE_SSH": "1", "REMARKABLE_SKIP_CONFIRM": "1"},
                ),
            ):
                import importlib

                import remarkable_mcp.api

                importlib.reload(remarkable_mcp.api)

                try:
                    mock_client = Mock(
                        spec=[
                            "get_meta_items",
                            "_scp_download",
                            "_ssh_command",
                            "_documents",
                            "_documents_by_id",
                            "host",
                            "user",
                            "port",
                            "password",
                        ]
                    )
                    mock_client.get_meta_items.return_value = [mock_doc]
                    mock_client._scp_download.return_value = (
                        b'{"visibleName": "Test Doc", "deleted": false}'
                    )
                    mock_get_rmapi.return_value = mock_client

                    result = await _call_tool(
                        "remarkable_delete",
                        {
                            "document": "Test Doc",
                        },
                    )
                    data = json.loads(result.content[0].text)
                    assert data["deleted"] is True
                    assert data["name"] == "Test Doc"
                    # Current firmware represents Trash via parent="trash".
                    mock_write_meta.assert_called_once()
                    written_metadata = mock_write_meta.call_args[0][2]
                    assert written_metadata["parent"] == "trash"
                    assert written_metadata["deleted"] is False
                    assert written_metadata["version"] == 1
                finally:
                    if "REMARKABLE_USE_SSH" in os.environ:
                        del os.environ["REMARKABLE_USE_SSH"]
                    importlib.reload(remarkable_mcp.api)
        finally:
            for name in [
                "remarkable_upload",
                "remarkable_mkdir",
                "remarkable_move",
                "remarkable_rename",
                "remarkable_delete",
            ]:
                mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_permanent_delete_removes_resolved_ssh_entry(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()

        try:
            mock_doc = Mock()
            mock_doc.VissibleName = "Disposable Test"
            mock_doc.ID = "doc-123"
            mock_doc.Parent = ""
            mock_doc.is_folder = False

            mock_client = Mock(
                spec=[
                    "get_meta_items",
                    "_documents",
                    "_documents_by_id",
                    "host",
                    "user",
                    "port",
                    "password",
                ]
            )
            mock_client.get_meta_items.return_value = [mock_doc]
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=mock_client),
                patch("remarkable_mcp.write_tools._permanently_delete_ssh_entry") as mock_purge,
                patch("remarkable_mcp.write_tools._write_metadata") as mock_write_meta,
                patch("remarkable_mcp.write_tools._restart_xochitl"),
                patch.dict(
                    os.environ,
                    {"REMARKABLE_USE_SSH": "1", "REMARKABLE_SKIP_CONFIRM": "1"},
                ),
            ):
                result = await _call_tool(
                    "remarkable_delete",
                    {"document": "Disposable Test", "permanent": True},
                )
                data = json.loads(result.content[0].text)

            assert data["deleted"] is True
            assert data["permanent"] is True
            mock_purge.assert_called_once_with(mock_client, "doc-123")
            mock_write_meta.assert_not_called()
        finally:
            for name in [
                "remarkable_upload",
                "remarkable_mkdir",
                "remarkable_move",
                "remarkable_rename",
                "remarkable_delete",
            ]:
                mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_permanent_delete_rejects_non_empty_folder(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()

        try:
            folder = Mock()
            folder.VissibleName = "Smoke Folder"
            folder.ID = "folder-123"
            folder.Parent = ""
            folder.is_folder = True
            child = Mock()
            child.VissibleName = "Child"
            child.ID = "child-123"
            child.Parent = folder.ID
            child.is_folder = False

            mock_client = Mock(
                spec=[
                    "get_meta_items",
                    "_documents",
                    "_documents_by_id",
                    "host",
                    "user",
                    "port",
                    "password",
                ]
            )
            mock_client.get_meta_items.return_value = [folder, child]
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=mock_client),
                patch("remarkable_mcp.write_tools._permanently_delete_ssh_entry") as mock_purge,
                patch.dict(
                    os.environ,
                    {"REMARKABLE_USE_SSH": "1", "REMARKABLE_SKIP_CONFIRM": "1"},
                ),
            ):
                result = await _call_tool(
                    "remarkable_delete",
                    {"document": "Smoke Folder", "permanent": True},
                )
                data = json.loads(result.content[0].text)

            assert data["_error"]["type"] == "folder_not_empty"
            mock_purge.assert_not_called()
        finally:
            for name in [
                "remarkable_upload",
                "remarkable_mkdir",
                "remarkable_move",
                "remarkable_rename",
                "remarkable_delete",
            ]:
                mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_managed_write_tools_registered_in_cloud_mode(self):
        """Cloud mode now has full write parity: mkdir/move/rename/delete register."""
        from remarkable_mcp.write_tools import register_write_tools

        # Cloud mode: neither SSH nor USB web
        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env.pop("REMARKABLE_USE_USB_WEB", None)
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                tools = await _list_tools()
                names = {t.name for t in tools}
                assert "remarkable_upload" in names
                assert "remarkable_mkdir" in names
                assert "remarkable_move" in names
                assert "remarkable_rename" in names
                assert "remarkable_delete" in names
            finally:
                for name in [
                    "remarkable_upload",
                    "remarkable_mkdir",
                    "remarkable_move",
                    "remarkable_rename",
                    "remarkable_delete",
                ]:
                    mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_all_write_tools_have_xml_docstrings(self):
        """Test that all write tools have XML-structured documentation."""
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()

        try:
            tools = await _list_tools()
            write_tools = [
                t
                for t in tools
                if t.name
                in (
                    "remarkable_upload",
                    "remarkable_markdown_to_pdf",
                    "remarkable_mkdir",
                    "remarkable_move",
                    "remarkable_rename",
                    "remarkable_delete",
                )
            ]

            for tool in write_tools:
                desc = tool.description
                assert "<usecase>" in desc, f"Write tool {tool.name} missing <usecase> tag"
        finally:
            for name in [
                "remarkable_upload",
                "remarkable_mkdir",
                "remarkable_move",
                "remarkable_rename",
                "remarkable_delete",
            ]:
                mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_upload_dispatches_to_cloud(self):
        """Upload in cloud mode dispatches to the cloud client's upload_document."""
        import tempfile

        from remarkable_mcp.write_tools import register_write_tools

        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env.pop("REMARKABLE_USE_USB_WEB", None)
        env.pop("REMARKABLE_READ_ONLY", None)  # write is enabled by default
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp.write(b"%PDF-1.4 test")
                pdf_path = tmp.name
            try:
                mock_doc = Mock()
                mock_doc.id = "new-doc-id"
                mock_client = Mock(spec=["get_meta_items", "upload_document"])
                mock_client.get_meta_items.return_value = []
                mock_client.upload_document.return_value = mock_doc

                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=mock_client):
                    result = await _call_tool(
                        "remarkable_upload",
                        {"file_path": pdf_path, "document_name": "My Doc"},
                    )
                data = json.loads(result.content[0].text)
                assert data["uploaded"] is True
                assert data["transport"] == "cloud"
                assert data["uuid"] == "new-doc-id"
                mock_client.upload_document.assert_called_once()
                # content, name, ext, parent_id
                args = mock_client.upload_document.call_args[0]
                assert args[1] == "My Doc"
                assert args[2] == "pdf"
                assert args[3] == ""  # root
            finally:
                os.unlink(pdf_path)
                for name in [
                    "remarkable_upload",
                    "remarkable_mkdir",
                    "remarkable_move",
                    "remarkable_rename",
                    "remarkable_delete",
                ]:
                    mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_mkdir_not_registered_in_usb_web_mode(self):
        """SSH-only write tools must not be exposed in USB web mode (upload-only)."""
        from remarkable_mcp.write_tools import register_write_tools

        managed = [
            "remarkable_upload",
            "remarkable_mkdir",
            "remarkable_move",
            "remarkable_rename",
            "remarkable_delete",
        ]
        for name in managed:
            mcp._tool_manager._tools.pop(name, None)
        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env["REMARKABLE_USE_USB_WEB"] = "1"
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            tools = await _list_tools()
            names = {t.name for t in tools}
            assert "remarkable_upload" in names  # upload works on USB web
            assert "remarkable_mkdir" not in names
            assert "remarkable_move" not in names
            assert "remarkable_rename" not in names
            assert "remarkable_delete" not in names

    @pytest.mark.asyncio
    async def test_usb_web_wins_over_ssh_for_write_tools(self):
        """With both modes set, get_rmapi() returns the USB client, so SSH tools stay hidden."""
        from remarkable_mcp.write_tools import _is_ssh_mode, register_write_tools

        managed = [
            "remarkable_author",
            "remarkable_mkdir",
            "remarkable_move",
            "remarkable_rename",
            "remarkable_delete",
        ]
        for name in managed:
            mcp._tool_manager._tools.pop(name, None)
        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1", "REMARKABLE_USE_USB_WEB": "1"}):
            assert _is_ssh_mode() is False
            register_write_tools()
            names = {t.name for t in await _list_tools()}
            assert "remarkable_upload" in names
            assert names.isdisjoint(managed)

    @pytest.mark.asyncio
    async def test_author_registered_in_ssh_and_cloud_modes(self):
        """remarkable_author is present in SSH and cloud, hidden in USB web.

        SSH supports every method and cloud supports create_document. USB web has
        no notebook write-back path, so the tool is not exposed there.
        """
        from remarkable_mcp.write_tools import register_write_tools

        # SSH mode -> author present.
        mcp._tool_manager._tools.pop("remarkable_author", None)
        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
            names = {t.name for t in await _list_tools()}
            assert "remarkable_author" in names

        # Cloud mode -> author present.
        mcp._tool_manager._tools.pop("remarkable_author", None)
        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env.pop("REMARKABLE_USE_USB_WEB", None)
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            names = {t.name for t in await _list_tools()}
            assert "remarkable_author" in names

        # USB web mode -> author hidden.
        mcp._tool_manager._tools.pop("remarkable_author", None)
        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env["REMARKABLE_USE_USB_WEB"] = "1"
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                names = {t.name for t in await _list_tools()}
                assert "remarkable_author" not in names
            finally:
                mcp._tool_manager._tools.pop("remarkable_author", None)


class TestWriteTargetResolutionSkipsTrash:
    """Write tools must not silently act on trashed namesakes."""

    @staticmethod
    def _item(name, item_id, parent="", is_folder=False):
        return Mock(VissibleName=name, ID=item_id, Parent=parent, is_folder=is_folder)

    def _collection(self):
        trashed = self._item("Notes", "trashed-notes", parent="trash")
        live = self._item("Notes", "live-notes")
        trashed_folder = self._item("Archive", "trashed-archive", parent="trash", is_folder=True)
        live_folder = self._item("Archive", "live-archive", is_folder=True)
        # A real, user-created folder that happens to be named "trash".
        user_trash = self._item("trash", "user-trash", is_folder=True)
        user_trash_notes = self._item("Notes", "user-trash-notes", parent="user-trash")
        return [trashed, trashed_folder, user_trash_notes, live, live_folder, user_trash]

    def test_name_lookup_prefers_live_item(self):
        from remarkable_mcp.write_tools import _resolve_document

        trashed = self._item("Notes", "trashed-notes", parent="trash")
        live = self._item("Notes", "live-notes")
        collection = [trashed, live]
        target = _resolve_document("Notes", collection, get_items_by_id(collection))
        assert target.ID == "live-notes"

    def test_name_lookup_ignores_trash_only_match(self):
        from remarkable_mcp.write_tools import _resolve_document

        trashed = self._item("Morning Pages", "trashed", parent="trash")
        assert _resolve_document("Morning Pages", [trashed], {trashed.ID: trashed}) is None

    def test_explicit_trash_path_still_reaches_trashed_item(self):
        """SSH permanent delete needs to address items already in the trash."""
        from remarkable_mcp.write_tools import _resolve_document

        trashed = self._item("Morning Pages", "trashed", parent="trash")
        target = _resolve_document("/trash/Morning Pages", [trashed], {trashed.ID: trashed})
        assert target is trashed

    def test_relative_trash_path_does_not_reach_trashed_item(self):
        from remarkable_mcp.write_tools import _resolve_document

        trashed = self._item("Morning Pages", "trashed", parent="trash")
        assert _resolve_document("trash/Morning Pages", [trashed], {trashed.ID: trashed}) is None

    def test_user_folder_named_trash_wins_over_trashed_item(self):
        from remarkable_mcp.write_tools import _resolve_document

        collection = self._collection()
        target = _resolve_document("/trash/Notes", collection, get_items_by_id(collection))
        assert target.ID == "user-trash-notes"

    def test_parent_resolution_never_picks_trashed_folder(self):
        from remarkable_mcp.write_tools import _resolve_parent_id

        collection = self._collection()
        items_by_id = get_items_by_id(collection)
        assert _resolve_parent_id("/Archive", items_by_id, collection) == "live-archive"

        trashed_folder = self._item("Old", "trashed-old", parent="trash", is_folder=True)
        only_trashed = [trashed_folder]
        by_id = get_items_by_id(only_trashed)
        assert _resolve_parent_id("/trash/Old", by_id, only_trashed) is None


class TestMarkdownPDFWriteback:
    """Markdown rendering and upload behavior across transports."""

    def test_renderer_creates_paginated_pdf_without_loading_images(self):
        import pymupdf

        from remarkable_mcp.markdown_pdf import render_markdown_pdf

        markdown = (
            "# Report\n\n"
            "![private](https://example.com/private.png)\n\n"
            "| Item | Value |\n| --- | --- |\n| A | 1 |\n\n"
            + ("A long paragraph for pagination. " * 700)
        )
        payload = render_markdown_pdf(markdown)
        document = pymupdf.open(stream=payload, filetype="pdf")
        try:
            text = "".join(page.get_text() for page in document)
            assert payload.startswith(b"%PDF")
            assert document.page_count > 1
            assert "Report" in text
            assert "Image omitted: private" in text
            assert "root:" not in text
        finally:
            document.close()

    def test_empty_markdown_is_rejected(self):
        from remarkable_mcp.markdown_pdf import render_markdown_pdf

        with pytest.raises(ValueError, match="cannot be empty"):
            render_markdown_pdf("  \n")

    @pytest.mark.asyncio
    async def test_markdown_to_pdf_uploads_rendered_bytes_to_cloud(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("REMARKABLE_USE_SSH", "REMARKABLE_USE_USB_WEB")
        }
        mock_doc = Mock(id="markdown-doc-id")
        client = Mock(spec=["get_meta_items", "upload_document"])
        client.get_meta_items.return_value = []
        client.upload_document.return_value = mock_doc

        with (
            patch.dict(os.environ, env, clear=True),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
        ):
            result = await _call_tool(
                "remarkable_markdown_to_pdf",
                {
                    "markdown": "# Notes\n\n- One\n- Two",
                    "document_name": "Team Notes",
                },
            )

        data = json.loads(result.content[0].text)
        assert data["uploaded"] is True
        assert data["name"] == "Team Notes"
        assert data["transport"] == "cloud"
        assert "_hint" in data
        content, name, extension, parent = client.upload_document.call_args.args
        assert content.startswith(b"%PDF")
        assert name == "Team Notes"
        assert extension == "pdf"
        assert parent == ""

    @pytest.mark.asyncio
    async def test_markdown_to_pdf_forwards_deferred_ssh_restart(self):
        client = Mock(
            spec=[
                "get_meta_items",
                "_ssh_command",
                "mark_operation_dirty",
                "_documents",
                "_documents_by_id",
            ]
        )
        client.get_meta_items.return_value = []
        client._documents = []
        client._documents_by_id = {}

        with (
            patch.dict(
                os.environ,
                {"REMARKABLE_USE_SSH": "1"},
                clear=True,
            ),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
            patch("remarkable_mcp.write_tools._upload_file_bytes"),
            patch("remarkable_mcp.write_tools._write_metadata"),
            patch("remarkable_mcp.write_tools._write_content_file"),
            patch(
                "remarkable_mcp.write_tools._maybe_restart_xochitl",
                return_value=False,
            ) as maybe_restart,
        ):
            result = await _call_tool(
                "remarkable_markdown_to_pdf",
                {
                    "markdown": "# Deferred",
                    "document_name": "Deferred Notes",
                    "defer_restart": True,
                },
            )

        data = json.loads(result.content[0].text)
        assert data["uploaded"] is True
        assert data["refresh_pending"] is True
        assert "remarkable_refresh" in data["_hint"]
        maybe_restart.assert_called_once_with(client, True)

    def test_usb_upload_uses_requested_document_name(self):
        from remarkable_mcp.write_tools import _upload_via_usb_web

        response = Mock()
        response.status_code = 200
        with (
            tempfile.NamedTemporaryFile(suffix=".pdf") as temp_pdf,
            patch("requests.post", return_value=response) as post,
        ):
            _upload_via_usb_web(temp_pdf.name, "Requested Name")

        response.raise_for_status.assert_called_once()
        multipart_filename = post.call_args.kwargs["files"]["file"][0]
        assert multipart_filename == "Requested Name.pdf"

    @pytest.mark.asyncio
    async def test_markdown_title_is_not_used_as_local_temp_filename(self):
        client = Mock()
        client._documents = []
        client._documents_by_id = {}
        captured = {}

        def capture_upload(local_path, document_name):
            captured["local_name"] = os.path.basename(local_path)
            captured["document_name"] = document_name
            return {"status": 200, "ok": True}

        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "REMARKABLE_USE_SSH",
                "REMARKABLE_USE_LOCAL_DIR",
                "REMARKABLE_LOCAL_DIR",
            )
        }
        env["REMARKABLE_USE_USB_WEB"] = "1"
        with (
            patch.dict(os.environ, env, clear=True),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
            patch(
                "remarkable_mcp.write_tools._upload_via_usb_web",
                side_effect=capture_upload,
            ),
        ):
            result = await _call_tool(
                "remarkable_markdown_to_pdf",
                {
                    "markdown": "# Portable",
                    "document_name": 'A/B: "portable"?',
                },
            )

        data = json.loads(result.content[0].text)
        assert data["uploaded"] is True
        assert captured == {
            "local_name": "document.pdf",
            "document_name": 'A/B: "portable"?',
        }


class TestCloudWriteDispatch:
    """Cloud-mode write tools dispatch to the RemarkableClient methods."""

    def _cloud_env(self):
        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env.pop("REMARKABLE_USE_USB_WEB", None)
        env.pop("REMARKABLE_READ_ONLY", None)  # write is enabled by default
        return env

    def _make_item(self, doc_id, name, parent="", is_folder=False):
        item = Mock()
        item.ID = doc_id
        item.VissibleName = name
        item.Parent = parent
        item.is_folder = is_folder
        return item

    def _cleanup(self):
        for name in [
            "remarkable_upload",
            "remarkable_mkdir",
            "remarkable_move",
            "remarkable_rename",
            "remarkable_delete",
        ]:
            mcp._tool_manager._tools.pop(name, None)

    @pytest.mark.asyncio
    async def test_cloud_mkdir_dispatch(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, self._cloud_env(), clear=True):
            register_write_tools()
            try:
                new_folder = Mock()
                new_folder.id = "folder-xyz"
                client = Mock(spec=["get_meta_items", "create_folder"])
                client.get_meta_items.return_value = []
                client.create_folder.return_value = new_folder
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool("remarkable_mkdir", {"folder_name": "Projects"})
                data = json.loads(result.content[0].text)
                assert data["created"] is True
                assert data["transport"] == "cloud"
                assert data["uuid"] == "folder-xyz"
                client.create_folder.assert_called_once_with("Projects", "")
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_cloud_rename_dispatch(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, self._cloud_env(), clear=True):
            register_write_tools()
            try:
                target = self._make_item("doc-1", "Old Name")
                client = Mock(spec=["get_meta_items", "rename"])
                client.get_meta_items.return_value = [target]
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool(
                        "remarkable_rename",
                        {"document": "Old Name", "new_name": "New Name"},
                    )
                data = json.loads(result.content[0].text)
                assert data["renamed"] is True
                assert data["transport"] == "cloud"
                client.rename.assert_called_once_with("doc-1", "New Name")
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_cloud_move_dispatch(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, self._cloud_env(), clear=True):
            register_write_tools()
            try:
                target = self._make_item("doc-1", "Report")
                dest = self._make_item("fold-1", "Archive", is_folder=True)
                client = Mock(spec=["get_meta_items", "move"])
                client.get_meta_items.return_value = [target, dest]
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool(
                        "remarkable_move",
                        {"document": "Report", "dest_folder": "Archive"},
                    )
                data = json.loads(result.content[0].text)
                assert data["moved"] is True
                assert data["transport"] == "cloud"
                client.move.assert_called_once_with("doc-1", "fold-1")
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_cloud_delete_dispatch(self):
        from remarkable_mcp.write_tools import register_write_tools

        env = {**self._cloud_env(), "REMARKABLE_SKIP_CONFIRM": "1"}
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                target = self._make_item("doc-1", "Old Notes")
                client = Mock(spec=["get_meta_items", "delete"])
                client.get_meta_items.return_value = [target]
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool("remarkable_delete", {"document": "Old Notes"})
                data = json.loads(result.content[0].text)
                assert data["deleted"] is True
                assert data["transport"] == "cloud"
                client.delete.assert_called_once_with("doc-1")
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_cloud_delete_refused_without_elicitation(self):
        """Default-on writes: a client that can't confirm must NOT delete silently."""
        from remarkable_mcp.write_tools import register_write_tools

        # No REMARKABLE_SKIP_CONFIRM, and the client does not support elicitation.
        env = {k: v for k, v in self._cloud_env().items() if k != "REMARKABLE_SKIP_CONFIRM"}
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                target = self._make_item("doc-1", "Old Notes")
                client = Mock(spec=["get_meta_items", "delete"])
                client.get_meta_items.return_value = [target]
                with (
                    patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                    patch(
                        "remarkable_mcp.write_tools.client_supports_elicitation",
                        return_value=False,
                    ),
                ):
                    result = await _call_tool("remarkable_delete", {"document": "Old Notes"})
                data = json.loads(result.content[0].text)
                assert data["_error"]["type"] == "confirmation_unavailable"
                client.delete.assert_not_called()
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_cloud_delete_skip_confirm_bypasses_elicitation(self):
        """REMARKABLE_SKIP_CONFIRM=1 allows deletes without a prompt (automation)."""
        from remarkable_mcp.write_tools import register_write_tools

        env = {**self._cloud_env(), "REMARKABLE_SKIP_CONFIRM": "1"}
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                target = self._make_item("doc-1", "Old Notes")
                client = Mock(spec=["get_meta_items", "delete"])
                client.get_meta_items.return_value = [target]
                with (
                    patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                    patch(
                        "remarkable_mcp.write_tools.client_supports_elicitation",
                        return_value=False,
                    ),
                ):
                    result = await _call_tool("remarkable_delete", {"document": "Old Notes"})
                data = json.loads(result.content[0].text)
                assert data["deleted"] is True
                client.delete.assert_called_once_with("doc-1")
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_cloud_delete_cancelled_by_elicitation(self):
        """Modern multi-round elicitation cancellation leaves the device untouched."""
        from mcp.client import ClientRequestContext
        from mcp.types import ElicitRequestParams, ElicitResult

        from remarkable_mcp.write_tools import register_write_tools

        async def decline(
            context: ClientRequestContext, params: ElicitRequestParams
        ) -> ElicitResult:
            return ElicitResult(action="decline")

        with patch.dict(os.environ, self._cloud_env(), clear=True):
            register_write_tools()
            try:
                client = Mock(spec=["get_meta_items", "delete"])
                with (
                    patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                    patch("remarkable_mcp.resources.start_background_loader", return_value=None),
                    patch(
                        "remarkable_mcp.resources.stop_background_loader",
                        new_callable=AsyncMock,
                    ),
                ):
                    async with Client(mcp, elicitation_callback=decline) as mcp_client:
                        result = await mcp_client.call_tool(
                            "remarkable_delete", {"document": "Old Notes"}
                        )
                data = json.loads(result.content[0].text)
                assert data["deleted"] is False
                assert data["cancelled"] is True
                client.delete.assert_not_called()
            finally:
                self._cleanup()

    def _rooted_library(self):
        root = self._make_item("root", "Claude", is_folder=True)
        outside = self._make_item("out-1", "Delete Probe")
        inside = self._make_item("in-1", "Delete Probe", parent="root")
        archive = self._make_item("arch", "Archive", parent="root", is_folder=True)
        stray = self._make_item("out-2", "Write Test")
        return [root, outside, inside, archive, stray]

    @pytest.mark.asyncio
    async def test_root_path_bare_name_delete_stays_inside_root(self):
        from remarkable_mcp.write_tools import register_write_tools

        env = {
            **self._cloud_env(),
            "REMARKABLE_SKIP_CONFIRM": "1",
            "REMARKABLE_ROOT_PATH": "/Claude",
        }
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                client = Mock(spec=["get_meta_items", "delete"])
                client.get_meta_items.return_value = self._rooted_library()
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool("remarkable_delete", {"document": "Delete Probe"})
                data = json.loads(result.content[0].text)
                assert data["deleted"] is True
                assert data["path"] == "/Delete Probe"
                client.delete.assert_called_once_with("in-1")
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_root_path_hides_documents_outside_root_from_move(self):
        from remarkable_mcp.write_tools import register_write_tools

        env = {**self._cloud_env(), "REMARKABLE_ROOT_PATH": "/Claude"}
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                client = Mock(spec=["get_meta_items", "move"])
                client.get_meta_items.return_value = self._rooted_library()
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool(
                        "remarkable_move",
                        {"document": "Write Test", "dest_folder": "/Archive"},
                    )
                error = json.loads(result.content[0].text)["_error"]
                assert error["type"] == "document_not_found"
                assert "Write Test" not in error.get("did_you_mean", [])
                assert "REMARKABLE_ROOT_PATH" in error["suggestion"]
                client.move.assert_not_called()
            finally:
                self._cleanup()

    @pytest.mark.asyncio
    async def test_root_path_maps_parent_folder_to_root(self):
        from remarkable_mcp.write_tools import register_write_tools

        env = {**self._cloud_env(), "REMARKABLE_ROOT_PATH": "/Claude"}
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                new_folder = Mock()
                new_folder.id = "folder-xyz"
                client = Mock(spec=["get_meta_items", "create_folder"])
                client.get_meta_items.return_value = self._rooted_library()
                client.create_folder.return_value = new_folder
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    await _call_tool("remarkable_mkdir", {"folder_name": "Top", "parent": "/"})
                    await _call_tool(
                        "remarkable_mkdir", {"folder_name": "Nested", "parent": "/Archive"}
                    )
                assert client.create_folder.call_args_list == [
                    (("Top", "root"),),
                    (("Nested", "arch"),),
                ]
            finally:
                self._cleanup()

    def test_resolve_document_prefers_exact_path_and_excludes_root_folder(self, monkeypatch):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.write_tools import _resolve_document

        monkeypatch.setenv("REMARKABLE_ROOT_PATH", "/Claude")
        root = self._make_item("root", "Claude", is_folder=True)
        sub = self._make_item("sub", "Sub", parent="root", is_folder=True)
        nested = self._make_item("nested", "Doc", parent="sub")
        top = self._make_item("top", "Doc", parent="root")
        collection = [root, sub, nested, top]
        items_by_id = get_items_by_id(collection)

        assert _resolve_document("/Doc", collection, items_by_id) is top
        assert _resolve_document("Sub/Doc", collection, items_by_id) is nested
        assert _resolve_document("Claude", collection, items_by_id) is None
        assert _resolve_document("/", collection, items_by_id) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "arguments", "method"),
        [
            ("remarkable_delete", {}, "delete"),
            ("remarkable_rename", {"new_name": "Renamed"}, "rename"),
            ("remarkable_move", {"dest_folder": "/"}, "move"),
        ],
    )
    async def test_root_path_rejects_spoofed_document_paths(self, tool, arguments, method):
        from remarkable_mcp.write_tools import register_write_tools

        env = {
            **self._cloud_env(),
            "REMARKABLE_SKIP_CONFIRM": "1",
            "REMARKABLE_ROOT_PATH": "/Claude",
        }
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                root = self._make_item("root", "Claude", is_folder=True)
                spoofed = self._make_item("outside", "Claude/Doc")
                client = Mock(spec=["get_meta_items", method])
                client.get_meta_items.return_value = [spoofed, root]
                with patch("remarkable_mcp.write_tools.get_rmapi", return_value=client):
                    result = await _call_tool(tool, {"document": "/Doc", **arguments})
                error = json.loads(result.content[0].text)["_error"]
                assert error["type"] == "document_not_found"
                assert not error.get("did_you_mean")
                getattr(client, method).assert_not_called()
            finally:
                self._cleanup()

    def test_root_path_destinations_and_suggestions_require_ancestry(self, monkeypatch):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.write_tools import _folder_suggestions, _resolve_parent_id

        monkeypatch.setenv("REMARKABLE_ROOT_PATH", "/Claude")
        root = self._make_item("root", "Claude", is_folder=True)
        spoofed = self._make_item("outside", "Claude/Archive", is_folder=True)
        outside_child = self._make_item("child", "Nested", parent="outside", is_folder=True)
        archive = self._make_item("archive", "Archive", parent="root", is_folder=True)
        collection = [spoofed, outside_child, root, archive]
        items_by_id = get_items_by_id(collection)

        assert _resolve_parent_id("/", items_by_id, collection) == "root"
        assert _resolve_parent_id("/Archive", items_by_id, collection) == "archive"
        assert _resolve_parent_id("/Archive/Nested", items_by_id, collection) is None
        assert _folder_suggestions(collection, items_by_id) == ["/Archive"]

    @pytest.mark.parametrize("root_state", ["unique", "missing", "ambiguous"])
    def test_root_path_resolves_nested_root_by_hierarchy(self, monkeypatch, root_state):
        from remarkable_mcp.api import get_items_by_id
        from remarkable_mcp.write_tools import _resolve_document, _resolve_parent_id

        monkeypatch.setenv("REMARKABLE_ROOT_PATH", "/Work/Claude")
        spoofed_root = self._make_item("outside", "Work/Claude", is_folder=True)
        outside_doc = self._make_item("out-doc", "Doc", parent="outside")
        work = self._make_item("work", "Work", is_folder=True)
        root = self._make_item("root", "Claude", parent="work", is_folder=True)
        doc = self._make_item("doc", "Doc", parent="root")
        collection = [spoofed_root, outside_doc, work, doc]
        if root_state != "missing":
            collection.append(root)
        if root_state == "ambiguous":
            collection.append(self._make_item("duplicate", "Claude", parent="work", is_folder=True))
        items_by_id = get_items_by_id(collection)

        expected_root = "root" if root_state == "unique" else None
        expected_doc = doc if root_state == "unique" else None
        assert _resolve_parent_id("/", items_by_id, collection) == expected_root
        assert _resolve_document("Doc", collection, items_by_id) is expected_doc


class TestConcurrentToolDispatch:
    """Regression: tool calls must not serialize on the event loop.

    Before the asyncio.to_thread fix, async tool handlers ran their blocking
    work (subprocess/SSH/requests/etc.) directly on the asyncio loop, so a
    second concurrent call_tool request was forced to wait for the first one
    to finish. This test simulates blocking I/O with time.sleep inside the
    mocked client and asserts that two concurrent calls overlap.
    """

    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_concurrent_browse_calls_overlap(self, mock_get_rmapi):
        import asyncio
        import time

        call_delay = 0.4

        def slow_get_meta_items():
            time.sleep(call_delay)
            return []

        mock_client = Mock()
        mock_client.get_meta_items.side_effect = slow_get_meta_items
        mock_get_rmapi.return_value = mock_client

        start = time.monotonic()
        results = await asyncio.gather(
            mcp.call_tool("remarkable_browse", {}),
            mcp.call_tool("remarkable_browse", {}),
        )
        elapsed = time.monotonic() - start

        assert len(results) == 2
        # Two concurrent calls should complete in well under 2x the per-call
        # delay; if they serialized we'd see ~2 * call_delay.
        assert elapsed < call_delay * 1.7, (
            f"Concurrent tool calls appear serialized: elapsed={elapsed:.2f}s "
            f"vs single-call delay={call_delay}s"
        )


class _FakeSyncStore:
    """In-memory sync v3/v4 store served through ``_http_request_with_retry``.

    ``conflicts`` makes that many root commits fail with HTTP 409, as if another
    client had committed first. ``lost_acks`` makes that many root commits
    apply and then answer HTTP 412, as when a retried PUT replays a commit whose
    first response was lost. ``folders`` maps a folder id to its parent id
    ("trash" for a deleted folder); each gets a real index and metadata blob.
    ``interleave`` is called on each conflict instead of bumping the generation,
    so a test can commit another writer's real change before the 409.
    """

    def __init__(self, conflicts=0, lost_acks=0, folders=None, interleave=None):
        import hashlib

        self.blobs = {}
        lines = []
        for folder_id, parent in (folders or {}).items():
            meta = json.dumps(
                {"type": "CollectionType", "visibleName": folder_id, "parent": parent}
            ).encode("utf-8")
            meta_hash = hashlib.sha256(meta).hexdigest()
            index = f"3\n{meta_hash}:0:{folder_id}.metadata:0:{len(meta)}\n".encode("utf-8")
            index_hash = hashlib.sha256(index).hexdigest()
            self.blobs.update({meta_hash: meta, index_hash: index})
            lines.append(f"{index_hash}:0:{folder_id}:1:{len(meta)}")
        total = sum(int(line.split(":")[4]) for line in lines)
        root_body = "\n".join(["4", f"0:.:{len(lines)}:{total}", *lines]) + "\n"
        self.root = hashlib.sha256(root_body.encode("utf-8")).hexdigest()
        self.blobs[self.root] = root_body.encode("utf-8")
        self.generation = 1
        self.conflicts = conflicts
        self.lost_acks = lost_acks
        self.interleave = interleave
        self.put_names = []
        self.committed_hashes = []

    def _response(self, status_code=200, json_data=None, content=b""):
        response = Mock()
        response.status_code = status_code
        response.ok = status_code < 400
        response.headers = {}
        response.content = content
        response.text = json.dumps(json_data) if json_data is not None else ""
        response.json.return_value = json_data
        response.raise_for_status = Mock()
        return response

    def __call__(self, method, url, **kwargs):
        from remarkable_mcp.sync import FILES_URL, ROOT_PUT_URL, ROOT_URL

        if url == ROOT_URL:
            return self._response(json_data={"hash": self.root, "generation": self.generation})
        if url == ROOT_PUT_URL:
            body = kwargs["json"]
            self.committed_hashes.append(body["hash"])
            if self.conflicts:
                self.conflicts -= 1
                if self.interleave:
                    self.interleave()
                else:
                    self.generation += 1
                return self._response(status_code=409)
            assert body["generation"] == self.generation
            self.root = body["hash"]
            self.generation += 1
            if self.lost_acks:
                self.lost_acks -= 1
                return self._response(status_code=412)
            return self._response(json_data={"hash": self.root, "generation": self.generation})
        if url.startswith(f"{FILES_URL}/"):
            blob_hash = url.rsplit("/", 1)[1]
            if method == "PUT":
                self.put_names.append(kwargs["headers"]["rm-filename"])
                self.blobs[blob_hash] = kwargs["data"]
                return self._response()
            return self._response(content=self.blobs[blob_hash])
        raise AssertionError(f"Unexpected request: {method} {url}")

    def root_lines(self):
        return self.blobs[self.root].decode("utf-8").strip().split("\n")

    def doc_blobs(self, doc_id):
        """Return ``{filename: bytes}`` for one document in the current root."""
        doc_line = next(line for line in self.root_lines() if f":{doc_id}:" in line)
        index = self.blobs[doc_line.split(":")[0]].decode("utf-8")
        files = [line.split(":") for line in index.strip().split("\n")[1:]]
        return {parts[2]: self.blobs[parts[0]] for parts in files}


class TestStyledTextPages:
    """page_rm_bytes maps Markdown line prefixes to native paragraph styles."""

    def _paragraph_entries(self, page_bytes, monkeypatch):
        """Return ``(text, style entry bytes as hex or None)`` per paragraph.

        rmscene drops what follows the format code and maps unknown codes to
        PLAIN, so the raw entry bytes are captured instead of its parsed style.
        """
        import io

        from rmscene import read_tree, scene_stream
        from rmscene.tagged_block_common import LwwValue
        from rmscene.text import TextDocument

        entries = {}

        def capture(stream):
            char_id = stream.data.read_crdt_id()
            timestamp = stream.read_id(1)
            with stream.read_subblock(2) as subblock:
                body = stream.data.read_bytes(subblock.size)
            entries[char_id] = body.hex()
            return char_id, LwwValue(timestamp, body[1])

        monkeypatch.setattr(scene_stream, "text_format_from_stream", capture)
        tree = read_tree(io.BytesIO(page_bytes))
        document = TextDocument.from_scene_item(tree.root_text)
        return [(str(p), entries.get(p.start_id)) for p in document.contents]

    def test_prefixes_become_paragraph_styles(self, monkeypatch):
        from remarkable_mcp import notebooks

        page = notebooks.page_rm_bytes(
            "# Title\n## Heading\n### Subheading\nBody\n- Point\n  - Sub-point\n"
            "* Star point\n1. First\n12. Twelfth\n- [ ] To do\n- [x] Done\n- [X] Also done"
        )

        # Entry bytes match a Paper Pro page styled on the device: "11" then the
        # format code, and for the larger heading two extra tagged fields.
        assert self._paragraph_entries(page, monkeypatch) == [
            ("Title", "1102"),
            ("Heading", "110321023403000000"),
            ("Subheading", "1103"),
            ("Body", None),
            ("Point", "1104"),
            ("Sub-point", "1105"),
            ("Star point", "1104"),
            ("First", "110a"),
            ("Twelfth", "110a"),
            ("To do", "1106"),
            ("Done", "1107"),
            ("Also done", "1107"),
        ]

    def test_body_first_line_keeps_plain_entry(self, monkeypatch):
        from remarkable_mcp import notebooks

        assert self._paragraph_entries(notebooks.page_rm_bytes("Body\n# Title"), monkeypatch) == [
            ("Body", "1101"),
            ("Title", "1102"),
        ]

    def test_number_without_dot_space_stays_body(self, monkeypatch):
        from remarkable_mcp import notebooks

        entries = self._paragraph_entries(
            notebooks.page_rm_bytes("2026 plan\n3.5 ratio"), monkeypatch
        )
        assert entries == [("2026 plan", "1101"), ("3.5 ratio", None)]

    def test_plain_text_bytes_are_unchanged(self):
        import io
        import uuid

        from rmscene import simple_text_document, write_blocks

        from remarkable_mcp import notebooks
        from remarkable_mcp.strokes import WRITE_VERSION

        author = uuid.uuid4()
        expected = io.BytesIO()
        write_blocks(
            expected,
            list(simple_text_document("Agenda\nFollow-ups", author_uuid=author)),
            options={"version": WRITE_VERSION},
        )

        assert notebooks.page_rm_bytes("Agenda\nFollow-ups", author_uuid=str(author)) == (
            expected.getvalue()
        )

    def test_styled_page_stays_drawable(self):
        from remarkable_mcp import notebooks, strokes

        page = notebooks.page_rm_bytes("# Title\n## Heading\n1. Item\n- [ ] To do")
        drawn = strokes.append_strokes(page, [{"points": [[0.1, 0.5], [0.9, 0.5]]}])

        # rmscene cannot re-encode the heading fields or the numbered code, so
        # the styled bytes must survive drawing untouched.
        assert drawn.startswith(page)
        assert len(drawn) > len(page)


class TestCloudCreateNotebook:
    """RemarkableClient.create_notebook against an in-memory sync store."""

    def _create(self, store, **kwargs):
        from remarkable_mcp.sync import RemarkableClient

        client = RemarkableClient(user_token="user-token")
        with (
            patch("remarkable_mcp.sync._http_request_with_retry", side_effect=store),
            patch("remarkable_mcp.sync.time.sleep"),
        ):
            created = client.create_notebook("Agenda", **kwargs)
        return client, created

    def test_uploads_notebook_blobs_and_root_entry(self):
        store = _FakeSyncStore(folders={"folder-1": ""})
        _, created = self._create(store, parent_id="folder-1")
        doc_id = created["document"].id
        page_id = created["page_id"]

        assert store.put_names == [
            f"{doc_id}.content",
            f"{doc_id}.metadata",
            f"{doc_id}/{page_id}.rm",
            f"{doc_id}.docSchema",
            "root.docSchema",
        ]
        doc_line = next(line for line in store.root_lines() if f":{doc_id}:" in line)
        assert doc_line.split(":")[3] == "3"
        assert created["document"].hash == doc_line.split(":")[0]

        index = store.blobs[created["document"].hash].decode("utf-8")
        entries = {line.split(":")[2]: line.split(":")[0] for line in index.strip().split("\n")[1:]}
        metadata = json.loads(store.blobs[entries[f"{doc_id}.metadata"]])
        assert metadata["type"] == "DocumentType"
        assert metadata["parent"] == "folder-1"
        assert metadata["version"] == 1
        assert metadata["metadatamodified"] is False
        assert metadata["modified"] is False
        assert metadata["synced"] is False
        content = json.loads(store.blobs[entries[f"{doc_id}.content"]])
        assert content["fileType"] == "notebook"
        assert [p["id"] for p in content["cPages"]["pages"]] == [page_id]
        assert store.blobs[entries[f"{doc_id}/{page_id}.rm"]].startswith(
            b"reMarkable .lines file, version=6"
        )

    def test_conflict_retry_republishes_same_document(self):
        from remarkable_mcp import notebooks

        store = _FakeSyncStore(conflicts=1)
        with patch.object(notebooks, "page_rm_bytes", wraps=notebooks.page_rm_bytes) as build:
            _, created = self._create(store, text="Agenda")
        doc_id = created["document"].id

        build.assert_called_once()
        assert len(store.committed_hashes) == 2
        assert store.committed_hashes[0] == store.committed_hashes[1]
        assert store.put_names.count(f"{doc_id}.docSchema") == 1
        assert store.put_names.count(f"{doc_id}/{created['page_id']}.rm") == 1
        assert store.put_names.count("root.docSchema") == 2
        assert sum(f":{doc_id}:" in line for line in store.root_lines()) == 1

    def test_replayed_commit_keeps_one_root_entry(self):
        store = _FakeSyncStore(lost_acks=1)
        _, created = self._create(store)
        doc_id = created["document"].id

        assert len(store.committed_hashes) == 2
        assert sum(f":{doc_id}:" in line for line in store.root_lines()) == 1
        assert store.root_lines()[1] == f"0:.:1:{store.root_lines()[2].split(':')[4]}"

    def test_missing_parent_aborts_before_commit(self):
        from remarkable_mcp.sync import CloudWriteError

        store = _FakeSyncStore()
        root_before = store.root

        with pytest.raises(CloudWriteError, match="folder-gone"):
            self._create(store, parent_id="folder-gone")

        assert store.committed_hashes == []
        assert store.root == root_before

    @pytest.mark.parametrize(
        "folders, parent_id",
        [
            ({"folder-1": "trash"}, "folder-1"),
            ({"folder-1": "trash", "folder-2": "folder-1"}, "folder-2"),
        ],
        ids=["trashed-parent", "trashed-ancestor"],
    )
    def test_trashed_parent_aborts_before_commit(self, folders, parent_id):
        from remarkable_mcp.sync import CloudWriteError

        store = _FakeSyncStore(folders=folders)
        root_before = store.root

        with pytest.raises(CloudWriteError, match="trash"):
            self._create(store, parent_id=parent_id)

        assert store.committed_hashes == []
        assert store.root == root_before

    def test_nested_live_parent_is_accepted(self):
        store = _FakeSyncStore(folders={"folder-1": "", "folder-2": "folder-1"})
        _, created = self._create(store, parent_id="folder-2")

        assert sum(f":{created['document'].id}:" in line for line in store.root_lines()) == 1

    @pytest.mark.asyncio
    async def test_remarkable_read_finds_seeded_text(self):
        store = _FakeSyncStore()
        client, _ = self._create(store, text="Agenda\nFollow-ups")

        with (
            patch("remarkable_mcp.sync._http_request_with_retry", side_effect=store),
            patch("remarkable_mcp.tools.get_rmapi", return_value=client),
        ):
            result = await _call_tool("remarkable_read", {"document": "Agenda"})

        data = json.loads(result.content[0].text)
        assert "_error" not in data, data
        assert "Follow-ups" in json.dumps(data)


_STROKE_A = {"points": [[0.1, 0.1], [0.4, 0.1]], "tool": "fineliner"}
_STROKE_B = {"points": [[0.2, 0.6], [0.7, 0.8]], "tool": "highlighter", "color": "yellow"}


def _page_lines(page_bytes):
    """Return the ``(item_id, line)`` pairs of every stroke on a ``.rm`` page."""
    import io

    from rmscene import read_blocks
    from rmscene.scene_stream import SceneLineItemBlock

    return [
        (b.item.item_id, b.item.value)
        for b in read_blocks(io.BytesIO(page_bytes))
        if isinstance(b, SceneLineItemBlock)
    ]


class TestCloudEditNotebook:
    """RemarkableClient.add_notebook_page / append_page_strokes against a sync store."""

    def _client(self):
        from remarkable_mcp.sync import RemarkableClient

        return RemarkableClient(user_token="user-token")

    def _run(self, store, action):
        with (
            patch("remarkable_mcp.sync._http_request_with_retry", side_effect=store),
            patch("remarkable_mcp.sync.time.sleep"),
        ):
            return action()

    def _seed(self, store):
        """Create a one-page notebook and return ``(doc_id, page_id)``."""
        created = self._run(store, lambda: self._client().create_notebook("Ideas"))
        store.put_names.clear()
        store.committed_hashes.clear()
        return created["document"].id, created["page_id"]

    def _seed_without_page_blob(self, store):
        """Create a notebook whose only page has no ``.rm`` blob yet."""
        from remarkable_mcp import notebooks as nb

        client = self._client()
        doc_id, page_id = nb.new_uuid(), nb.new_uuid()
        content = nb.new_notebook_content([page_id], nb.new_uuid())

        def create():
            files = [
                client._upload_file_blob(json.dumps(content).encode(), f"{doc_id}.content"),
                client._upload_file_blob(
                    json.dumps(client._new_document_metadata("Blank", "")).encode(),
                    f"{doc_id}.metadata",
                ),
            ]
            client._add_new_document(doc_id, files, "Blank", "DocumentType", "")

        self._run(store, create)
        store.put_names.clear()
        store.committed_hashes.clear()
        return doc_id, page_id

    def _pages(self, store, doc_id):
        content = json.loads(store.doc_blobs(doc_id)[f"{doc_id}.content"])
        return [p["id"] for p in content["cPages"]["pages"]]

    def test_add_page_uploads_new_page_and_content_only(self):
        import io

        from rmscene import read_blocks
        from rmscene.scene_stream import AuthorIdsBlock

        store = _FakeSyncStore()
        doc_id, first_page = self._seed(store)
        before = store.doc_blobs(doc_id)

        added = self._run(store, lambda: self._client().add_notebook_page(doc_id))
        page_id = added["page_id"]
        after = store.doc_blobs(doc_id)

        assert sorted(store.put_names) == sorted(
            [f"{doc_id}.content", f"{doc_id}/{page_id}.rm", f"{doc_id}.docSchema", "root.docSchema"]
        )
        assert added["page_index"] == 2
        assert added["total_pages"] == 2
        assert self._pages(store, doc_id) == [first_page, page_id]
        assert after[f"{doc_id}.metadata"] == before[f"{doc_id}.metadata"]
        assert after[f"{doc_id}/{first_page}.rm"] == before[f"{doc_id}/{first_page}.rm"]
        content = json.loads(after[f"{doc_id}.content"])
        author = content["cPages"]["uuids"][0]["first"]
        blocks = list(read_blocks(io.BytesIO(after[f"{doc_id}/{page_id}.rm"])))
        author_block = next(b for b in blocks if isinstance(b, AuthorIdsBlock))
        assert str(author_block.author_uuids[1]) == author

    def test_add_page_rejects_non_notebook_before_commit(self):
        store = _FakeSyncStore()
        client = self._client()
        doc_id = "pdf-doc"

        def create():
            files = [
                client._upload_file_blob(
                    json.dumps({"fileType": "pdf", "pages": ["p1"]}).encode(), f"{doc_id}.content"
                ),
                client._upload_file_blob(b"{}", f"{doc_id}.metadata"),
            ]
            client._add_new_document(doc_id, files, "Paper", "DocumentType", "")

        self._run(store, create)
        store.committed_hashes.clear()

        from remarkable_mcp.sync import NotANotebookError

        with pytest.raises(NotANotebookError, match="not a native notebook"):
            self._run(store, lambda: client.add_notebook_page(doc_id))
        assert store.committed_hashes == []

    def test_draw_appends_to_existing_page_bytes(self):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed(store)
        before = store.doc_blobs(doc_id)

        drawn = self._run(
            store, lambda: self._client().append_page_strokes(doc_id, page_id, [_STROKE_A])
        )
        after = store.doc_blobs(doc_id)
        page = after[f"{doc_id}/{page_id}.rm"]

        assert sorted(store.put_names) == sorted(
            [f"{doc_id}/{page_id}.rm", f"{doc_id}.docSchema", "root.docSchema"]
        )
        assert page.startswith(before[f"{doc_id}/{page_id}.rm"])
        assert len(_page_lines(page)) == 1
        assert after[f"{doc_id}.content"] == before[f"{doc_id}.content"]
        assert after[f"{doc_id}.metadata"] == before[f"{doc_id}.metadata"]
        assert drawn["created_overlay"] is False
        assert drawn["paper_size"] == [1404, 1872]

    def test_draw_seeds_a_page_without_blob(self):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed_without_page_blob(store)

        drawn = self._run(
            store, lambda: self._client().append_page_strokes(doc_id, page_id, [_STROKE_A])
        )

        page = store.doc_blobs(doc_id)[f"{doc_id}/{page_id}.rm"]
        assert page.startswith(b"reMarkable .lines file, version=6")
        assert len(_page_lines(page)) == 1
        assert drawn["created_overlay"] is True

    def test_draw_on_page_missing_from_content_aborts(self):
        from remarkable_mcp.sync import CloudWriteError

        store = _FakeSyncStore()
        doc_id, _ = self._seed(store)

        with pytest.raises(CloudWriteError, match="no longer"):
            self._run(
                store, lambda: self._client().append_page_strokes(doc_id, "gone", [_STROKE_A])
            )
        assert store.committed_hashes == []

    def _other_writer(self, store, doc_id, page_id, edit):
        """Return an ``interleave`` hook that commits another client's edit once."""

        def interleave():
            other = self._client()
            if edit == "draw":
                other.append_page_strokes(doc_id, page_id, [_STROKE_B])
            else:
                interleave.added = other.add_notebook_page(doc_id)["page_id"]

        return interleave

    @pytest.mark.parametrize("theirs", ["draw", "add_page"])
    @pytest.mark.parametrize("ours", ["draw", "add_page"])
    def test_conflict_rebuilds_on_the_winning_root(self, ours, theirs):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed(store)
        store.conflicts = 1
        store.interleave = self._other_writer(store, doc_id, page_id, theirs)
        client = self._client()

        if ours == "draw":
            self._run(store, lambda: client.append_page_strokes(doc_id, page_id, [_STROKE_A]))
        else:
            mine = self._run(store, lambda: client.add_notebook_page(doc_id))["page_id"]

        blobs = store.doc_blobs(doc_id)
        lines = [line for _, line in _page_lines(blobs[f"{doc_id}/{page_id}.rm"])]
        expected_lines = [ours, theirs].count("draw")
        assert len(lines) == expected_lines
        if ours == theirs == "draw":
            assert {line.tool.name for line in lines} == {"FINELINER_2", "HIGHLIGHTER_2"}
        pages = self._pages(store, doc_id)
        expected_pages = [page_id]
        if theirs == "add_page":
            expected_pages.append(store.interleave.added)
        if ours == "add_page":
            expected_pages.append(mine)
        assert pages == expected_pages
        assert all(f"{doc_id}/{p}.rm" in blobs for p in pages)

    def test_lost_ack_replay_draws_once(self):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed(store)
        store.lost_acks = 1

        drawn = self._run(
            store, lambda: self._client().append_page_strokes(doc_id, page_id, [_STROKE_A])
        )

        assert len(store.committed_hashes) == 2
        page = store.doc_blobs(doc_id)[f"{doc_id}/{page_id}.rm"]
        assert len(_page_lines(page)) == 1
        assert drawn["created_overlay"] is False

    def test_lost_ack_replay_adds_one_page(self):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed(store)
        store.lost_acks = 1

        added = self._run(store, lambda: self._client().add_notebook_page(doc_id))

        assert len(store.committed_hashes) == 2
        assert self._pages(store, doc_id) == [page_id, added["page_id"]]
        assert added["page_index"] == 2
        assert added["total_pages"] == 2

    def _seed_with_ink(self, store):
        doc_id, page_id = self._seed(store)
        self._run(
            store,
            lambda: self._client().append_page_strokes(doc_id, page_id, [_STROKE_A, _STROKE_B]),
        )
        store.put_names.clear()
        store.committed_hashes.clear()
        return doc_id, page_id

    def _page_text(self, store, doc_id, page_id, tmp_path):
        from remarkable_mcp.extract import extract_text_from_rm_file

        path = tmp_path / "page.rm"
        path.write_bytes(store.doc_blobs(doc_id)[f"{doc_id}/{page_id}.rm"])
        return extract_text_from_rm_file(path)

    @pytest.mark.parametrize(
        "region, remaining",
        [(None, 0), ([0.0, 0.0, 1.0, 0.3], 1)],
        ids=["whole-page", "region"],
    )
    def test_erase_rewrites_the_page_blob_only(self, region, remaining):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed_with_ink(store)
        before = store.doc_blobs(doc_id)

        erased = self._run(
            store, lambda: self._client().erase_page_strokes(doc_id, page_id, region)
        )
        after = store.doc_blobs(doc_id)

        assert erased == {"erased": 2 - remaining}
        assert sorted(store.put_names) == sorted(
            [f"{doc_id}/{page_id}.rm", f"{doc_id}.docSchema", "root.docSchema"]
        )
        assert len(_page_lines(after[f"{doc_id}/{page_id}.rm"])) == remaining
        assert after[f"{doc_id}.content"] == before[f"{doc_id}.content"]
        assert after[f"{doc_id}.metadata"] == before[f"{doc_id}.metadata"]

    @pytest.mark.parametrize("seed", ["no_match", "no_blob"])
    def test_erase_with_nothing_to_erase_keeps_the_page(self, seed):
        store = _FakeSyncStore()
        if seed == "no_blob":
            doc_id, page_id = self._seed_without_page_blob(store)
            region = None
        else:
            doc_id, page_id = self._seed_with_ink(store)
            region = [0.9, 0.0, 1.0, 0.05]
        before = store.doc_blobs(doc_id)

        erased = self._run(
            store, lambda: self._client().erase_page_strokes(doc_id, page_id, region)
        )

        assert erased == {"erased": 0}
        assert store.doc_blobs(doc_id) == before
        assert not any(name.endswith(".rm") for name in store.put_names)

    def test_set_text_replaces_text_and_keeps_ink(self, tmp_path):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed_with_ink(store)
        before = store.doc_blobs(doc_id)

        result = self._run(
            store, lambda: self._client().set_page_text(doc_id, page_id, "# Plan\n- Ship")
        )
        after = store.doc_blobs(doc_id)

        assert result == {"created_page": False, "detached_annotations": 0}
        assert self._page_text(store, doc_id, page_id, tmp_path) == ["# Plan", "- Ship"]
        assert len(_page_lines(after[f"{doc_id}/{page_id}.rm"])) == 2
        assert after[f"{doc_id}.content"] == before[f"{doc_id}.content"]

    def test_set_text_seeds_a_page_without_blob(self, tmp_path):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed_without_page_blob(store)

        result = self._run(store, lambda: self._client().set_page_text(doc_id, page_id, "Hi"))

        assert result == {"created_page": True, "detached_annotations": 0}
        assert self._page_text(store, doc_id, page_id, tmp_path) == ["Hi"]

    def test_set_text_rejects_non_notebook_before_upload(self):
        from remarkable_mcp.sync import NotANotebookError

        store = _FakeSyncStore()
        client = self._client()
        doc_id = "pdf-doc"

        def create():
            content = {"fileType": "pdf", "cPages": {"pages": [{"id": "p1"}]}}
            files = [
                client._upload_file_blob(json.dumps(content).encode(), f"{doc_id}.content"),
                client._upload_file_blob(b"{}", f"{doc_id}.metadata"),
            ]
            client._add_new_document(doc_id, files, "Paper", "DocumentType", "")

        self._run(store, create)
        store.put_names.clear()
        store.committed_hashes.clear()

        with pytest.raises(NotANotebookError, match="not a native notebook"):
            self._run(store, lambda: client.set_page_text(doc_id, "p1", "x"))
        assert store.committed_hashes == []
        assert store.put_names == []

    def test_set_text_on_page_missing_from_content_aborts(self):
        from remarkable_mcp.sync import CloudWriteError

        store = _FakeSyncStore()
        doc_id, _ = self._seed(store)

        with pytest.raises(CloudWriteError, match="no longer"):
            self._run(store, lambda: self._client().set_page_text(doc_id, "gone", "x"))
        assert store.committed_hashes == []

    def test_lost_ack_replay_sets_text_once(self):
        import io

        from rmscene import read_blocks
        from rmscene.scene_stream import RootTextBlock

        store = _FakeSyncStore()
        doc_id, page_id = self._seed(store)
        store.lost_acks = 1

        self._run(store, lambda: self._client().set_page_text(doc_id, page_id, "New"))

        assert len(store.committed_hashes) == 2
        page = store.doc_blobs(doc_id)[f"{doc_id}/{page_id}.rm"]
        text = next(b for b in read_blocks(io.BytesIO(page)) if isinstance(b, RootTextBlock))
        live = [i.value for i in text.value.items.sequence_items() if i.value]
        assert live == ["New"]

    @pytest.mark.parametrize("ours", ["erase", "set_text"])
    def test_conflict_rebuilds_page_edit_on_the_winning_root(self, ours, tmp_path):
        store = _FakeSyncStore()
        doc_id, page_id = self._seed(store)
        store.conflicts = 1
        store.interleave = self._other_writer(store, doc_id, page_id, "draw")
        client = self._client()

        if ours == "erase":
            self._run(store, lambda: client.erase_page_strokes(doc_id, page_id))
        else:
            self._run(store, lambda: client.set_page_text(doc_id, page_id, "Mine"))

        lines = _page_lines(store.doc_blobs(doc_id)[f"{doc_id}/{page_id}.rm"])
        if ours == "erase":
            assert lines == []
        else:
            assert [line.tool.name for _, line in lines] == ["HIGHLIGHTER_2"]
            assert self._page_text(store, doc_id, page_id, tmp_path) == ["Mine"]


class TestCloudAuthorDispatch:
    """remarkable_author routing on the cloud transport."""

    def _cloud_env(self):
        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env.pop("REMARKABLE_USE_USB_WEB", None)
        env.pop("REMARKABLE_READ_ONLY", None)
        return env

    def _cloud_client(self, collection=()):
        new_doc = Mock()
        new_doc.id = "doc-new"
        client = Mock(
            spec=[
                "get_meta_items",
                "create_notebook",
                "download_raw_file",
                "add_notebook_page",
                "append_page_strokes",
                "erase_page_strokes",
                "set_page_text",
            ]
        )
        client.get_meta_items.return_value = list(collection)
        client.create_notebook.return_value = {"document": new_doc, "page_id": "page-1"}
        client.download_raw_file.return_value = json.dumps(
            {"fileType": "notebook", "cPages": {"pages": [{"id": "p1"}, {"id": "p2"}]}}
        ).encode()
        client.add_notebook_page.return_value = {
            "page_id": "p3",
            "page_index": 3,
            "total_pages": 3,
        }
        client.append_page_strokes.return_value = {
            "created_overlay": False,
            "paper_size": [1620, 2160],
        }
        client.erase_page_strokes.return_value = {"erased": 3}
        client.set_page_text.return_value = {"created_page": False, "detached_annotations": 0}
        return client

    def _notebook(self):
        doc = Mock()
        doc.ID = "doc-1"
        doc.VissibleName = "Notes"
        doc.Parent = ""
        doc.is_folder = False
        return doc

    async def _author(self, client, arguments):
        with (
            patch.dict(os.environ, self._cloud_env(), clear=True),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
        ):
            result = await _call_tool("remarkable_author", arguments)
        return json.loads(result.content[0].text)

    @pytest.mark.asyncio
    async def test_create_document_uses_cloud_client(self):
        folder = Mock()
        folder.ID = "folder-1"
        folder.VissibleName = "Work"
        folder.Parent = ""
        folder.is_folder = True
        client = self._cloud_client([folder])

        with (
            patch.dict(os.environ, self._cloud_env(), clear=True),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
        ):
            result = await _call_tool(
                "remarkable_author",
                {"method": "create_document", "name": "Notes", "text": "Hi", "folder": "/Work"},
            )

        data = json.loads(result.content[0].text)
        client.create_notebook.assert_called_once_with("Notes", "folder-1", "Hi")
        assert data["created"] is True
        assert data["document_id"] == "doc-new"
        assert data["page_id"] == "page-1"
        assert data["has_text"] is True
        assert data["folder"] == "/Work"
        assert data["transport"] == "cloud"
        assert data["refresh_pending"] is False

    @pytest.mark.asyncio
    async def test_create_document_unknown_folder(self):
        client = self._cloud_client()

        with (
            patch.dict(os.environ, self._cloud_env(), clear=True),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
        ):
            result = await _call_tool(
                "remarkable_author",
                {"method": "create_document", "name": "Notes", "folder": "/Missing"},
            )

        data = json.loads(result.content[0].text)
        assert data["_error"]["type"] == "folder_not_found"
        client.create_notebook.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            "cloud_write_error",
            "http_error",
        ],
    )
    async def test_create_document_cloud_write_error_is_structured(self, error):
        from remarkable_mcp.sync import CloudWriteError

        client = self._cloud_client()
        client.create_notebook.side_effect = (
            CloudWriteError("Parent folder x is gone.")
            if error == "cloud_write_error"
            else requests.HTTPError("Parent folder x is gone.")
        )

        with (
            patch.dict(os.environ, self._cloud_env(), clear=True),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
        ):
            result = await _call_tool(
                "remarkable_author", {"method": "create_document", "name": "Notes"}
            )

        data = json.loads(result.content[0].text)
        assert data["_error"]["type"] == "create_document_failed"
        assert "Parent folder x is gone." in data["_error"]["message"]

    @pytest.mark.asyncio
    async def test_add_page_uses_cloud_client(self):
        client = self._cloud_client([self._notebook()])

        data = await self._author(client, {"method": "add_page", "document": "Notes"})

        client.add_notebook_page.assert_called_once_with("doc-1")
        assert data["added"] is True
        assert data["document"] == "Notes"
        assert data["page_added"] == 3
        assert data["total_pages"] == 3
        assert data["paper_size"] == [1404, 1872]
        assert data["transport"] == "cloud"
        assert data["refresh_pending"] is False

    @pytest.mark.asyncio
    async def test_draw_uses_cloud_client(self):
        client = self._cloud_client([self._notebook()])
        strokes = [{"points": [[0.1, 0.1], [0.2, 0.2]]}]

        data = await self._author(
            client,
            {
                "method": "draw",
                "document": "Notes",
                "page": 2,
                "strokes": strokes,
                "ui_submitted": True,
            },
        )

        client.append_page_strokes.assert_called_once_with("doc-1", "p2", strokes)
        assert data["written"] is True
        assert data["document"] == "Notes"
        assert data["page"] == 2
        assert data["total_pages"] == 2
        assert data["strokes_added"] == 1
        assert data["paper_size"] == [1620, 2160]
        assert data["file_type"] == "notebook"
        assert data["created_overlay"] is False
        assert data["writable"] is True
        assert data["ui_submitted"] is True
        assert data["transport"] == "cloud"
        assert data["refresh_pending"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("region", [None, [0.0, 0.0, 0.5, 0.5]])
    async def test_erase_uses_cloud_client(self, region):
        client = self._cloud_client([self._notebook()])
        arguments = {"method": "erase", "document": "Notes", "page": 2}
        if region is not None:
            arguments["region"] = region

        data = await self._author(client, arguments)

        client.erase_page_strokes.assert_called_once_with("doc-1", "p2", region)
        assert data["erased"] == 3
        assert data["document"] == "Notes"
        assert data["page"] == 2
        assert data["total_pages"] == 2
        assert data["transport"] == "cloud"
        assert data["refresh_pending"] is False
        assert "Erased 3 stroke(s)" in data["_hint"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text, verb", [("# Plan", "Replaced"), ("", "Removed")])
    async def test_set_text_uses_cloud_client(self, text, verb):
        client = self._cloud_client([self._notebook()])

        data = await self._author(
            client, {"method": "set_text", "document": "Notes", "page": 1, "text": text}
        )

        client.set_page_text.assert_called_once_with("doc-1", "p1", text)
        assert data["created_page"] is False
        assert data["detached_annotations"] == 0
        assert "annotation" not in data["_hint"]
        assert data["page"] == 1
        assert data["transport"] == "cloud"
        assert data["_hint"].startswith(f"{verb} the typed text of page 1")

    @pytest.mark.asyncio
    async def test_set_text_reports_detached_annotations(self):
        client = self._cloud_client([self._notebook()])
        client.set_page_text.return_value = {"created_page": False, "detached_annotations": 2}

        data = await self._author(
            client, {"method": "set_text", "document": "Notes", "page": 1, "text": "x"}
        )

        assert data["detached_annotations"] == 2
        assert "2 handwritten annotation(s)" in data["_hint"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "arguments",
        [
            {"method": "erase", "document": "Notes"},
            {"method": "erase", "page": 1},
            {"method": "set_text", "document": "Notes", "page": 1},
            {"method": "set_text", "document": "Notes", "text": "x"},
        ],
        ids=["erase-no-page", "erase-no-document", "set-text-no-text", "set-text-no-page"],
    )
    async def test_page_edit_missing_parameter(self, arguments):
        client = self._cloud_client([self._notebook()])

        data = await self._author(client, arguments)

        assert data["_error"]["type"] == "missing_parameter"
        client.erase_page_strokes.assert_not_called()
        client.set_page_text.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "arguments, content, error_type",
        [
            (
                {"method": "draw", "document": "Notes", "page": 3, "strokes": [_STROKE_A]},
                None,
                "page_out_of_range",
            ),
            (
                {"method": "erase", "document": "Notes", "page": 3},
                None,
                "page_out_of_range",
            ),
            (
                {"method": "set_text", "document": "Notes", "page": 0, "text": "x"},
                None,
                "page_out_of_range",
            ),
            (
                {"method": "draw", "document": "Notes", "page": 1, "strokes": [_STROKE_A]},
                b"{}",
                "no_pages",
            ),
            (
                {"method": "add_page", "document": "Missing"},
                None,
                "document_not_found",
            ),
        ],
        ids=[
            "page-out-of-range",
            "erase-page-out-of-range",
            "set-text-page-zero",
            "no-pages",
            "unknown-document",
        ],
    )
    async def test_page_method_rejected_before_write(self, arguments, content, error_type):
        client = self._cloud_client([self._notebook()])
        if content is not None:
            client.download_raw_file.return_value = content

        data = await self._author(client, arguments)

        assert data["_error"]["type"] == error_type
        client.add_notebook_page.assert_not_called()
        client.append_page_strokes.assert_not_called()
        client.erase_page_strokes.assert_not_called()
        client.set_page_text.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "arguments, client_method, error, error_type",
        [
            (
                {"method": "add_page", "document": "Notes"},
                "add_notebook_page",
                "cloud_write_error",
                "add_page_failed",
            ),
            (
                {"method": "add_page", "document": "Notes"},
                "add_notebook_page",
                "not_a_notebook",
                "not_a_notebook",
            ),
            (
                {"method": "add_page", "document": "Notes"},
                "add_notebook_page",
                "unreadable_blob",
                "add_page_failed",
            ),
            (
                {"method": "draw", "document": "Notes", "page": 1, "strokes": [_STROKE_A]},
                "append_page_strokes",
                "http_error",
                "stroke_write_failed",
            ),
            (
                {"method": "draw", "document": "Notes", "page": 1, "strokes": [_STROKE_A]},
                "append_page_strokes",
                "unreadable_blob",
                "stroke_write_failed",
            ),
            (
                {"method": "draw", "document": "Notes", "page": 1, "strokes": [_STROKE_A]},
                "append_page_strokes",
                "stroke_error",
                "stroke_write_failed",
            ),
            (
                {"method": "erase", "document": "Notes", "page": 1},
                "erase_page_strokes",
                "page_edit_error",
                "page_edit_failed",
            ),
            (
                {"method": "erase", "document": "Notes", "page": 1},
                "erase_page_strokes",
                "http_error",
                "page_edit_failed",
            ),
            (
                {"method": "set_text", "document": "Notes", "page": 1, "text": "x"},
                "set_page_text",
                "not_a_notebook",
                "not_a_notebook",
            ),
            (
                {"method": "set_text", "document": "Notes", "page": 1, "text": "x"},
                "set_page_text",
                "cloud_write_error",
                "page_edit_failed",
            ),
        ],
    )
    async def test_page_method_write_error_is_structured(
        self, arguments, client_method, error, error_type
    ):
        from remarkable_mcp.page_edit import PageEditError
        from remarkable_mcp.strokes import StrokeError
        from remarkable_mcp.sync import CloudWriteError, NotANotebookError

        client = self._cloud_client([self._notebook()])
        getattr(client, client_method).side_effect = {
            "page_edit_error": PageEditError("Page p1 is gone."),
            "cloud_write_error": CloudWriteError("Page p1 is gone."),
            "http_error": requests.HTTPError("Page p1 is gone."),
            "stroke_error": StrokeError("Page p1 is gone."),
            "not_a_notebook": NotANotebookError("Page p1 is gone."),
            # rmscene and the blob-index parser raise a plain ValueError on bytes
            # they cannot read.
            "unreadable_blob": ValueError("Page p1 is gone."),
        }[error]

        data = await self._author(client, arguments)

        assert data["_error"]["type"] == error_type
        assert "Page p1 is gone." in data["_error"]["message"]

    @pytest.mark.asyncio
    async def test_ssh_config_fallen_back_to_cloud_routes_to_cloud(self, monkeypatch):
        from remarkable_mcp import api

        monkeypatch.setattr(api, "_fell_back_to_cloud", True)
        client = self._cloud_client([self._notebook()])

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
        ):
            created = await _call_tool(
                "remarkable_author", {"method": "create_document", "name": "Notes"}
            )
            added = await _call_tool(
                "remarkable_author", {"method": "add_page", "document": "Notes"}
            )

        assert json.loads(created.content[0].text)["transport"] == "cloud"
        client.create_notebook.assert_called_once_with("Notes", "", "")
        assert json.loads(added.content[0].text)["transport"] == "cloud"
        client.add_notebook_page.assert_called_once_with("doc-1")


class TestCloudBlobCache:
    """Tests for the content-addressed blob cache in the cloud client."""

    def _response(self, *, content=b"", status=200):
        response = Mock()
        response.status_code = status
        response.content = content
        response.headers = {}
        response.raise_for_status = Mock()
        return response

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_get_file_caches_by_hash(self, mock_request):
        """A second fetch of the same hash is served from cache (no new request)."""
        from remarkable_mcp.sync import RemarkableClient

        mock_request.return_value = self._response(content=b"blob-bytes")
        client = RemarkableClient(user_token="user-token")

        first = client._get_file("hash-a", "a.docSchema")
        second = client._get_file("hash-a", "a.docSchema")

        assert first == b"blob-bytes"
        assert second == b"blob-bytes"
        assert mock_request.call_count == 1

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_different_hash_is_refetched(self, mock_request):
        """A changed document yields a new hash, which is fetched fresh.

        This is what makes the cache invalidation-safe: blobs are keyed by their
        content hash, so a modified document always produces a different key.
        """
        from remarkable_mcp.sync import RemarkableClient

        mock_request.side_effect = [
            self._response(content=b"old-content"),
            self._response(content=b"new-content"),
        ]
        client = RemarkableClient(user_token="user-token")

        assert client._get_file("hash-old", "doc.content") == b"old-content"
        assert client._get_file("hash-new", "doc.content") == b"new-content"
        assert mock_request.call_count == 2

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_cache_can_be_disabled(self, mock_request, monkeypatch):
        """REMARKABLE_DISABLE_CACHE forces every fetch to hit the network."""
        from remarkable_mcp.sync import RemarkableClient

        monkeypatch.setenv("REMARKABLE_DISABLE_CACHE", "1")
        mock_request.side_effect = [
            self._response(content=b"v1"),
            self._response(content=b"v1"),
        ]
        client = RemarkableClient(user_token="user-token")

        client._get_file("hash-a", "a.docSchema")
        client._get_file("hash-a", "a.docSchema")
        assert mock_request.call_count == 2

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_large_blobs_are_not_cached(self, mock_request, monkeypatch):
        """Blobs above the size threshold are streamed through, not cached."""
        from remarkable_mcp.sync import RemarkableClient

        monkeypatch.setenv("REMARKABLE_CACHE_MAX_BLOB", "8")
        big = b"x" * 64
        mock_request.side_effect = [
            self._response(content=big),
            self._response(content=big),
        ]
        client = RemarkableClient(user_token="user-token")

        client._get_file("hash-big", "big.bin")
        client._get_file("hash-big", "big.bin")
        assert mock_request.call_count == 2


class TestSessionPooling:
    """Tests for the thread-local pooled HTTP session seam."""

    def test_get_session_is_thread_local_and_reused(self):
        """The same thread reuses one pooled session across calls."""
        from remarkable_mcp import sync

        sync._thread_local.__dict__.pop("session", None)
        try:
            session_a = sync._get_session()
            session_b = sync._get_session()
            assert session_a is session_b
            assert session_a.adapters  # adapters mounted
        finally:
            sync._thread_local.__dict__.pop("session", None)

    def test_issue_request_uses_pooled_session(self):
        """_issue_request dispatches through the thread-local session."""
        from remarkable_mcp import sync

        fake_session = Mock()
        fake_session.request.return_value = "resp"
        with patch("remarkable_mcp.sync._get_session", return_value=fake_session):
            result = sync._issue_request("GET", "https://example.com", timeout=5)
        assert result == "resp"
        fake_session.request.assert_called_once_with("GET", "https://example.com", timeout=5)


class TestParallelDownload:
    """Tests for parallelized, order-stable cloud document downloads."""

    def _response(self, *, content=b""):
        response = Mock()
        response.status_code = 200
        response.content = content
        response.headers = {}
        response.raise_for_status = Mock()
        return response

    @patch("remarkable_mcp.sync._http_request_with_retry")
    def test_download_preserves_blob_order(self, mock_request):
        """Parallel fetches still assemble the zip in original blob order."""
        import io

        from remarkable_mcp.sync import Document, RemarkableClient

        doc_id = "doc-1"
        index = "3\n" + "".join(f"hash-{i}:0:{doc_id}/page-{i}.rm:0:5\n" for i in range(10))

        # Key responses by hash (the real client fetches FILES_URL/<hash>), so
        # the test is deterministic regardless of the order parallel workers run.
        def fake_request(method, url, **kwargs):
            blob_hash = url.rsplit("/", 1)[-1]
            if blob_hash == "doc-hash":
                return self._response(content=index.encode("utf-8"))
            idx = int(blob_hash.split("-")[1])
            return self._response(content=f"page-{idx}".encode("utf-8"))

        mock_request.side_effect = fake_request

        client = RemarkableClient(user_token="user-token")
        doc = Document(id=doc_id, hash="doc-hash", name="N", doc_type="DocumentType")
        payload = client.download(doc)

        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            names = zf.namelist()
            assert names == [f"{doc_id}/page-{i}.rm" for i in range(10)]
            for i in range(10):
                assert zf.read(f"{doc_id}/page-{i}.rm") == f"page-{i}".encode("utf-8")


class TestBackgroundLoaderSingleFetch:
    """Regression: the background loader must fetch the library exactly once."""

    @pytest.mark.asyncio
    async def test_loader_fetches_once_without_limit(self, monkeypatch):
        import asyncio

        import remarkable_mcp.resources as resources

        fake_client = Mock()
        fake_client.get_meta_items.return_value = [
            Mock(is_folder=False),
            Mock(is_folder=False),
            Mock(is_folder=True),
        ]

        monkeypatch.setattr("remarkable_mcp.api.get_rmapi", lambda: fake_client)
        monkeypatch.setattr("remarkable_mcp.api.get_items_by_id", lambda items: {})

        registered = []
        monkeypatch.setattr(
            resources,
            "_register_document",
            lambda client, doc, items_by_id, file_types=None, root="/": registered.append(doc),
        )

        await resources._load_documents_background(asyncio.Event())

        # Exactly one unbounded fetch (no growing per-batch limit -> no O(n^2)).
        fake_client.get_meta_items.assert_called_once_with()
        # Only the two non-folder documents are registered.
        assert len(registered) == 2


class TestCloudClientCache:
    """The cloud client must be cached per process (one token renewal)."""

    def test_environment_token_does_not_create_token_file(self, monkeypatch, tmp_path):
        import remarkable_mcp.api as api

        token = '{"devicetoken": "environment-token"}'
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("REMARKABLE_TOKEN", token)
        monkeypatch.setattr(api, "REMARKABLE_TOKEN", token)
        loader = Mock(return_value=Mock(name="cloud"))
        monkeypatch.setattr("remarkable_mcp.sync.load_client_from_token", loader)

        api.reset_client_cache()
        try:
            api._get_cloud_client()
            assert not (tmp_path / ".rmapi").exists()
            loader.assert_called_once_with(token)
        finally:
            api.reset_client_cache()

    def test_environment_token_does_not_overwrite_token_file(self, monkeypatch, tmp_path):
        import remarkable_mcp.api as api

        saved_token = '{"devicetoken": "saved-token"}'
        environment_token = '{"devicetoken": "environment-token"}'
        token_file = tmp_path / ".rmapi"
        token_file.write_text(saved_token)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("REMARKABLE_TOKEN", environment_token)
        monkeypatch.setattr(api, "REMARKABLE_TOKEN", environment_token)
        loader = Mock(return_value=Mock(name="cloud"))
        monkeypatch.setattr("remarkable_mcp.sync.load_client_from_token", loader)

        api.reset_client_cache()
        try:
            api._get_cloud_client()
            assert token_file.read_text() == saved_token
            loader.assert_called_once_with(environment_token)
        finally:
            api.reset_client_cache()

    def test_cloud_client_cached_and_resettable(self, monkeypatch, tmp_path):
        import remarkable_mcp.api as api

        # Force cloud mode and redirect HOME so we never touch the real ~/.rmapi.
        monkeypatch.setattr(api.Path, "home", classmethod(lambda cls: tmp_path))
        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", False)
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", False)
        monkeypatch.setattr(api, "REMARKABLE_TOKEN", '{"devicetoken": "d", "usertoken": "u"}')

        created = []

        def fake_loader(token_json):
            client = Mock(name=f"client-{len(created)}")
            created.append(client)
            return client

        monkeypatch.setattr("remarkable_mcp.sync.load_client_from_token", fake_loader)

        api.reset_client_cache()
        first = api.get_rmapi()
        second = api.get_rmapi()
        assert first is second
        assert len(created) == 1  # built only once

        # Resetting forces a rebuild (e.g. after re-registering a token).
        api.reset_client_cache()
        third = api.get_rmapi()
        assert third is not first
        assert len(created) == 2


class TestCloudStartupFallback:
    """USB/SSH selected but unreachable should fall back to cloud when a token exists."""

    @staticmethod
    def _device_client(reachable):
        client = Mock(name="device")
        client.check_connection = Mock(return_value=reachable)
        return client

    def _setup_cloud(self, monkeypatch, tmp_path, token):
        """Redirect HOME, set the cloud token, and stub the cloud client loader."""
        import remarkable_mcp.api as api

        monkeypatch.setattr(api.Path, "home", classmethod(lambda cls: tmp_path))
        monkeypatch.setattr(api, "REMARKABLE_TOKEN", token)
        cloud = Mock(name="cloud")
        monkeypatch.setattr("remarkable_mcp.sync.load_client_from_token", lambda token_json: cloud)
        return api, cloud

    def test_usb_unreachable_falls_back_to_cloud(self, monkeypatch, tmp_path):
        api, cloud = self._setup_cloud(monkeypatch, tmp_path, '{"devicetoken": "d"}')
        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", True)
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", False)
        monkeypatch.setattr(api, "REMARKABLE_DISABLE_CLOUD_FALLBACK", False)

        device = self._device_client(reachable=False)
        creations = []

        def factory():
            creations.append(1)
            return device

        monkeypatch.setattr("remarkable_mcp.usb_web.create_usb_web_client", factory)

        api.reset_client_cache()
        try:
            result = api.get_rmapi()
            assert result is cloud
            assert api.get_active_transport() == "cloud"
            # Resolution is cached: the device is probed once, later calls return
            # the cloud client directly without re-probing.
            assert api.get_rmapi() is cloud
            assert len(creations) == 1
            device.check_connection.assert_called_once()
        finally:
            api.reset_client_cache()

    def test_ssh_unreachable_falls_back_to_cloud_via_file_token(self, monkeypatch, tmp_path):
        # Token available via ~/.rmapi file rather than the env var.
        api, cloud = self._setup_cloud(monkeypatch, tmp_path, None)
        (tmp_path / ".rmapi").write_text('{"devicetoken": "d"}')
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", True)
        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", False)
        monkeypatch.setattr(api, "REMARKABLE_DISABLE_CLOUD_FALLBACK", False)

        device = self._device_client(reachable=False)
        monkeypatch.setattr("remarkable_mcp.ssh.create_ssh_client", lambda: device)

        api.reset_client_cache()
        try:
            assert api.get_rmapi() is cloud
            assert api.get_active_transport() == "cloud"
        finally:
            api.reset_client_cache()

    def test_device_reachable_no_fallback(self, monkeypatch, tmp_path):
        api, cloud = self._setup_cloud(monkeypatch, tmp_path, '{"devicetoken": "d"}')
        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", True)
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", False)
        monkeypatch.setattr(api, "REMARKABLE_DISABLE_CLOUD_FALLBACK", False)

        device = self._device_client(reachable=True)
        monkeypatch.setattr("remarkable_mcp.usb_web.create_usb_web_client", lambda: device)

        api.reset_client_cache()
        try:
            assert api.get_rmapi() is device
            assert api.get_active_transport() == "usb-web"
        finally:
            api.reset_client_cache()

    def test_no_token_no_fallback_returns_device(self, monkeypatch, tmp_path):
        # No env token and an empty HOME => no cloud token => cannot fall back.
        api, cloud = self._setup_cloud(monkeypatch, tmp_path, None)
        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", True)
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", False)
        monkeypatch.setattr(api, "REMARKABLE_DISABLE_CLOUD_FALLBACK", False)

        device = self._device_client(reachable=False)
        monkeypatch.setattr("remarkable_mcp.usb_web.create_usb_web_client", lambda: device)

        api.reset_client_cache()
        try:
            # Keep one dispatcher/client so bounded wake retries cannot create
            # independent queues on every tool call.
            assert api.get_rmapi() is device
            assert api.get_rmapi() is device
            device.check_connection.assert_called_once()
            assert api.get_active_transport() == "usb-web"
        finally:
            api.reset_client_cache()

    def test_fallback_disabled_returns_device(self, monkeypatch, tmp_path):
        api, cloud = self._setup_cloud(monkeypatch, tmp_path, '{"devicetoken": "d"}')
        monkeypatch.setattr(api, "REMARKABLE_USE_SSH", True)
        monkeypatch.setattr(api, "REMARKABLE_USE_USB_WEB", False)
        monkeypatch.setattr(api, "REMARKABLE_DISABLE_CLOUD_FALLBACK", True)

        device = self._device_client(reachable=False)
        monkeypatch.setattr("remarkable_mcp.ssh.create_ssh_client", lambda: device)

        api.reset_client_cache()
        try:
            assert api.get_rmapi() is device
            assert api.get_active_transport() == "ssh"
        finally:
            api.reset_client_cache()


class TestSSHCacheConcurrency:
    """Startup resource loading must not duplicate or overlap SSH scans."""

    class AttemptLock:
        def __init__(self):
            self._lock = threading.RLock()
            self._counter_lock = threading.Lock()
            self.acquisitions = 0
            self.second_attempted = threading.Event()

        def __enter__(self):
            with self._counter_lock:
                self.acquisitions += 1
                if self.acquisitions == 2:
                    self.second_attempted.set()
            self._lock.acquire()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self._lock.release()

    def test_metadata_load_is_single_flight(self):
        from remarkable_mcp.ssh import SSHClient

        client = SSHClient()
        lock = self.AttemptLock()
        client._metadata_lock = lock
        first_started = threading.Event()
        release_first = threading.Event()
        call_count = 0
        count_lock = threading.Lock()

        def fake_command(command, timeout=30):
            nonlocal call_count
            assert "*.metadata" in command
            assert 'echo; echo "===FILE===' in command
            with count_lock:
                call_count += 1
            first_started.set()
            assert release_first.wait(2)
            return '===FILE===doc-1\n{"visibleName":"One","type":"DocumentType","parent":""}\n'

        client._ssh_command = fake_command
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(client.get_meta_items)
            assert first_started.wait(1)
            second = executor.submit(client.get_meta_items)
            assert lock.second_attempted.wait(1)
            release_first.set()
            assert [doc.id for doc in first.result(timeout=2)] == ["doc-1"]
            assert [doc.id for doc in second.result(timeout=2)] == ["doc-1"]

        assert call_count == 1

    def test_empty_metadata_result_is_cached(self):
        from remarkable_mcp.ssh import SSHClient

        client = SSHClient()
        call_count = 0

        def fake_command(command, timeout=30):
            nonlocal call_count
            call_count += 1
            return ""

        client._ssh_command = fake_command

        assert client.get_meta_items() == []
        assert client.get_meta_items() == []
        assert client.get_doc("missing") is None
        assert call_count == 1

    def test_file_type_reader_waits_for_batch_preload(self):
        from remarkable_mcp.ssh import Document, SSHClient

        client = SSHClient()
        lock = self.AttemptLock()
        client._file_type_lock = lock
        preload_started = threading.Event()
        release_preload = threading.Event()
        individual_downloads = 0

        def fake_command(command, timeout=30):
            assert "*.content" in command
            assert 'echo; echo "===FILE===' in command
            preload_started.set()
            assert release_preload.wait(2)
            return '===FILE===doc-1\n{"fileType":"pdf"}\n'

        def fake_download(remote_path, timeout=60):
            nonlocal individual_downloads
            individual_downloads += 1
            return b'{"fileType":"pdf"}'

        client._ssh_command = fake_command
        client._scp_download = fake_download
        doc = Document(id="doc-1", hash="doc-1", name="One", doc_type="DocumentType")

        with ThreadPoolExecutor(max_workers=2) as executor:
            preload = executor.submit(client.get_all_file_types)
            assert preload_started.wait(1)
            reader = executor.submit(client.get_file_type, doc)
            assert lock.second_attempted.wait(1)
            assert not reader.done()
            release_preload.set()
            assert preload.result(timeout=2) == {"doc-1": "pdf"}
            assert reader.result(timeout=2) == "pdf"

        assert individual_downloads == 0

    def test_failed_file_type_preload_remains_retryable(self):
        from remarkable_mcp.ssh import SSHClient

        client = SSHClient()
        attempts = 0

        def fake_command(command, timeout=30):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient SSH failure")
            return '===FILE===doc-1\n{"fileType":"pdf"}\n'

        client._ssh_command = fake_command

        assert client.get_all_file_types() == {}
        assert client._file_type_cache is None
        assert client.get_all_file_types() == {"doc-1": "pdf"}
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_cached_metadata_bypasses_busy_dispatcher(self):
        import asyncio

        from remarkable_mcp.ssh import Document, SSHClient

        client = SSHClient()
        doc = Document(id="doc-1", hash="doc-1", name="One", doc_type="DocumentType")
        client._documents = [doc]
        client._documents_by_id = {doc.ID: doc}
        client._metadata_loaded_all = True
        started = threading.Event()
        release = threading.Event()
        blocking = client._dispatcher.submit(
            "file-type-preload",
            lambda: (started.set(), release.wait(2)),
        )
        try:
            assert started.wait(1)
            result = await asyncio.wait_for(
                client.run_method_async(client.get_meta_items),
                timeout=0.2,
            )
            assert result == [doc]
        finally:
            release.set()
            blocking.future.result(timeout=2)
            client.close()

    def test_stale_metadata_fill_cannot_repopulate_after_invalidation(self):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import _invalidate_client_cache

        client = SSHClient()
        load_started = threading.Event()
        release_load = threading.Event()

        def fake_command(command, timeout=30):
            load_started.set()
            assert release_load.wait(2)
            return '===FILE===doc-1\n{"visibleName":"One","type":"DocumentType","parent":""}\n'

        client._ssh_command = fake_command
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                load = executor.submit(client.get_meta_items)
                assert load_started.wait(1)
                _invalidate_client_cache(client)
                release_load.set()
                assert [doc.ID for doc in load.result(timeout=2)] == ["doc-1"]
            assert client._documents == []
            assert client._metadata_loaded_all is False
        finally:
            client.close()

    def test_file_type_preload_serializes_other_ssh_io(self):
        import time

        from remarkable_mcp.ssh import Document, SSHClient

        client = SSHClient()
        preload_started = threading.Event()
        release_preload = threading.Event()

        def fake_command(command, timeout):
            if "*.content" in command:
                preload_started.set()
                assert release_preload.wait(2)
                return '===FILE===doc-1\n{"fileType":"pdf"}\n'
            return ""

        client._ssh_command_unlocked = fake_command
        client._scp_download_unlocked = lambda remote_path, timeout: b"%PDF"
        doc = Document(id="doc-1", hash="doc-1", name="One", doc_type="DocumentType")

        with ThreadPoolExecutor(max_workers=2) as executor:
            preload = executor.submit(client.get_all_file_types)
            assert preload_started.wait(1)
            download = executor.submit(client.download_raw_file, doc, "pdf")
            deadline = time.monotonic() + 1
            while client.reliability_status()["operations"]["queue_depth"] < 1:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert not download.done()
            release_preload.set()
            assert preload.result(timeout=2) == {"doc-1": "pdf"}
            assert download.result(timeout=2) == b"%PDF"

    def test_upload_serializes_with_file_type_preload(self, monkeypatch, tmp_path):
        import time

        from remarkable_mcp.ssh import SSHClient

        client = SSHClient()
        preload_started = threading.Event()
        release_preload = threading.Event()

        def fake_command(command, timeout):
            preload_started.set()
            assert release_preload.wait(2)
            return '===FILE===doc-1\n{"fileType":"pdf"}\n'

        monkeypatch.setattr(client, "_upload_file_unlocked", lambda *args: None)
        client._ssh_command_unlocked = fake_command
        local = tmp_path / "upload.pdf"
        local.write_bytes(b"%PDF")

        with ThreadPoolExecutor(max_workers=2) as executor:
            preload = executor.submit(client.get_all_file_types)
            assert preload_started.wait(1)
            upload = executor.submit(
                client._upload_file,
                str(local),
                "/home/root/upload.pdf",
            )
            deadline = time.monotonic() + 1
            while client.reliability_status()["operations"]["queue_depth"] < 1:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert not upload.done()
            release_preload.set()
            assert preload.result(timeout=2) == {"doc-1": "pdf"}
            assert upload.result(timeout=2) is None


class TestOperationDispatcher:
    def test_fifo_order_and_single_concurrency(self):
        from remarkable_mcp.operation_queue import OperationDispatcher

        dispatcher = OperationDispatcher(name="test", max_concurrency=1)
        first_started = threading.Event()
        release_first = threading.Event()
        order = []
        active = 0
        max_active = 0
        lock = threading.Lock()

        def operation(value):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                order.append(value)
            if value == 1:
                first_started.set()
                assert release_first.wait(2)
            with lock:
                active -= 1
            return value

        try:
            jobs = [
                dispatcher.submit(str(value), lambda value=value: operation(value))
                for value in range(1, 4)
            ]
            assert first_started.wait(1)
            release_first.set()
            assert [job.future.result(timeout=2) for job in jobs] == [1, 2, 3]
            assert order == [1, 2, 3]
            assert max_active == 1
        finally:
            dispatcher.close()

    def test_cancelled_queued_job_never_runs(self):
        from remarkable_mcp.operation_queue import (
            OperationCancelled,
            OperationDispatcher,
        )

        dispatcher = OperationDispatcher(name="test", max_concurrency=1)
        first_started = threading.Event()
        release_first = threading.Event()
        ran_second = False

        def first():
            first_started.set()
            assert release_first.wait(2)

        def second():
            nonlocal ran_second
            ran_second = True

        try:
            first_job = dispatcher.submit("first", first)
            assert first_started.wait(1)
            second_job = dispatcher.submit("second", second)
            dispatcher.cancel(second_job)
            release_first.set()
            first_job.future.result(timeout=2)
            with pytest.raises(OperationCancelled):
                second_job.future.result(timeout=2)
            assert ran_second is False
        finally:
            dispatcher.close()

    @pytest.mark.asyncio
    async def test_async_queued_cancellation_reports_not_started(self):
        import asyncio
        import time

        from remarkable_mcp.operation_queue import OperationDispatcher

        dispatcher = OperationDispatcher(name="test", max_concurrency=1)
        first_started = threading.Event()
        release_first = threading.Event()
        ran_second = False

        def first():
            first_started.set()
            assert release_first.wait(2)

        def second():
            nonlocal ran_second
            ran_second = True

        try:
            first_job = dispatcher.submit("first", first)
            assert first_started.wait(1)
            task = asyncio.create_task(dispatcher.call_async("second", second))
            deadline = time.monotonic() + 1
            while dispatcher.diagnostics()["queue_depth"] < 1:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0)
            release_first.set()
            first_job.future.result(timeout=2)
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ran_second is False
        finally:
            dispatcher.close()

    def test_close_cancels_queued_job_without_starting_it(self):
        from remarkable_mcp.operation_queue import (
            OperationDispatcher,
            OperationQueueClosed,
        )

        dispatcher = OperationDispatcher(name="test", max_concurrency=1)
        first_started = threading.Event()
        release_first = threading.Event()
        ran_second = False

        def first():
            first_started.set()
            assert release_first.wait(2)

        def second():
            nonlocal ran_second
            ran_second = True

        first_job = dispatcher.submit("first", first)
        assert first_started.wait(1)
        second_job = dispatcher.submit("second", second)
        closer = threading.Thread(target=lambda: dispatcher.close(timeout=1))
        closer.start()
        try:
            with pytest.raises(OperationQueueClosed):
                second_job.future.result(timeout=1)
            assert ran_second is False
            release_first.set()
            first_job.future.result(timeout=1)
            closer.join(1)
            assert not closer.is_alive()
        finally:
            release_first.set()
            closer.join(1)
            dispatcher.close(timeout=1)


class TestSSHReliabilityPolicy:
    @pytest.mark.parametrize(
        ("stderr", "expected"),
        [
            (
                b"ssh: connect to host 10.11.99.1 port 22: Connection refused\n",
                "connection_refused",
            ),
            (b"ssh: connect to host rm port 22: Connection timed out\n", "connection_timeout"),
            (b"ssh: connect to host rm port 22: No route to host\n", "network_unreachable"),
            (b"Connection timed out during banner exchange\n", "banner_timeout"),
            (b"Permission denied (publickey).\n", None),
            (b"Connection reset by peer\n", None),
        ],
    )
    def test_pre_execution_classifier(self, stderr, expected):
        from remarkable_mcp.ssh_reliability import classify_pre_execution_failure

        assert (
            classify_pre_execution_failure(
                255,
                b"",
                stderr,
                execution_marker=b"started",
            )
            == expected
        )

    def test_execution_marker_forbids_retry(self):
        from remarkable_mcp.ssh_reliability import classify_pre_execution_failure

        assert (
            classify_pre_execution_failure(
                255,
                b"",
                b"started\nssh: connect to host rm port 22: Connection refused\n",
                execution_marker=b"started",
            )
            is None
        )

    def test_successful_process_wins_cancellation_race(self):
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh import SSHClient

        client = SSHClient()
        try:
            assert (
                client._cancelled_process_failure(
                    "write",
                    0,
                    ssh_mod._REMOTE_EXECUTION_MARKER + b"\n",
                )
                is None
            )
        finally:
            client.close()

    def test_pre_execution_failure_retries_then_succeeds(self, monkeypatch):
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh import SSHClient

        class Process:
            def __init__(self, returncode, stdout, stderr):
                self.returncode = returncode
                self.output = (stdout, stderr)

            def communicate(self, timeout=None):
                return self.output

            def poll(self):
                return self.returncode

        processes = iter(
            [
                Process(
                    255,
                    b"",
                    b"ssh: connect to host 10.11.99.1 port 22: Connection refused\n",
                ),
                Process(0, b"ok\n", b"__REMARKABLE_MCP_REMOTE_STARTED__\n"),
            ]
        )
        monkeypatch.setenv("REMARKABLE_SSH_BACKOFF_INITIAL", "0")
        monkeypatch.setenv("REMARKABLE_SSH_MAX_ATTEMPTS", "3")
        monkeypatch.setattr(ssh_mod.subprocess, "Popen", lambda *args, **kwargs: next(processes))
        client = SSHClient()
        try:
            assert client._ssh_command("echo ok") == "ok\n"
            status = client.reliability_status()["operations"]
            assert status["pre_execution_retries"] == 1
            assert status["last_connection_failure"] == "connection_refused"
        finally:
            client.close()

    def test_ambiguous_exit_is_not_retried(self, monkeypatch):
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.ssh_reliability import SSHExecutionUnknownError

        class Process:
            returncode = 255

            def communicate(self, timeout=None):
                return b"", b"Connection reset by peer\n"

            def poll(self):
                return self.returncode

        calls = 0

        def popen(*args, **kwargs):
            nonlocal calls
            calls += 1
            return Process()

        monkeypatch.setenv("REMARKABLE_SSH_BACKOFF_INITIAL", "0")
        monkeypatch.setattr(ssh_mod.subprocess, "Popen", popen)
        client = SSHClient()
        try:
            with pytest.raises(SSHExecutionUnknownError):
                client._ssh_command("touch /tmp/test")
            assert calls == 1
        finally:
            client.close()

    @pytest.mark.asyncio
    async def test_cancellation_interrupts_retry_backoff(self, monkeypatch):
        import asyncio
        import time

        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh import SSHClient

        class Process:
            returncode = 255

            def communicate(self, timeout=None):
                return (
                    b"",
                    b"ssh: connect to host 10.11.99.1 port 22: Connection refused\n",
                )

            def poll(self):
                return self.returncode

        calls = 0

        def popen(*args, **kwargs):
            nonlocal calls
            calls += 1
            return Process()

        monkeypatch.setenv("REMARKABLE_SSH_BACKOFF_INITIAL", "30")
        monkeypatch.setenv("REMARKABLE_SSH_BACKOFF_MAX", "30")
        monkeypatch.setenv("REMARKABLE_SSH_WAKE_GRACE", "60")
        monkeypatch.setattr(ssh_mod.subprocess, "Popen", popen)
        client = SSHClient()
        started = time.monotonic()
        task = asyncio.create_task(
            client.run_operation_async(
                "connection-check",
                lambda: client._ssh_command_unlocked("echo ok", 30),
            )
        )
        try:
            deadline = time.monotonic() + 1
            while client.reliability_status()["operations"]["pre_execution_retries"] < 1:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
            assert time.monotonic() - started < 1
            assert calls == 1
        finally:
            client.close()


class TestSSHRefreshCoordinator:
    def test_uncancel_helper_is_python_310_compatible(self):
        from remarkable_mcp.ssh_reliability import _uncancel_current_task

        with patch("remarkable_mcp.ssh_reliability.asyncio.current_task", return_value=object()):
            _uncancel_current_task()

    @pytest.mark.asyncio
    async def test_concurrent_writes_share_one_refresh(self, monkeypatch):
        import asyncio

        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        monkeypatch.setenv("REMARKABLE_SSH_REFRESH_DEBOUNCE", "0.01")
        coordinator = SSHRefreshCoordinator()
        all_started = asyncio.Event()
        started = 0
        refreshes = 0

        async def mutation(value):
            nonlocal started
            started += 1
            if started == 3:
                all_started.set()
            await all_started.wait()
            return value

        async def refresh():
            nonlocal refreshes
            refreshes += 1

        results = await asyncio.gather(
            *(
                coordinator.run_write(
                    lambda value=value: mutation(value),
                    refresh,
                    deferred=False,
                    persisted=lambda result: result > 0,
                )
                for value in range(1, 4)
            )
        )
        assert [result for result, refreshed in results] == [1, 2, 3]
        assert all(refreshed for result, refreshed in results)
        assert refreshes == 1

    @pytest.mark.asyncio
    async def test_deferred_write_stays_pending_without_refresh(self):
        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        coordinator = SSHRefreshCoordinator()
        refreshes = 0

        async def refresh():
            nonlocal refreshes
            refreshes += 1

        result, refreshed = await coordinator.run_write(
            lambda: _async_value("saved"),
            refresh,
            deferred=True,
            persisted=lambda value: value == "saved",
        )
        assert result == "saved"
        assert refreshed is False
        assert refreshes == 0
        assert coordinator.diagnostics()["deferred_dirty"] is True

    @pytest.mark.asyncio
    async def test_ambiguous_deferred_write_retains_recovery_refresh(self):
        from remarkable_mcp.ssh_reliability import (
            SSHExecutionUnknownError,
            SSHRefreshCoordinator,
        )

        coordinator = SSHRefreshCoordinator()
        refresh = AsyncMock()
        assert await coordinator.refresh_explicit(refresh) is True
        refresh.reset_mock()

        async def ambiguous_mutation():
            raise SSHExecutionUnknownError("remote execution may have started")

        with pytest.raises(SSHExecutionUnknownError):
            await coordinator.run_write(
                ambiguous_mutation,
                refresh,
                deferred=True,
                persisted=lambda result: True,
            )

        assert coordinator.diagnostics()["deferred_dirty"] is True
        assert await coordinator.refresh_explicit(refresh) is True
        refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pre_execution_deferred_failure_does_not_require_refresh(self):
        from remarkable_mcp.ssh_reliability import (
            SSHPreExecutionError,
            SSHRefreshCoordinator,
        )

        coordinator = SSHRefreshCoordinator()
        refresh = AsyncMock()
        assert await coordinator.refresh_explicit(refresh) is True
        refresh.reset_mock()

        async def unavailable_mutation():
            raise SSHPreExecutionError(
                "connection refused",
                reason="connection_refused",
                attempts=1,
                elapsed=0.1,
            )

        with pytest.raises(SSHPreExecutionError):
            await coordinator.run_write(
                unavailable_mutation,
                refresh,
                deferred=True,
                persisted=lambda result: True,
            )

        assert coordinator.diagnostics()["deferred_dirty"] is False
        assert await coordinator.refresh_explicit(refresh) is False
        refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancel_dirty_is_cumulative_across_multi_step_operation(self):
        import asyncio

        from remarkable_mcp.operation_queue import OperationDispatcher
        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        dispatcher = OperationDispatcher(name="cumulative-dirty")
        coordinator = SSHRefreshCoordinator()
        first_step_done = threading.Event()

        def mutation():
            dispatcher.set_current_cancel_dirty(True)
            first_step_done.set()
            while not dispatcher.current_cancel_event().wait(0.01):
                pass
            dispatcher.set_current_cancel_dirty(False)
            return "cancelled"

        task = asyncio.create_task(
            coordinator.run_write(
                lambda: dispatcher.call_async("multi-step-write", mutation),
                lambda: _async_value(None),
                deferred=True,
                persisted=lambda result: result == "saved",
            )
        )
        try:
            assert await asyncio.to_thread(first_step_done.wait, 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert coordinator.diagnostics()["deferred_dirty"] is True
        finally:
            dispatcher.close()

    @pytest.mark.asyncio
    async def test_partial_error_response_retains_pending_refresh(self):
        from remarkable_mcp.operation_queue import OperationDispatcher
        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        dispatcher = OperationDispatcher(name="partial-error")
        coordinator = SSHRefreshCoordinator()

        def mutation():
            dispatcher.set_current_cancel_dirty(True)
            return "error response"

        try:
            result, refreshed = await coordinator.run_write(
                lambda: dispatcher.call_async("partial-write", mutation),
                lambda: _async_value(None),
                deferred=True,
                persisted=lambda response: False,
            )
        finally:
            dispatcher.close()

        assert result == "error response"
        assert refreshed is False
        assert coordinator.diagnostics()["deferred_dirty"] is True

    @pytest.mark.asyncio
    async def test_refresh_failure_retains_dirty_state_for_explicit_recovery(self):
        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        coordinator = SSHRefreshCoordinator()

        async def failed_refresh():
            raise RuntimeError("tablet disconnected")

        with pytest.raises(RuntimeError, match="tablet disconnected"):
            await coordinator.run_write(
                lambda: _async_value("saved"),
                failed_refresh,
                deferred=False,
                persisted=lambda value: value == "saved",
            )
        status = coordinator.diagnostics()
        assert status["deferred_dirty"] is True
        assert status["last_error"] == "RuntimeError: tablet disconnected"

        assert await coordinator.refresh_explicit(lambda: _async_value(None)) is True
        status = coordinator.diagnostics()
        assert status["deferred_dirty"] is False
        assert status["last_error"] is None

    @pytest.mark.asyncio
    async def test_first_explicit_refresh_treats_process_state_as_unknown(self):
        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        coordinator = SSHRefreshCoordinator()
        refresh = AsyncMock()

        assert await coordinator.refresh_explicit(refresh) is True
        refresh.assert_awaited_once()
        status = coordinator.diagnostics()
        assert status["pending_state_known"] is True
        assert status["deferred_dirty"] is False

        assert await coordinator.refresh_explicit(refresh) is False
        refresh.assert_awaited_once()
        assert coordinator.diagnostics()["refreshes"] == 1

    @pytest.mark.asyncio
    async def test_deferred_write_during_refresh_keeps_new_epoch_pending(self):
        import asyncio

        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        coordinator = SSHRefreshCoordinator()
        started = asyncio.Event()
        release = asyncio.Event()
        refreshes = 0

        async def refresh():
            nonlocal refreshes
            refreshes += 1
            if refreshes == 1:
                started.set()
                await release.wait()

        await coordinator.run_write(
            lambda: _async_value("first"),
            refresh,
            deferred=True,
            persisted=lambda result: result == "first",
        )
        first_refresh = asyncio.create_task(coordinator.refresh_explicit(refresh))
        await started.wait()

        await coordinator.run_write(
            lambda: _async_value("second"),
            refresh,
            deferred=True,
            persisted=lambda result: result == "second",
        )
        release.set()
        assert await first_refresh is True
        assert coordinator.diagnostics()["deferred_dirty"] is True

        assert await coordinator.refresh_explicit(refresh) is True
        assert coordinator.diagnostics()["deferred_dirty"] is False
        assert refreshes == 2

    @pytest.mark.asyncio
    async def test_shared_refresh_failure_preserves_clean_participant_result(
        self,
        monkeypatch,
    ):
        import asyncio

        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        monkeypatch.setenv("REMARKABLE_SSH_REFRESH_DEBOUNCE", "0.01")
        coordinator = SSHRefreshCoordinator()
        both_started = asyncio.Event()
        started = 0

        async def mutation(value):
            nonlocal started
            started += 1
            if started == 2:
                both_started.set()
            await both_started.wait()
            return value

        async def failed_refresh():
            raise RuntimeError("tablet disconnected")

        dirty, clean = await asyncio.gather(
            coordinator.run_write(
                lambda: mutation("saved"),
                failed_refresh,
                deferred=False,
                persisted=lambda result: result == "saved",
            ),
            coordinator.run_write(
                lambda: mutation("folder_not_found"),
                failed_refresh,
                deferred=False,
                persisted=lambda result: result == "saved",
            ),
            return_exceptions=True,
        )

        assert isinstance(dirty, RuntimeError)
        assert str(dirty) == "tablet disconnected"
        assert clean == ("folder_not_found", True)
        assert coordinator.diagnostics()["deferred_dirty"] is True

    @pytest.mark.asyncio
    async def test_not_started_cancellation_does_not_refresh(self):
        import asyncio

        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        coordinator = SSHRefreshCoordinator()
        refreshes = 0

        async def cancelled_mutation():
            raise asyncio.CancelledError()

        async def refresh():
            nonlocal refreshes
            refreshes += 1

        with pytest.raises(asyncio.CancelledError):
            await coordinator.run_write(
                cancelled_mutation,
                refresh,
                deferred=False,
                persisted=lambda value: True,
            )
        assert refreshes == 0

    @pytest.mark.asyncio
    async def test_follower_cancellation_does_not_cancel_shared_generation(self, monkeypatch):
        import asyncio

        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        monkeypatch.setenv("REMARKABLE_SSH_REFRESH_DEBOUNCE", "0.01")
        coordinator = SSHRefreshCoordinator()
        all_started = asyncio.Event()
        started = 0
        refreshes = 0

        async def mutation(value):
            nonlocal started
            started += 1
            if started == 3:
                all_started.set()
            await all_started.wait()
            return value

        async def refresh():
            nonlocal refreshes
            refreshes += 1

        tasks = [
            asyncio.create_task(
                coordinator.run_write(
                    lambda value=value: mutation(value),
                    refresh,
                    deferred=False,
                    persisted=lambda result: result > 0,
                )
            )
            for value in range(1, 4)
        ]
        await all_started.wait()
        tasks[1].cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert results[0][0] == 1
        assert isinstance(results[1], asyncio.CancelledError)
        assert results[2][0] == 3
        assert refreshes == 1

    @pytest.mark.asyncio
    async def test_explicit_refresh_leader_cancellation_does_not_cancel_follower(
        self,
    ):
        import asyncio

        from remarkable_mcp.ssh_reliability import SSHRefreshCoordinator

        coordinator = SSHRefreshCoordinator()
        started = asyncio.Event()
        release = asyncio.Event()
        refreshes = 0

        async def refresh():
            nonlocal refreshes
            refreshes += 1
            started.set()
            await release.wait()

        await coordinator.run_write(
            lambda: _async_value("saved"),
            refresh,
            deferred=True,
            persisted=lambda result: result == "saved",
        )
        leader = asyncio.create_task(coordinator.refresh_explicit(refresh))
        await started.wait()
        follower = asyncio.create_task(coordinator.refresh_explicit(refresh))
        await asyncio.sleep(0)
        leader.cancel()
        release.set()
        results = await asyncio.gather(leader, follower, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is True
        assert refreshes == 1

    @pytest.mark.asyncio
    async def test_close_waits_for_superseded_generation(self, monkeypatch):
        import asyncio

        from remarkable_mcp.ssh_reliability import (
            SSHExecutionUnknownError,
            SSHJobCancelled,
            SSHRefreshCoordinator,
        )

        monkeypatch.setenv("REMARKABLE_SSH_REFRESH_DEBOUNCE", "0")
        monkeypatch.setenv("REMARKABLE_SSH_REFRESH_MAX_WAIT", "0.01")
        coordinator = SSHRefreshCoordinator()
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        release_first = asyncio.Event()
        release_second = asyncio.Event()
        refreshes = 0

        async def first_mutation():
            first_started.set()
            await release_first.wait()
            raise SSHExecutionUnknownError("first generation may have persisted")

        async def second_mutation():
            second_started.set()
            await release_second.wait()
            raise SSHJobCancelled("second generation never started")

        async def refresh():
            nonlocal refreshes
            refreshes += 1

        first = asyncio.create_task(
            coordinator.run_write(
                first_mutation,
                refresh,
                deferred=False,
                persisted=lambda result: True,
            )
        )
        await first_started.wait()
        await asyncio.sleep(0.02)
        second = asyncio.create_task(
            coordinator.run_write(
                second_mutation,
                refresh,
                deferred=False,
                persisted=lambda result: True,
            )
        )
        await second_started.wait()

        close = asyncio.create_task(coordinator.close(timeout=1))
        release_second.set()
        await asyncio.sleep(0)
        assert close.done() is False
        release_first.set()

        results = await asyncio.gather(first, second, return_exceptions=True)
        assert isinstance(results[0], SSHExecutionUnknownError)
        assert isinstance(results[1], SSHJobCancelled)
        assert await close is True
        assert refreshes == 1


class TestSSHShutdownCancellation:
    class Process:
        def __init__(self, stderr):
            self.returncode = None
            self.stderr = stderr
            self.entered = threading.Event()
            self.terminated = threading.Event()

        def communicate(self, timeout=None):
            import subprocess

            self.entered.set()
            if not self.terminated.is_set():
                raise subprocess.TimeoutExpired("ssh", timeout)
            return b"", self.stderr

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15
            self.terminated.set()

        def kill(self):
            self.returncode = -9
            self.terminated.set()

        def wait(self, timeout=None):
            assert self.terminated.wait(timeout)
            return self.returncode

    @staticmethod
    async def _start_write(client, process):
        import asyncio

        from remarkable_mcp.write_tools import _refresh_ssh_client

        task = asyncio.create_task(
            client._refresh_coordinator.run_write(
                lambda: client.run_operation_async(
                    "write",
                    lambda: client._ssh_command_unlocked("touch /tmp/issue-169", 30),
                ),
                lambda: _refresh_ssh_client(client),
                deferred=False,
                persisted=lambda result: True,
            )
        )
        assert await asyncio.to_thread(process.entered.wait, 1)
        return task

    @staticmethod
    def _cached_client(monkeypatch):
        from remarkable_mcp.ssh import Document, SSHClient

        monkeypatch.setenv("REMARKABLE_SSH_REFRESH_DEBOUNCE", "0")
        monkeypatch.setenv("REMARKABLE_SSH_SHUTDOWN_TIMEOUT", "1")
        client = SSHClient()
        document = Document(id="cached", hash="", name="Cached", doc_type="DocumentType")
        client._documents = [document]
        client._documents_by_id = {document.id: document}
        client._metadata_loaded_all = True
        client._file_type_cache = {document.id: "pdf"}
        return client

    @pytest.mark.asyncio
    async def test_aclose_cancels_before_marker_without_refresh(self, monkeypatch):
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh_reliability import SSHJobCancelled

        client = self._cached_client(monkeypatch)
        process = self.Process(b"")
        with (
            patch.object(ssh_mod.subprocess, "Popen", return_value=process),
            patch("remarkable_mcp.write_tools._restart_xochitl") as restart,
        ):
            task = await self._start_write(client, process)
            await client.aclose()
            with pytest.raises(SSHJobCancelled, match="before remote execution"):
                await task
            restart.assert_not_called()

        assert client._metadata_loaded_all is True
        assert client.reliability_status()["refresh"]["refreshes"] == 0

    @pytest.mark.asyncio
    async def test_aclose_refreshes_once_after_marker_and_invalidates_cache(self, monkeypatch):
        import remarkable_mcp.api as api
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh_reliability import SSHExecutionUnknownError

        client = self._cached_client(monkeypatch)
        marker = ssh_mod._REMOTE_EXECUTION_MARKER
        process = self.Process(marker + b"\n")
        with (
            patch.object(ssh_mod.subprocess, "Popen", return_value=process),
            patch("remarkable_mcp.write_tools._restart_xochitl") as restart,
            patch.object(api, "_device_client", client),
        ):
            task = await self._start_write(client, process)
            await api.close_device_client()
            assert api._device_client is None
            with pytest.raises(SSHExecutionUnknownError, match="was not retried"):
                await task
            restart.assert_called_once_with(client, wait_ready=False)
            await client.aclose()
            restart.assert_called_once()

        assert client._documents == []
        assert client._documents_by_id == {}
        assert client._metadata_loaded_all is False
        assert client._file_type_cache is None
        status = client.reliability_status()["refresh"]
        assert status["refreshes"] == 1
        assert status["deferred_dirty"] is False

    @pytest.mark.asyncio
    async def test_close_requires_later_refresh_after_marker(self, monkeypatch):
        import asyncio

        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.operation_queue import OperationQueueClosed

        client = self._cached_client(monkeypatch)
        process = self.Process(ssh_mod._REMOTE_EXECUTION_MARKER + b"\n")
        with (
            patch.object(ssh_mod.subprocess, "Popen", return_value=process),
            patch("remarkable_mcp.write_tools._restart_xochitl") as restart,
        ):
            task = await self._start_write(client, process)
            await asyncio.to_thread(client.close)
            with pytest.raises(OperationQueueClosed):
                await task
            restart.assert_not_called()

        assert client._metadata_loaded_all is False
        assert client.reliability_status()["refresh"]["deferred_dirty"] is True

    @pytest.mark.asyncio
    async def test_aclose_retains_dirty_state_when_refresh_fails(self, monkeypatch):
        import remarkable_mcp.ssh as ssh_mod

        client = self._cached_client(monkeypatch)
        process = self.Process(ssh_mod._REMOTE_EXECUTION_MARKER + b"\n")
        with (
            patch.object(ssh_mod.subprocess, "Popen", return_value=process),
            patch(
                "remarkable_mcp.write_tools._restart_xochitl",
                side_effect=RuntimeError("refresh disconnected"),
            ) as restart,
        ):
            task = await self._start_write(client, process)
            await client.aclose()
            with pytest.raises(RuntimeError, match="refresh disconnected"):
                await task
            restart.assert_called_once_with(client, wait_ready=False)

        assert client._metadata_loaded_all is False
        status = client.reliability_status()["refresh"]
        assert status["refreshes"] == 0
        assert status["deferred_dirty"] is True

    @pytest.mark.asyncio
    async def test_task_cancellation_stays_cancelled_after_safety_refresh(self, monkeypatch):
        import asyncio

        import remarkable_mcp.ssh as ssh_mod

        client = self._cached_client(monkeypatch)
        process = self.Process(ssh_mod._REMOTE_EXECUTION_MARKER + b"\n")
        try:
            with (
                patch.object(ssh_mod.subprocess, "Popen", return_value=process),
                patch("remarkable_mcp.write_tools._restart_xochitl") as restart,
            ):
                task = await self._start_write(client, process)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                restart.assert_called_once_with(client, wait_ready=True)
        finally:
            await client.aclose()

        assert client._metadata_loaded_all is False
        assert client.reliability_status()["refresh"]["refreshes"] == 1

    @pytest.mark.asyncio
    async def test_task_cancellation_before_marker_does_not_refresh(self, monkeypatch):
        import asyncio

        import remarkable_mcp.ssh as ssh_mod

        client = self._cached_client(monkeypatch)
        process = self.Process(b"")
        try:
            with (
                patch.object(ssh_mod.subprocess, "Popen", return_value=process),
                patch("remarkable_mcp.write_tools._restart_xochitl") as restart,
            ):
                task = await self._start_write(client, process)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                restart.assert_not_called()
        finally:
            await client.aclose()

        assert client._metadata_loaded_all is True
        assert client.reliability_status()["refresh"]["refreshes"] == 0

    @pytest.mark.asyncio
    async def test_refresh_failure_does_not_replace_task_cancellation(self, monkeypatch):
        import asyncio

        from remarkable_mcp.write_tools import _refresh_ssh_client

        client = self._cached_client(monkeypatch)
        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def failed_refresh(*args, **kwargs):
            refresh_started.set()
            assert release_refresh.wait(1)
            raise RuntimeError("refresh disconnected")

        try:
            with patch(
                "remarkable_mcp.write_tools._restart_xochitl",
                side_effect=failed_refresh,
            ) as restart:
                task = asyncio.create_task(
                    client._refresh_coordinator.run_write(
                        lambda: client.run_operation_async("write", lambda: "saved"),
                        lambda: _refresh_ssh_client(client),
                        deferred=False,
                        persisted=lambda result: result == "saved",
                    )
                )
                assert await asyncio.to_thread(refresh_started.wait, 1)
                task.cancel()
                release_refresh.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                restart.assert_called_once_with(client, wait_ready=True)
        finally:
            release_refresh.set()
            await client.aclose()

        assert client._metadata_loaded_all is False
        assert client.reliability_status()["refresh"]["deferred_dirty"] is True

    @pytest.mark.asyncio
    async def test_aclose_preserves_cancellation_until_cleanup_finishes(self, monkeypatch):
        import asyncio

        client = self._cached_client(monkeypatch)
        refresh_started = asyncio.Event()
        release_refresh = asyncio.Event()

        async def refresh():
            refresh_started.set()
            await release_refresh.wait()

        await client._refresh_coordinator.run_write(
            lambda: _async_value("saved"),
            refresh,
            deferred=True,
            persisted=lambda result: result == "saved",
        )
        refresh_task = asyncio.create_task(client._refresh_coordinator.refresh_explicit(refresh))
        await refresh_started.wait()
        close_task = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        close_task.cancel()
        await asyncio.sleep(0)
        assert close_task.done() is False

        release_refresh.set()
        await refresh_task
        with pytest.raises(asyncio.CancelledError):
            await close_task
        status = client.reliability_status()
        assert status["operations"]["stopping"] is True
        assert status["refresh"]["refreshes"] == 1


async def _async_value(value):
    return value


class TestExtractionCacheGeneration:
    def test_inflight_result_cannot_repopulate_after_mutation(self):
        from remarkable_mcp.extract import (
            _cache_extraction_result_if_current,
            _cache_token,
            clear_extraction_cache,
            get_cached_ocr_result,
        )

        doc_id = "mutated-doc"
        clear_extraction_cache(doc_id)
        token = _cache_token(doc_id)

        clear_extraction_cache(doc_id)
        cached = _cache_extraction_result_if_current(
            doc_id,
            {"typed_text": ["stale"], "ocr_backend": None},
            False,
            token,
        )

        assert cached is False
        assert get_cached_ocr_result(doc_id, include_ocr=False) is None

    def test_current_generation_can_cache_result(self):
        from remarkable_mcp.extract import (
            _cache_extraction_result_if_current,
            _cache_token,
            clear_extraction_cache,
            get_cached_ocr_result,
        )

        doc_id = "current-doc"
        clear_extraction_cache(doc_id)
        token = _cache_token(doc_id)
        result = {"typed_text": ["current"], "ocr_backend": None}

        assert _cache_extraction_result_if_current(doc_id, result, False, token)
        assert get_cached_ocr_result(doc_id, include_ocr=False) == result


class TestSmokeDiagnostics:
    @pytest.mark.asyncio
    async def test_stdio_diagnostics_fall_back_without_private_sdk_hook(self, monkeypatch):
        import mcp.client.stdio as stdio_module

        from smoke.run_smoke import diagnostic_stdio_client

        @asynccontextmanager
        async def fake_stdio_client(params, errlog):
            yield "read", "write"

        monkeypatch.delattr(stdio_module, "_create_platform_compatible_process", raising=False)
        monkeypatch.setattr(stdio_module, "stdio_client", fake_stdio_client)

        async with diagnostic_stdio_client("params") as (read, write, diagnostics):
            assert (read, write) == ("read", "write")
            assert diagnostics.process is None

    def test_abnormal_server_exit_fails_smoke_verdict(self, capsys):
        from smoke.run_smoke import PASS, Recorder, print_report

        rec = Recorder()
        rec.ensure_mode("ssh", "ssh", 1, "connected")
        rec.record("ssh", "remarkable_status", PASS)
        rec.modes["ssh"]["server_process"] = {"returncode": -9, "signal": 9}

        assert print_report(rec, ["ssh"], "now") is True
        assert "SERVER PROCESS EXIT: returncode=-9 (signal 9)" in capsys.readouterr().out

    def test_session_error_fails_smoke_verdict(self, capsys):
        from smoke.run_smoke import Recorder, print_report

        rec = Recorder()
        rec.ensure_mode("ssh", "ssh", 1, "connected")
        rec.modes["ssh"]["session_error"] = "ClosedResourceError"
        rec.modes["ssh"]["server_process"] = {"returncode": 0, "signal": None}

        assert print_report(rec, ["ssh"], "now") is True
        assert "SERVER SESSION ERROR: ClosedResourceError" in capsys.readouterr().out

    def test_pre_status_server_exit_fails_smoke_verdict(self, capsys):
        from smoke.run_smoke import Recorder, print_report

        rec = Recorder()
        rec.mode_unavailable("ssh", "status failed")
        rec.modes["ssh"]["server_process"] = {"returncode": -11, "signal": 11}

        assert print_report(rec, ["ssh"], "now") is True
        assert "SERVER PROCESS EXIT: returncode=-11 (signal 11)" in capsys.readouterr().out

    def test_post_run_tablet_probe_fails_smoke_verdict(self, capsys):
        from smoke.run_smoke import Recorder, print_report

        rec = Recorder()
        rec.ensure_mode("ssh", "ssh", 1, "connected")
        rec.modes["ssh"]["server_process"] = {"returncode": 0, "signal": None}
        rec.modes["ssh"]["tablet_after"] = {
            "returncode": 255,
            "stderr": "banner exchange timed out",
        }

        assert print_report(rec, ["ssh"], "now") is True
        assert "POST-RUN TABLET PROBE FAILED" in capsys.readouterr().out


class TestSSHKeyAuth:
    """SSH command construction for key-based / password / agent-free auth."""

    def _capture(self, monkeypatch, *, text):
        """Patch the process seam and capture the argv it receives."""
        from remarkable_mcp.ssh import SSHClient

        captured = {}

        def fake_run(self, args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return 0, b"ok", b""

        monkeypatch.setattr(SSHClient, "_run_process", fake_run)
        return captured

    def test_explicit_key_pins_identity_and_ignores_agent(self, monkeypatch):
        from remarkable_mcp.ssh import SSHClient

        captured = self._capture(monkeypatch, text=True)
        client = SSHClient(key_path="~/.ssh/id_ed25519")
        client._ssh_command("echo ok")

        argv = captured["args"]
        expected_key = os.path.expanduser("~/.ssh/id_ed25519")
        assert "sshpass" not in argv
        assert "-o" in argv and "BatchMode=yes" in argv
        assert "-i" in argv
        assert expected_key in argv
        assert "IdentitiesOnly=yes" in argv
        # Identity must be supplied before the destination/command.
        assert argv.index(expected_key) < len(argv) - 1
        assert "echo ok" in argv[-1]

    def test_keyless_default_has_batchmode_but_no_identity(self, monkeypatch):
        from remarkable_mcp.ssh import SSHClient

        captured = self._capture(monkeypatch, text=True)
        client = SSHClient()
        client._ssh_command("echo ok")

        argv = captured["args"]
        assert "BatchMode=yes" in argv
        assert "-i" not in argv
        assert "IdentitiesOnly=yes" not in argv
        assert "sshpass" not in argv

    def test_run_process_detaches_stdin_by_default(self, monkeypatch):
        # ssh must not inherit the server's stdin: under an MCP stdio client
        # that handle is the JSON-RPC pipe (on Windows an overlapped named
        # pipe), and ssh adding it to its event loop wedges the session after
        # the remote command completes — every call then dies by timeout.
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh import SSHClient

        captured = {}

        class Process:
            returncode = 0

            def communicate(self, timeout=None):
                return b"ok", b""

            def poll(self):
                return self.returncode

        def popen(args, **kwargs):
            captured["kwargs"] = kwargs
            return Process()

        monkeypatch.setattr(ssh_mod.subprocess, "Popen", popen)
        client = SSHClient()
        try:
            client._ssh_command("echo ok")
        finally:
            client.close()
        assert captured["kwargs"]["stdin"] == ssh_mod.subprocess.DEVNULL

    def test_fresh_probe_disables_ssh_multiplexing(self, monkeypatch):
        from remarkable_mcp.ssh import SSHClient

        captured = self._capture(monkeypatch, text=True)
        client = SSHClient()
        client.probe_fresh_session("echo ok")

        argv = captured["args"]
        assert "ControlMaster=no" in argv
        assert "ControlPath=none" in argv
        assert "ControlPersist=no" in argv

    def test_effective_host_resolves_ssh_config_alias_once(self, monkeypatch):
        import remarkable_mcp.ssh as ssh_mod
        from remarkable_mcp.ssh import SSHClient

        resolved = Mock(
            returncode=0,
            stdout="host remarkable\nhostname 10.11.99.1\nport 22\n",
            stderr="",
        )
        run = Mock(return_value=resolved)
        monkeypatch.setattr(ssh_mod.subprocess, "run", run)
        client = SSHClient(host="remarkable")

        assert client.effective_host() == "10.11.99.1"
        assert client.effective_host() == "10.11.99.1"
        run.assert_called_once()
        assert run.call_args.args[0][-1] == "root@remarkable"

    def test_password_uses_sshpass_without_batchmode(self, monkeypatch):
        from remarkable_mcp.ssh import SSHClient

        captured = self._capture(monkeypatch, text=True)
        client = SSHClient(password="secret")
        client._ssh_command("echo ok")

        argv = captured["args"]
        assert argv[:3] == ["sshpass", "-p", "secret"]
        # Password auth must not force BatchMode (it would block the password).
        assert "BatchMode=yes" not in argv
        assert "IdentitiesOnly=yes" not in argv

    def test_scp_download_also_pins_identity(self, monkeypatch):
        from remarkable_mcp.ssh import SSHClient

        captured = self._capture(monkeypatch, text=False)
        client = SSHClient(key_path="/keys/rm_ed25519")
        client._scp_download("/home/root/file.pdf")

        argv = captured["args"]
        assert "-i" in argv
        assert "/keys/rm_ed25519" in argv
        assert "IdentitiesOnly=yes" in argv
        assert "BatchMode=yes" in argv

    def test_upload_file_bytes_pins_identity(self, monkeypatch, tmp_path):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import _upload_file_bytes

        captured = {}

        def fake_run(self, args, **kwargs):
            captured["args"] = args
            return 0, b"", b""

        monkeypatch.setattr(SSHClient, "_run_process", fake_run)
        local = tmp_path / "page.rm"
        local.write_bytes(b"data")

        client = SSHClient(key_path="/keys/rm_ed25519")
        _upload_file_bytes(client, str(local), "/home/root/remote.rm")

        argv = captured["args"]
        assert "sshpass" not in argv
        assert "-i" in argv
        assert "/keys/rm_ed25519" in argv
        assert "IdentitiesOnly=yes" in argv
        assert "BatchMode=yes" in argv
        # Identity must be supplied before the destination/command.
        assert argv.index("/keys/rm_ed25519") < len(argv) - 1
        assert "cat > '/home/root/remote.rm'" in argv[-1]

    def test_upload_file_bytes_password_uses_sshpass(self, monkeypatch, tmp_path):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import _upload_file_bytes

        captured = {}

        def fake_run(self, args, **kwargs):
            captured["args"] = args
            return 0, b"", b""

        monkeypatch.setattr(SSHClient, "_run_process", fake_run)
        local = tmp_path / "page.rm"
        local.write_bytes(b"data")

        client = SSHClient(password="secret")
        _upload_file_bytes(client, str(local), "/home/root/remote.rm")

        argv = captured["args"]
        assert argv[:3] == ["sshpass", "-p", "secret"]
        # Password auth must not force BatchMode (it would block the password).
        assert "BatchMode=yes" not in argv
        assert "IdentitiesOnly=yes" not in argv

    def test_upload_missing_local_file_is_not_reported_as_missing_ssh(self, monkeypatch, tmp_path):
        import subprocess as subprocess_mod

        from remarkable_mcp.ssh import SSHClient

        run = Mock(side_effect=AssertionError("SSH must not start for a missing source"))
        monkeypatch.setattr(subprocess_mod, "run", run)
        missing = tmp_path / "missing.rm"

        with pytest.raises(FileNotFoundError) as exc:
            SSHClient()._upload_file(str(missing), "/home/root/remote.rm")

        assert exc.value.filename == str(missing)
        assert "SSH client not found" not in str(exc.value)
        run.assert_not_called()

    def test_create_ssh_client_reads_key_env(self, monkeypatch):
        from remarkable_mcp.ssh import create_ssh_client

        monkeypatch.setenv("REMARKABLE_SSH_KEY", "~/.ssh/rm_key")
        monkeypatch.delenv("REMARKABLE_SSH_PASSWORD", raising=False)
        client = create_ssh_client()
        assert client.key_path == os.path.expanduser("~/.ssh/rm_key")

    def test_key_path_defaults_to_none(self):
        from remarkable_mcp.ssh import SSHClient

        assert SSHClient().key_path is None


# =============================================================================
# MCP Apps interactive canvas
# =============================================================================


def _ctx_with_extensions(extensions):
    """Build a mock Context whose client advertises the given extensions."""
    from mcp.types import ClientCapabilities

    caps = ClientCapabilities.model_validate(
        {"extensions": extensions} if extensions is not None else {}
    )
    ctx = Mock()
    ctx.client_capabilities = caps
    return ctx


class TestClientSupportsApps:
    """Test MCP Apps UI capability negotiation."""

    def test_supports_when_app_mime_advertised(self):
        from remarkable_mcp.capabilities import APP_UI_EXTENSION_ID, client_supports_apps

        ctx = _ctx_with_extensions(
            {APP_UI_EXTENSION_ID: {"mimeTypes": ["text/html;profile=mcp-app"]}}
        )
        assert client_supports_apps(ctx) is True

    def test_supports_when_extension_has_no_mimetypes(self):
        from remarkable_mcp.capabilities import APP_UI_EXTENSION_ID, client_supports_apps

        ctx = _ctx_with_extensions({APP_UI_EXTENSION_ID: {}})
        assert client_supports_apps(ctx) is True

    def test_not_supported_without_extension(self):
        from remarkable_mcp.capabilities import client_supports_apps

        ctx = _ctx_with_extensions({})
        assert client_supports_apps(ctx) is False

    def test_not_supported_with_wrong_mimetype(self):
        from remarkable_mcp.capabilities import APP_UI_EXTENSION_ID, client_supports_apps

        ctx = _ctx_with_extensions({APP_UI_EXTENSION_ID: {"mimeTypes": ["application/json"]}})
        assert client_supports_apps(ctx) is False

    def test_not_supported_when_no_capabilities(self):
        from remarkable_mcp.capabilities import client_supports_apps

        ctx = Mock()
        ctx.session = None
        assert client_supports_apps(ctx) is False


class TestCanvasResource:
    """Test the canvas app HTML resource."""

    def test_canvas_html_is_self_contained_bridge(self):
        from remarkable_mcp.app_canvas import _CANVAS_HTML

        # Self-contained HTML with the MCP Apps postMessage bridge wiring.
        assert "<!doctype html>" in _CANVAS_HTML.lower()
        assert "ui/initialize" in _CANVAS_HTML
        assert "ui/notifications/tool-result" in _CANVAS_HTML
        assert "tools/call" in _CANVAS_HTML
        assert "remarkable_canvas" in _CANVAS_HTML
        assert "png_data_uri" in _CANVAS_HTML

    def test_canvas_has_add_page_flow(self):
        from remarkable_mcp.app_canvas import _CANVAS_HTML

        # The +Page control queues a local blank page and Save materializes it
        # via remarkable_author(method="add_page") before drawing cached strokes.
        assert 'id="addpage"' in _CANVAS_HTML
        assert "pendingPages" in _CANVAS_HTML
        assert '"add_page"' in _CANVAS_HTML
        assert "renderPending" in _CANVAS_HTML
        # +Page is gated to native notebooks (PDFs/EPUBs have fixed pages).
        assert 'state.fileType === "notebook"' in _CANVAS_HTML

    def test_canvas_footer_distinguishes_transport_from_read_only(self):
        from remarkable_mcp.app_canvas import _CANVAS_HTML

        # When write is enabled but the transport has no write-back, the footer
        # names the transports that can draw instead of the read-only string.
        assert "writeMode" in _CANVAS_HTML
        assert "connect via SSH or the reMarkable cloud" in _CANVAS_HTML
        assert "Read-only viewer" in _CANVAS_HTML

    def test_canvas_bridge_is_spec_compliant(self):
        from remarkable_mcp.app_canvas import _CANVAS_HTML

        # ui/initialize must carry a protocol version + client info per spec.
        assert "protocolVersion" in _CANVAS_HTML
        assert "2026-01-26" in _CANVAS_HTML
        assert "clientInfo" in _CANVAS_HTML
        # Input/result asymmetry: tool-input params are wrapped as {arguments},
        # tool-result params are a bare CallToolResult.
        assert "ui/notifications/tool-input" in _CANVAS_HTML
        assert ".arguments" in _CANVAS_HTML

    def test_canvas_resource_uses_app_mime(self):
        from remarkable_mcp.app_canvas import CANVAS_RESOURCE_URI
        from remarkable_mcp.capabilities import APP_UI_MIME

        assert CANVAS_RESOURCE_URI == "ui://remarkable/canvas"
        assert APP_UI_MIME == "text/html;profile=mcp-app"


class TestFullPageRender:
    """Full-page (uncropped) render used by the interactive canvas.

    The canvas renders the WHOLE page (viewBox from the page's own
    SceneInfo.paper_size) and addresses pages by cPages index, so the drawing
    overlay's normalized coordinates map onto the same stroke space the write
    tool uses, and blank pages still render.
    """

    def test_svg_full_page_viewbox_is_centered(self):
        from remarkable_mcp.extract import _svg_full_page

        svg = _svg_full_page([], 820.0, 1458.0)
        # Center-origin X, top-origin Y: viewBox "-W/2 0 W H".
        assert 'viewBox="-410 0 820 1458"' in svg
        assert "<svg" in svg

    def test_full_page_png_returns_paper_size_and_matching_aspect(self):
        import io as _io

        from PIL import Image

        from remarkable_mcp.extract import render_rm_file_full_page_png

        try:
            data = _make_v6_rm_bytes()
        except Exception as exc:  # pragma: no cover - guards rmscene API drift
            pytest.skip(f"could not synthesize a v6 fixture: {exc}")

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(data)
            rm_path = Path(rm_tmp.name)
        try:
            with _cairo_unavailable():
                result = render_rm_file_full_page_png(rm_path, background_color="#FFFFFF")
            assert result is not None
            png, (w, h) = result
            # The fixture has no SceneInfo -> fall back to the standard page extent.
            assert (round(w), round(h)) == (1404, 1872)
            im = Image.open(_io.BytesIO(png))
            assert im.size == (1404, 1872)
        finally:
            rm_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "stroke_x,stroke_y,paper_width,paper_height,fixed_size",
        [
            pytest.param(-250.0, -50.0, 400.0, 800.0, (936, 1872), id="negative-left-top"),
            pytest.param(100.0, 4474.0, 1620.0, 2160.0, (1404, 1872), id="below-paper"),
        ],
    )
    def test_read_export_render_includes_out_of_bounds_strokes(
        self, stroke_x, stroke_y, paper_width, paper_height, fixed_size
    ):
        import io as _io

        from PIL import Image

        from remarkable_mcp import extract

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(b"synthetic scene")
            rm_path = Path(rm_tmp.name)
        path = (
            f'<path d="M {stroke_x:g} {stroke_y:g} L {stroke_x:g} {stroke_y:g}" '
            'stroke="black" stroke-width="40" fill="none" stroke-linecap="round"/>'
        )
        try:
            with (
                patch.object(extract, "_v6_blocks", return_value=[]),
                patch.object(extract, "_v6_text_elements_with_bounds", return_value=([], [], {})),
                patch.object(
                    extract,
                    "_v6_paths_from_blocks",
                    return_value=([path], [(stroke_x, stroke_y)]),
                ),
                patch.object(
                    extract,
                    "_v6_paper_size",
                    return_value=(paper_width, paper_height),
                ),
                _cairo_unavailable(),
            ):
                fixed = extract.render_rm_file_full_page_png(rm_path, background_color="#FFFFFF")
                extended = extract.render_rm_file_full_page_png(
                    rm_path,
                    background_color="#FFFFFF",
                    include_out_of_bounds_ink=True,
                )

            assert fixed is not None
            assert extended is not None
            fixed_image = Image.open(_io.BytesIO(fixed[0])).convert("L")
            extended_image = Image.open(_io.BytesIO(extended[0])).convert("L")
            assert fixed_image.size == fixed_size
            assert sum(fixed_image.histogram()[:128]) == 0
            assert extended_image.size != fixed_size
            assert sum(extended_image.histogram()[:128]) > 0
        finally:
            rm_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "stroke_x,stroke_y,paper_width,paper_height,fixed_size",
        [
            pytest.param(-250.0, -50.0, 400.0, 800.0, (936, 1872), id="negative-left-top"),
            pytest.param(100.0, 4474.0, 1620.0, 2160.0, (1404, 1872), id="below-paper"),
        ],
    )
    @pytest.mark.asyncio
    async def test_image_merged_fallback_renders_out_of_bounds_ink(
        self, stroke_x, stroke_y, paper_width, paper_height, fixed_size
    ):
        import io as _io
        import json as _json
        import zipfile as _zip

        import pymupdf
        from PIL import Image

        from remarkable_mcp import extract
        from remarkable_mcp.tools import _render_png_page

        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as archive_tmp:
            archive_path = Path(archive_tmp.name)
        pdf_document = pymupdf.open()
        pdf_document.new_page()
        pdf_bytes = pdf_document.tobytes()
        pdf_document.close()
        path = (
            f'<path d="M {stroke_x:g} {stroke_y:g} L {stroke_x:g} {stroke_y:g}" '
            'stroke="black" stroke-width="40" fill="none" stroke-linecap="round"/>'
        )
        try:
            with _zip.ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "doc.content",
                    _json.dumps({"cPages": {"pages": [{"id": "p1"}]}}),
                )
                archive.writestr("doc.pdf", pdf_bytes)
                archive.writestr("p1.rm", b"synthetic scene")

            with (
                patch.object(extract, "_v6_blocks", return_value=[]),
                patch.object(extract, "_v6_text_elements_with_bounds", return_value=([], [], {})),
                patch.object(
                    extract,
                    "_v6_paths_from_blocks",
                    return_value=([path], [(stroke_x, stroke_y)]),
                ),
                patch.object(
                    extract,
                    "_v6_paper_size",
                    return_value=(paper_width, paper_height),
                ),
                _cairo_unavailable(),
            ):
                png, note, merged, _ = await _render_png_page(
                    None,
                    None,
                    archive_path,
                    1,
                    "#FFFFFF",
                    render_merged=True,
                    allow_pdf_fallback=False,
                )

            assert png is not None
            assert note == (
                "Page has no PDF underlay (user-added page); returned full-page annotation render."
            )
            assert merged is False
            image = Image.open(_io.BytesIO(png)).convert("L")
            assert image.size != fixed_size
            assert sum(image.histogram()[:128]) > 0
        finally:
            archive_path.unlink(missing_ok=True)

    def test_full_page_render_is_cpages_indexed_and_renders_blank_pages(self):
        import io as _io
        import json as _json
        import zipfile as _zip

        from PIL import Image

        from remarkable_mcp.extract import render_page_full_page_from_document_zip

        try:
            rm_bytes = _make_v6_rm_bytes()
        except Exception as exc:  # pragma: no cover - guards rmscene API drift
            pytest.skip(f"could not synthesize a v6 fixture: {exc}")

        # Two pages in cPages, but only page 1 ("p1") has a .rm layer on disk.
        content = {"cPages": {"pages": [{"id": "p1"}, {"id": "p2"}]}}
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as ztmp:
            zpath = Path(ztmp.name)
        try:
            with _zip.ZipFile(zpath, "w") as zf:
                zf.writestr("doc.content", _json.dumps(content))
                zf.writestr("p1.rm", rm_bytes)  # p2.rm intentionally absent

            # Page 1 has a drawable layer -> rendered from its .rm.
            with _cairo_unavailable():
                r1 = render_page_full_page_from_document_zip(zpath, 1, background_color="#FFFFFF")
            assert r1 is not None
            png1, size1 = r1
            assert Image.open(_io.BytesIO(png1)).size == (1404, 1872)

            # Page 2 exists in cPages but has no .rm -> a BLANK full page is
            # rendered (not None). If pages were addressed by filesystem .rm
            # order this would be out of range (only one .rm file exists).
            with _cairo_unavailable():
                r2 = render_page_full_page_from_document_zip(zpath, 2, background_color="#FFFFFF")
            assert r2 is not None
            png2, size2 = r2
            assert size2 == size1  # blank page sized to the document's paper size
            assert Image.open(_io.BytesIO(png2)).size == (1404, 1872)

            # Page 3 is not in cPages -> out of range.
            assert render_page_full_page_from_document_zip(zpath, 3) is None
        finally:
            zpath.unlink(missing_ok=True)

    def test_typed_text_emits_svg_text_elements(self):
        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import _v6_blocks, _v6_text_svg_elements

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(nb.page_rm_bytes("Hello world\nSecond line"))
            rm_path = Path(rm_tmp.name)
        try:
            elements = _v6_text_svg_elements(_v6_blocks(rm_path))
            assert len(elements) == 2
            joined = "".join(elements)
            assert "<text " in joined
            assert "Hello world" in joined
            assert "Second line" in joined
        finally:
            rm_path.unlink(missing_ok=True)

    def test_blank_page_has_no_typed_text(self):
        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import _v6_blocks, _v6_text_svg_elements

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(nb.blank_page_rm_bytes())
            rm_path = Path(rm_tmp.name)
        try:
            # An empty RootTextBlock (carried by synthesized blank pages) yields
            # no <text> nodes, so the page renders blank.
            assert _v6_text_svg_elements(_v6_blocks(rm_path)) == []
        finally:
            rm_path.unlink(missing_ok=True)

    def test_typed_text_rasterizes_to_visible_pixels(self):
        import io as _io

        from PIL import Image

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import render_rm_file_full_page_png

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(nb.page_rm_bytes("Hello world"))
            rm_path = Path(rm_tmp.name)
        try:
            with _cairo_unavailable():
                result = render_rm_file_full_page_png(rm_path, background_color="#FFFFFF")
            assert result is not None
            png, _ = result
            im = Image.open(_io.BytesIO(png)).convert("L")
            # Typed text must rasterize to dark pixels (not a blank white page).
            assert sum(im.histogram()[:128]) > 0
        finally:
            rm_path.unlink(missing_ok=True)

    def test_typed_text_in_cropped_read_only_render(self):
        """remarkable_image's content-cropped render also draws typed text."""
        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import _render_rm_v6_to_svg

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            # A text-only page has no strokes; the cropped render must still
            # produce output (it previously returned None with no ink).
            rm_tmp.write(nb.page_rm_bytes("Hello world\nSecond line"))
            rm_path = Path(rm_tmp.name)
        try:
            svg = _render_rm_v6_to_svg(rm_path)
            assert svg is not None
            assert "<text " in svg
            assert "Hello world" in svg
        finally:
            rm_path.unlink(missing_ok=True)

    def test_typed_text_png_read_only_path_has_dark_pixels(self):
        import io as _io

        from PIL import Image

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import render_rm_file_to_png

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(nb.page_rm_bytes("Hello world"))
            rm_path = Path(rm_tmp.name)
        try:
            png = render_rm_file_to_png(rm_path, background_color="#FFFFFF")
            assert png is not None
            im = Image.open(_io.BytesIO(png)).convert("L")
            assert sum(im.histogram()[:128]) > 0
        finally:
            rm_path.unlink(missing_ok=True)

    def test_wrap_text_helper(self):
        from remarkable_mcp.extract import _wrap_text

        # No wrapping when the text fits or no width/advance is known.
        assert _wrap_text("short line", 936, 15) == ["short line"]
        assert _wrap_text("anything at all", 0, 15) == ["anything at all"]
        # A long line wraps into multiple pieces, each within the width budget.
        long = " ".join(["word"] * 60)  # 60 words -> well past a 936-unit box
        lines = _wrap_text(long, 936, 15)
        assert len(lines) > 1
        for line in lines:
            assert len(line) * 15 <= 936
        # Round-trips the words (wrapping only changes whitespace).
        assert " ".join(lines).split() == long.split()
        # A single over-long word is kept on its own line rather than split.
        assert _wrap_text("supercalifragilistic", 50, 15) == ["supercalifragilistic"]

    def test_long_paragraph_wraps_into_multiple_lines(self):
        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import _v6_blocks, _v6_text_svg_elements

        long_para = (
            "The smallest frog is under 8mm long; the largest, the Goliath "
            "frog, can reach 32cm and is genuinely enormous for an amphibian."
        )
        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(nb.page_rm_bytes(long_para))
            rm_path = Path(rm_tmp.name)
        try:
            elements = _v6_text_svg_elements(_v6_blocks(rm_path))
            # One paragraph wider than the text box must emit more than one line.
            assert len(elements) > 1
        finally:
            rm_path.unlink(missing_ok=True)

    def test_typed_text_baseline_matches_device_offset(self):
        """First line sits where the device draws it (calibrated, not the old
        rmc offset that rendered text ~50 units too high)."""
        import re

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import _v6_blocks, _v6_text_svg_elements

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            rm_tmp.write(nb.page_rm_bytes("Frog Facts"))
            rm_path = Path(rm_tmp.name)
        try:
            elements = _v6_text_svg_elements(_v6_blocks(rm_path))
            y = float(re.search(r'y="([-\d.]+)"', elements[0]).group(1))
            # pos_y(234) + TOP(-39) + line_height(70) == 265 for a 1404x1872 page;
            # comfortably below the old value of 216.
            assert 255 <= y <= 275
        finally:
            rm_path.unlink(missing_ok=True)

    def test_typed_text_metrics_scale_with_page_height(self):
        """Layout metrics scale linearly with the page's normalized height so
        typed text stays proportional on non-1872 geometries (e.g. reMarkable
        Move/classic). run_smoke only asserts render PASS/FAIL, not pixel
        layout, so this is the guard against a scaling regression."""
        import re
        from unittest.mock import patch

        from remarkable_mcp import extract
        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import _v6_blocks, _v6_text_svg_elements

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as rm_tmp:
            # Two paragraphs so the line-to-line gap isolates the scaled
            # line_height independent of the (unscaled) text-box position.
            rm_tmp.write(nb.page_rm_bytes("First line\nSecond line"))
            rm_path = Path(rm_tmp.name)
        try:
            blocks = _v6_blocks(rm_path)
            width, _ = extract._v6_paper_size(blocks)

            def metrics_at(page_h):
                with patch.object(extract, "_v6_paper_size", return_value=(width, page_h)):
                    els = _v6_text_svg_elements(blocks)
                y0 = float(re.search(r'y="([-\d.]+)"', els[0]).group(1))
                y1 = float(re.search(r'y="([-\d.]+)"', els[1]).group(1))
                size = float(re.search(r'font-size="([-\d.]+)"', els[0]).group(1))
                return y1 - y0, size

            # Reference 1872-tall page: full-size metrics.
            gap_ref, size_ref = metrics_at(extract._TEXT_REF_PAGE_HEIGHT)
            assert gap_ref == pytest.approx(extract._TEXT_DEFAULT_LINE_HEIGHT, abs=0.5)
            assert size_ref == pytest.approx(extract._TEXT_DEFAULT_FONT_SIZE, abs=0.5)

            # Half / double height -> metrics scale linearly.
            gap_half, size_half = metrics_at(extract._TEXT_REF_PAGE_HEIGHT / 2)
            assert gap_half == pytest.approx(gap_ref / 2, abs=0.5)
            assert size_half == pytest.approx(size_ref / 2, abs=0.5)

            gap_dbl, size_dbl = metrics_at(extract._TEXT_REF_PAGE_HEIGHT * 2)
            assert gap_dbl == pytest.approx(gap_ref * 2, abs=0.5)
            assert size_dbl == pytest.approx(size_ref * 2, abs=0.5)
        finally:
            rm_path.unlink(missing_ok=True)


class TestRenderCanvasPage:
    """Test the read-only canvas page renderer."""

    def _png_bytes(self):
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (12, 16), "white").save(buf, "PNG")
        return buf.getvalue()

    def _patch_common(
        self, monkeypatch, *, page_count=3, png=None, doc_name="Notes", file_type="notebook"
    ):
        import remarkable_mcp.api as api
        import remarkable_mcp.extract as extract
        import remarkable_mcp.tools as tools

        doc = Mock(VissibleName=doc_name, is_folder=False)
        client = Mock()
        client.get_meta_items.return_value = [doc]
        client.download.return_value = b"PK\x03\x04zip"

        monkeypatch.setattr(api, "get_rmapi", lambda: client)
        monkeypatch.setattr(api, "get_items_by_id", lambda c: {})
        monkeypatch.setattr(api, "get_item_path", lambda d, i: "/" + d.VissibleName)
        monkeypatch.setattr(api, "get_active_transport", lambda: "cloud")
        monkeypatch.setattr(api, "download_raw_file", lambda c, d, ext: None)
        monkeypatch.setattr(extract, "get_background_color", lambda: "#FBFBFB")
        monkeypatch.setattr(extract, "get_document_page_count", lambda p: page_count)
        monkeypatch.setattr(extract, "get_document_file_type", lambda p: file_type)
        monkeypatch.setattr(
            extract,
            "render_page_full_page_from_document_zip",
            lambda p, pg, **k: (png, (820.0, 1458.0)) if png is not None else None,
        )
        monkeypatch.setattr(extract, "find_similar_documents", lambda q, docs: [])
        monkeypatch.setattr(tools, "_get_root_path", lambda: "/")
        monkeypatch.setattr(tools, "_is_within_root", lambda path, root: True)
        monkeypatch.setattr(tools, "_resolve_root_path", lambda p: p)
        monkeypatch.setattr(tools, "_apply_root_filter", lambda p: p)
        return doc

    @pytest.mark.asyncio
    async def test_render_returns_structured_content(self, monkeypatch):
        from mcp import types

        from remarkable_mcp.app_canvas import _render_canvas_page

        self._patch_common(monkeypatch, page_count=3, png=self._png_bytes())
        result = await _render_canvas_page("Notes", 2, None)

        assert isinstance(result, types.CallToolResult)
        sc = result.structured_content
        assert sc["page"] == 2
        assert sc["total_pages"] == 3
        assert sc["document_name"] == "Notes"
        assert sc["png_data_uri"].startswith("data:image/png;base64,")
        assert sc["writable"] is True
        assert sc["page_width_px"] == 12
        assert sc["page_height_px"] == 16
        assert sc["paper_size"] == [820, 1458]
        assert sc["file_type"] == "notebook"
        assert sc["transport"] == "cloud"
        assert sc["write_mode"] is True
        # Embedded PNG is included for non-app clients.
        assert any(isinstance(c, types.EmbeddedResource) for c in result.content)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "transport, writable",
        [("ssh", True), ("cloud", True), ("usb-web", False), ("local-dir", False)],
    )
    async def test_render_writable_follows_author_transports(
        self, monkeypatch, transport, writable
    ):
        import remarkable_mcp.api as api
        from remarkable_mcp.app_canvas import _render_canvas_page

        self._patch_common(monkeypatch, page_count=1, png=self._png_bytes())
        monkeypatch.setattr(api, "get_active_transport", lambda: transport)
        result = await _render_canvas_page("Notes", 1, None)

        assert result.structured_content["writable"] is writable

    @pytest.mark.asyncio
    async def test_render_document_not_found(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        self._patch_common(monkeypatch, page_count=3, png=self._png_bytes())
        result = await _render_canvas_page("Nonexistent", 1, None)

        assert isinstance(result, str)
        data = json.loads(result)
        assert data["_error"]["type"] == "document_not_found"

    @pytest.mark.asyncio
    async def test_render_page_out_of_range(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        self._patch_common(monkeypatch, page_count=2, png=self._png_bytes())
        result = await _render_canvas_page("Notes", 99, None)

        assert isinstance(result, str)
        data = json.loads(result)
        assert data["_error"]["type"] == "page_out_of_range"

    @pytest.mark.asyncio
    async def test_render_failed_when_no_png(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        # render returns None and there's no PDF fallback -> render_failed
        self._patch_common(monkeypatch, page_count=2, png=None)
        result = await _render_canvas_page("Notes", 1, None)

        assert isinstance(result, str)
        data = json.loads(result)
        assert data["_error"]["type"] == "render_failed"

    @pytest.mark.asyncio
    async def test_render_wraps_transport_errors(self, monkeypatch):
        import remarkable_mcp.api as api
        from remarkable_mcp.app_canvas import _render_canvas_page

        def _boom():
            raise RuntimeError("network down")

        monkeypatch.setattr(api, "get_rmapi", _boom)
        result = await _render_canvas_page("Notes", 1, None)

        assert isinstance(result, str)
        data = json.loads(result)
        assert data["_error"]["type"] == "canvas_failed"


class TestRegisterAppTools:
    """Test that registering the app adds the canvas tool + resource."""

    @pytest.mark.asyncio
    async def test_register_app_tools_adds_canvas(self, monkeypatch):
        from mcp.server import MCPServer

        import remarkable_mcp.app_canvas as app_canvas
        import remarkable_mcp.server as server_mod

        # register_app_tools imports mcp from server at call time, so redirect
        # that global to a throwaway server to avoid mutating the real one.
        local = MCPServer("test-app")
        monkeypatch.setattr(server_mod, "mcp", local)

        app_canvas.register_app_tools()
        tools = await local.list_tools()
        names = [t.name for t in tools]
        assert "remarkable_canvas" in names
        canvas = next(t for t in tools if t.name == "remarkable_canvas")
        assert canvas.meta["ui"]["resourceUri"] == "ui://remarkable/canvas"
        # No output schema so we can return either CallToolResult or an error string.
        assert canvas.output_schema is None
        resources = await local.list_resources()
        assert any(str(r.uri) == "ui://remarkable/canvas" for r in resources)

    def test_app_canvas_importable_standalone(self):
        """Importing app_canvas before server must not hit a circular import."""
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-c", "import remarkable_mcp.app_canvas"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr


class TestCanvasRegisteredByDefault:
    """The canvas app is always registered (no feature flag) and degrades gracefully."""

    @pytest.mark.asyncio
    async def test_canvas_tool_present_on_default_server(self):
        tools = await _list_tools()
        names = [t.name for t in tools]
        assert "remarkable_canvas" in names

    @pytest.mark.asyncio
    async def test_canvas_resource_present_on_default_server(self):
        resources = await _list_resources()
        assert any(str(r.uri) == "ui://remarkable/canvas" for r in resources)

    @pytest.mark.asyncio
    @patch("remarkable_mcp.tools.get_rmapi")
    async def test_status_no_longer_reports_app_enabled(self, mock_get_rmapi):
        # The app has no on/off gate anymore, so status should not carry the key.
        mock_client = Mock()
        mock_get_rmapi.return_value = mock_client
        mock_client.get_meta_items.return_value = []

        result = await _call_tool("remarkable_status", {})
        data = json.loads(result.content[0].text)
        assert "app_enabled" not in data


# =============================================================================
# Test CLI flag wiring (--write / --read-only)
# =============================================================================


class TestCLIFlags:
    """CLI flag wiring for the write/read-only gate."""

    def test_register_does_not_print_saved_token(self, capsys):
        from remarkable_mcp import cli

        token = '{"devicetoken": "secret-value"}'
        with (
            patch.object(sys, "argv", ["remarkable-mcp", "--register", "one-time-code"]),
            patch("remarkable_mcp.api.register_and_get_token", return_value=token),
        ):
            cli.main()

        output = capsys.readouterr().out
        assert "Registration complete." in output
        assert "~/.rmapi" in output
        assert "secret-value" not in output
        assert "REMARKABLE_TOKEN" not in output

    def test_write_and_read_only_mutually_exclusive(self):
        """Passing both --write and --read-only is an argparse error (exit 2)."""
        from remarkable_mcp.cli import main

        with patch.object(sys, "argv", ["remarkable-mcp", "--write", "--read-only"]):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 2

    def test_read_only_flag_sets_env(self):
        """--read-only sets REMARKABLE_READ_ONLY=1 before starting the server."""
        from remarkable_mcp import cli

        old = os.environ.pop("REMARKABLE_READ_ONLY", None)
        try:
            with (
                patch.object(sys, "argv", ["remarkable-mcp", "--read-only"]),
                patch("remarkable_mcp.server.run") as mock_run,
            ):
                cli.main()
            mock_run.assert_called_once()
            assert os.environ.get("REMARKABLE_READ_ONLY") == "1"
        finally:
            os.environ.pop("REMARKABLE_READ_ONLY", None)
            if old is not None:
                os.environ["REMARKABLE_READ_ONLY"] = old

    def test_write_flag_is_accepted_noop(self):
        """--write is accepted but does not enable read-only (write stays on)."""
        from remarkable_mcp import cli

        old = os.environ.pop("REMARKABLE_READ_ONLY", None)
        try:
            with (
                patch.object(sys, "argv", ["remarkable-mcp", "--write"]),
                patch("remarkable_mcp.server.run") as mock_run,
            ):
                cli.main()
            mock_run.assert_called_once()
            assert "REMARKABLE_READ_ONLY" not in os.environ
        finally:
            if old is not None:
                os.environ["REMARKABLE_READ_ONLY"] = old

    def test_http_uses_loopback_defaults(self, capsys):
        from remarkable_mcp import cli

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("REMARKABLE_MCP_HOST", "REMARKABLE_MCP_PORT")
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", ["remarkable-mcp", "--http"]),
            patch("remarkable_mcp.server.run") as mock_run,
        ):
            cli.main()

        mock_run.assert_called_once_with(
            transport="streamable-http",
            host="127.0.0.1",
            port=8000,
        )
        assert "WARNING" not in capsys.readouterr().err

    def test_http_warns_for_non_loopback_binding(self, capsys):
        from remarkable_mcp import cli

        with (
            patch.object(
                sys,
                "argv",
                ["remarkable-mcp", "--http", "--host", "192.0.2.10", "--port", "9000"],
            ),
            patch("remarkable_mcp.server.run") as mock_run,
        ):
            cli.main()

        mock_run.assert_called_once_with(
            transport="streamable-http",
            host="192.0.2.10",
            port=9000,
        )
        warning = capsys.readouterr().err
        assert "WARNING" in warning
        assert "no authentication" in warning
        assert "including writes" in warning
        assert "matching '192.0.2.10'" in warning

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "[::]"])
    def test_http_rejects_wildcard_binding(self, host):
        from remarkable_mcp import cli

        with (
            patch.object(sys, "argv", ["remarkable-mcp", "--http", "--host", host]),
            patch("remarkable_mcp.server.run") as mock_run,
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 2
        mock_run.assert_not_called()

    def test_default_transport_security_requires_proxy_header_rewrite(self):
        from mcp.server.transport_security import TransportSecurityMiddleware

        from remarkable_mcp.server import _transport_security_for_host

        middleware = TransportSecurityMiddleware(_transport_security_for_host("127.0.0.1"))
        assert middleware._validate_host("mcp.example.com") is False
        assert middleware._validate_host("127.0.0.1:8000") is True
        assert middleware._validate_origin("https://openwebui.example.com") is False
        assert middleware._validate_origin(None) is True

    def test_runtime_transport_security_matches_explicit_non_loopback_host(self):
        from mcp.server.transport_security import TransportSecurityMiddleware

        import remarkable_mcp.server as server

        security = server._transport_security_for_host("192.0.2.10")
        with patch.object(mcp, "run") as mcp_run:
            server.run(
                transport="streamable-http",
                host="192.0.2.10",
                port=9000,
            )
        mcp_run.assert_called_once_with(
            transport="streamable-http",
            host="192.0.2.10",
            port=9000,
            transport_security=security,
        )
        middleware = TransportSecurityMiddleware(security)
        assert middleware._validate_host("192.0.2.10:9000") is True
        assert middleware._validate_origin("http://192.0.2.10:3000") is True
        assert middleware._validate_host("mcp.example.com") is False
        assert middleware._validate_origin("https://openwebui.example.com") is False

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "[::]"])
    def test_transport_security_rejects_wildcard_host(self, host):
        from remarkable_mcp.server import _transport_security_for_host

        with pytest.raises(ValueError, match="Wildcard"):
            _transport_security_for_host(host)

    def test_read_only_instructions_do_not_advertise_markdown_writeback(self):
        from remarkable_mcp.server import _build_instructions

        with patch.dict(os.environ, {"REMARKABLE_READ_ONLY": "1"}):
            instructions = _build_instructions()
        assert "remarkable_markdown_to_pdf" not in instructions

    def test_cloud_write_instructions_advertise_author(self):
        from remarkable_mcp.server import _build_instructions

        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "REMARKABLE_USE_SSH",
                "REMARKABLE_USE_USB_WEB",
                "REMARKABLE_LOCAL_DIR",
                "REMARKABLE_USE_LOCAL_DIR",
                "REMARKABLE_READ_ONLY",
            )
        }
        with patch.dict(os.environ, env, clear=True):
            instructions = _build_instructions()
        cloud_section = instructions.split("## Cloud Mode (Active)", 1)[1]
        assert "remarkable_author(method" in cloud_section

    def test_http_preserves_explicit_ssh_key(self):
        from remarkable_mcp import cli

        old_key = os.environ.pop("REMARKABLE_SSH_KEY", None)
        try:
            with (
                patch.object(
                    sys,
                    "argv",
                    [
                        "remarkable-mcp",
                        "--ssh",
                        "--ssh-key",
                        "~/.ssh/remarkable",
                        "--http",
                    ],
                ),
                patch("remarkable_mcp.server.run"),
            ):
                cli.main()
            assert os.environ["REMARKABLE_SSH_KEY"] == "~/.ssh/remarkable"
        finally:
            os.environ.pop("REMARKABLE_SSH_KEY", None)
            os.environ.pop("REMARKABLE_USE_SSH", None)
            if old_key is not None:
                os.environ["REMARKABLE_SSH_KEY"] = old_key

    def test_host_and_port_require_http(self):
        from remarkable_mcp.cli import main

        with patch.object(sys, "argv", ["remarkable-mcp", "--port", "8001"]):
            with pytest.raises(SystemExit) as exc:
                main()
        assert exc.value.code == 2


class TestCanvasWrite:
    """Test the remarkable_author tool (method="draw" stroke write-back, SSH-first).

    The default cloud import already registers the tool; each test patches
    REMARKABLE_USE_SSH at call time so the impl takes the SSH path.
    """

    def _mock_doc(self):
        doc = Mock()
        doc.VissibleName = "Sketchbook"
        doc.ID = "doc-abc"
        doc.Parent = ""
        doc.is_folder = False
        doc.is_cloud_archived = False
        return doc

    @pytest.mark.asyncio
    async def test_empty_strokes_rejected(self):
        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch(
                "remarkable_mcp.write_tools.get_rmapi",
                side_effect=AssertionError("invalid requests must not resolve a client"),
            ),
        ):
            result = await _call_tool(
                "remarkable_author",
                {"method": "draw", "document": "Sketchbook", "page": 1, "strokes": []},
            )
            data = json.loads(result.content[0].text)
            assert data["_error"]["type"] == "no_strokes"

    @pytest.mark.asyncio
    async def test_unknown_method_is_educational(self):
        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch(
                "remarkable_mcp.write_tools.get_rmapi",
                side_effect=AssertionError("invalid requests must not resolve a client"),
            ),
        ):
            result = await _call_tool("remarkable_author", {"method": "frobnicate"})
            data = json.loads(result.content[0].text)
            assert data["_error"]["type"] == "unknown_method"
            assert "draw" in data["_error"]["did_you_mean"]

    @pytest.mark.asyncio
    async def test_missing_layer_autocreates_overlay(self):
        """A page with no .rm overlay gets a blank drawable layer created automatically."""
        import remarkable_mcp.strokes as strokes_mod
        import remarkable_mcp.write_tools as wt

        doc = self._mock_doc()
        content = json.dumps({"cPages": {"pages": [{"id": "page-1"}]}, "fileType": "pdf"})

        def fake_scp(path):
            if path.endswith(".content"):
                return content.encode()
            return None  # page .rm absent

        client = Mock(
            spec=[
                "get_meta_items",
                "_scp_download",
                "_ssh_command",
                "mark_operation_dirty",
            ]
        )
        client.get_meta_items.return_value = [doc]
        client._scp_download.side_effect = fake_scp

        writes = {}

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", lambda ssh, p, d: writes.__setitem__(p, d)),
            patch.object(wt, "_restart_xochitl") as mock_restart,
            patch.object(
                strokes_mod,
                "page_geometry",
                lambda b: {
                    "paper_width": 1404,
                    "paper_height": 1872,
                    "has_scene_info": False,
                    "has_layer": True,
                },
            ),
            patch.object(
                strokes_mod, "append_strokes", lambda original, strokes: original + b"NEW"
            ),
        ):
            result = await _call_tool(
                "remarkable_author",
                {
                    "method": "draw",
                    "document": "Sketchbook",
                    "page": 1,
                    "strokes": [{"points": [[0.1, 0.2], [0.8, 0.2]], "tool": "fineliner"}],
                },
            )
            data = json.loads(result.content[0].text)
            assert data["written"] is True
            assert data["created_overlay"] is True
            rm = f"{wt.XOCHITL_PATH}/doc-abc/page-1.rm"
            # The overlay was written; nothing pre-existed, so no .bak.
            assert rm in writes
            assert (rm + ".bak") not in writes
            mock_restart.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("defer_restart", [False, True])
    async def test_happy_path_appends_and_backs_up(self, defer_restart):
        """Strokes are appended, the pristine original is backed up once, xochitl restarts."""
        import remarkable_mcp.strokes as strokes_mod
        import remarkable_mcp.write_tools as wt

        doc = self._mock_doc()
        content = json.dumps(
            {"cPages": {"pages": [{"id": "page-1"}, {"id": "page-2"}]}, "fileType": "notebook"}
        )

        def fake_scp(path):
            if path.endswith(".content"):
                return content.encode()
            if path.endswith("/page-1.rm"):
                return b"ORIGINAL_RM_BYTES"
            return None

        client = Mock(
            spec=[
                "get_meta_items",
                "_scp_download",
                "_ssh_command",
                "mark_operation_dirty",
            ]
        )
        client.get_meta_items.return_value = [doc]
        client._scp_download.side_effect = fake_scp
        client._ssh_command.return_value = "no"  # .bak does not exist yet

        writes = {}

        def fake_write(ssh, remote_path, data):
            writes[remote_path] = data

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", fake_write),
            patch.object(wt, "_restart_xochitl") as mock_restart,
            patch.object(
                strokes_mod,
                "page_geometry",
                lambda b: {
                    "paper_width": 1404,
                    "paper_height": 1872,
                    "has_scene_info": True,
                    "has_layer": True,
                },
            ),
            patch.object(
                strokes_mod, "append_strokes", lambda original, strokes: original + b"NEW"
            ),
        ):
            result = await _call_tool(
                "remarkable_author",
                {
                    "method": "draw",
                    "document": "Sketchbook",
                    "page": 1,
                    "strokes": [
                        {
                            "points": [[0.1, 0.2], [0.8, 0.2]],
                            "tool": "highlighter",
                            "color": "yellow",
                        }
                    ],
                    "ui_submitted": True,
                    "defer_restart": defer_restart,
                },
            )
            data = json.loads(result.content[0].text)
            assert data["written"] is True
            assert data["page"] == 1
            assert data["total_pages"] == 2
            assert data["strokes_added"] == 1
            assert data["paper_size"] == [1404, 1872]
            assert data["ui_submitted"] is True
            assert data["created_overlay"] is False
            assert data["refresh_pending"] is defer_restart
            if defer_restart:
                mock_restart.assert_not_called()
                assert "remarkable_refresh" in data["_hint"]
            else:
                mock_restart.assert_called_once()
            # Pristine original backed up, then the appended bytes written.
            bak = f"{wt.XOCHITL_PATH}/doc-abc/page-1.rm.bak"
            rm = f"{wt.XOCHITL_PATH}/doc-abc/page-1.rm"
            assert writes[bak] == b"ORIGINAL_RM_BYTES"
            assert writes[rm] == b"ORIGINAL_RM_BYTESNEW"

    @pytest.mark.asyncio
    async def test_epub_warns_about_reflow(self):
        """Annotating a reflowable EPUB surfaces a drift caveat in the response."""
        import remarkable_mcp.strokes as strokes_mod
        import remarkable_mcp.write_tools as wt

        doc = self._mock_doc()
        content = json.dumps({"cPages": {"pages": [{"id": "page-1"}]}, "fileType": "epub"})

        def fake_scp(path):
            if path.endswith(".content"):
                return content.encode()
            if path.endswith("/page-1.rm"):
                return b"ORIGINAL_RM_BYTES"
            return None

        client = Mock(spec=["get_meta_items", "_scp_download", "_ssh_command"])
        client.get_meta_items.return_value = [doc]
        client._scp_download.side_effect = fake_scp
        client._ssh_command.return_value = "yes"  # .bak already exists

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", lambda *a: None),
            patch.object(wt, "_restart_xochitl"),
            patch.object(
                strokes_mod,
                "page_geometry",
                lambda b: {
                    "paper_width": 1404,
                    "paper_height": 1872,
                    "has_scene_info": True,
                    "has_layer": True,
                },
            ),
            patch.object(
                strokes_mod, "append_strokes", lambda original, strokes: original + b"NEW"
            ),
        ):
            result = await _call_tool(
                "remarkable_author",
                {
                    "method": "draw",
                    "document": "Sketchbook",
                    "page": 1,
                    "strokes": [{"points": [[0.1, 0.2], [0.8, 0.2]], "tool": "highlighter"}],
                },
            )
            data = json.loads(result.content[0].text)
            assert data["written"] is True
            assert "caveat" in data and "EPUB" in data["caveat"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("defer_restart", [False, True])
    async def test_add_page_appends_blank_page(self, defer_restart):
        """method="add_page" uploads a blank .rm and grows the notebook's .content."""
        import remarkable_mcp.write_tools as wt

        doc = self._mock_doc()
        content = json.dumps(
            {
                "cPages": {
                    "pages": [{"id": "p1", "idx": {"timestamp": "1:2", "value": "ba"}}],
                    "uuids": [{"first": "4ceffb02-db05-55dc-bf8b-c2aeb505a8e6", "second": 1}],
                },
                "fileType": "notebook",
                "pageCount": 1,
            }
        )

        def fake_scp(path):
            if path.endswith(".content"):
                return content.encode()
            return None

        client = Mock(spec=["get_meta_items", "_scp_download", "_ssh_command"])
        client.get_meta_items.return_value = [doc]
        client._scp_download.side_effect = fake_scp

        writes = {}
        contents = {}

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", lambda ssh, p, d: writes.__setitem__(p, d)),
            patch.object(wt, "_write_content_file", lambda ssh, u, d: contents.__setitem__(u, d)),
            patch.object(wt, "_restart_xochitl") as mock_restart,
            patch.object(wt, "_invalidate_client_cache", lambda c: None),
        ):
            result = await _call_tool(
                "remarkable_author",
                {
                    "method": "add_page",
                    "document": "Sketchbook",
                    "defer_restart": defer_restart,
                },
            )
            data = json.loads(result.content[0].text)
            assert data["added"] is True
            assert data["page_added"] == 2
            assert data["total_pages"] == 2
            assert data["refresh_pending"] is defer_restart
            if defer_restart:
                mock_restart.assert_not_called()
                assert "remarkable_refresh" in data["_hint"]
            else:
                mock_restart.assert_called_once()
            assert any(p.endswith(".rm") for p in writes)
            assert contents["doc-abc"]["pageCount"] == 2
            pages = contents["doc-abc"]["cPages"]["pages"]
            assert len(pages) == 2
            assert pages[1]["idx"]["value"] == "bb"

    @pytest.mark.asyncio
    async def test_add_page_rejects_non_notebook(self):
        """Adding a page to a PDF (flat pages list) returns an educational error."""
        import remarkable_mcp.write_tools as wt

        doc = self._mock_doc()
        content = json.dumps({"pages": ["p1", "p2"], "fileType": "pdf"})

        def fake_scp(path):
            if path.endswith(".content"):
                return content.encode()
            return None

        client = Mock(spec=["get_meta_items", "_scp_download", "_ssh_command"])
        client.get_meta_items.return_value = [doc]
        client._scp_download.side_effect = fake_scp

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
        ):
            result = await _call_tool(
                "remarkable_author", {"method": "add_page", "document": "Sketchbook"}
            )
            data = json.loads(result.content[0].text)
            assert data["_error"]["type"] == "not_a_notebook"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("defer_restart", [False, True])
    async def test_create_document_blank(self, defer_restart):
        """method="create_document" scaffolds a notebook (.rm + .content + .metadata)."""
        import remarkable_mcp.write_tools as wt

        client = Mock(
            spec=[
                "get_meta_items",
                "_scp_download",
                "_ssh_command",
                "mark_operation_dirty",
            ]
        )
        client.get_meta_items.return_value = []

        writes = {}
        contents = {}
        metas = {}

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", lambda ssh, p, d: writes.__setitem__(p, d)),
            patch.object(wt, "_write_content_file", lambda ssh, u, d: contents.__setitem__(u, d)),
            patch.object(wt, "_write_metadata", lambda ssh, u, d: metas.__setitem__(u, d)),
            patch.object(wt, "_restart_xochitl") as mock_restart,
            patch.object(wt, "_invalidate_client_cache", lambda c: None),
        ):
            result = await _call_tool(
                "remarkable_author",
                {
                    "method": "create_document",
                    "name": "My notes",
                    "defer_restart": defer_restart,
                },
            )
            data = json.loads(result.content[0].text)
            assert data["created"] is True
            assert data["document"] == "My notes"
            assert data["total_pages"] == 1
            assert data["has_text"] is False
            uid = data["document_id"]
            assert uid in contents and uid in metas
            assert contents[uid]["fileType"] == "notebook"
            assert contents[uid]["pageCount"] == 1
            assert metas[uid]["visibleName"] == "My notes"
            assert metas[uid]["type"] == "DocumentType"
            assert any(p.endswith(".rm") for p in writes)
            assert data["refresh_pending"] is defer_restart
            if defer_restart:
                mock_restart.assert_not_called()
                assert "remarkable_refresh" in data["_hint"]
            else:
                mock_restart.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_document_with_text_seeds_first_page(self):
        """Seeding text sets has_text; the typed text renders in the canvas preview."""
        import remarkable_mcp.write_tools as wt

        client = Mock(
            spec=[
                "get_meta_items",
                "_scp_download",
                "_ssh_command",
                "mark_operation_dirty",
            ]
        )
        client.get_meta_items.return_value = []

        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", lambda ssh, p, d: None),
            patch.object(wt, "_write_content_file", lambda ssh, u, d: None),
            patch.object(wt, "_write_metadata", lambda ssh, u, d: None),
            patch.object(wt, "_restart_xochitl"),
            patch.object(wt, "_invalidate_client_cache", lambda c: None),
        ):
            result = await _call_tool(
                "remarkable_author",
                {"method": "create_document", "name": "My notes", "text": "Agenda"},
            )
            data = json.loads(result.content[0].text)
            assert data["has_text"] is True

    @pytest.mark.asyncio
    async def test_create_document_requires_name(self):
        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch(
                "remarkable_mcp.write_tools.get_rmapi",
                side_effect=AssertionError("invalid requests must not resolve a client"),
            ),
        ):
            result = await _call_tool("remarkable_author", {"method": "create_document"})
            data = json.loads(result.content[0].text)
            assert data["_error"]["type"] == "missing_parameter"


class TestSSHPageEdit:
    """remarkable_author erase and set_text over SSH."""

    def _client(self, file_type="notebook", page_bytes=None):
        doc = Mock()
        doc.VissibleName = "Sketchbook"
        doc.ID = "doc-abc"
        doc.Parent = ""
        doc.is_folder = False
        content = json.dumps({"cPages": {"pages": [{"id": "page-1"}]}, "fileType": file_type})

        def fake_scp(path):
            if path.endswith(".content"):
                return content.encode()
            if path.endswith("/page-1.rm"):
                return page_bytes
            return None

        client = Mock(spec=["get_meta_items", "_scp_download", "_ssh_command"])
        client.get_meta_items.return_value = [doc]
        client._scp_download.side_effect = fake_scp
        client._ssh_command.return_value = "no"  # no .bak yet
        return client

    async def _author(self, client, arguments):
        import remarkable_mcp.write_tools as wt

        writes = {}
        with (
            patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            patch.object(wt, "get_rmapi", lambda: client),
            patch.object(wt, "_write_remote_bytes", lambda ssh, p, d: writes.__setitem__(p, d)),
            patch.object(wt, "_restart_xochitl") as restart,
        ):
            result = await _call_tool("remarkable_author", arguments)
        return json.loads(result.content[0].text), writes, restart

    def _inked_page(self):
        from remarkable_mcp import notebooks as nb
        from remarkable_mcp import strokes as strokes_mod

        return strokes_mod.append_strokes(nb.page_rm_bytes("Agenda"), [_STROKE_A, _STROKE_B])

    @pytest.mark.asyncio
    async def test_erase_backs_up_and_rewrites_the_page(self):
        import remarkable_mcp.write_tools as wt

        original = self._inked_page()
        client = self._client(page_bytes=original)

        data, writes, restart = await self._author(
            client,
            {"method": "erase", "document": "Sketchbook", "page": 1, "region": [0, 0, 1, 0.3]},
        )

        rm = f"{wt.XOCHITL_PATH}/doc-abc/page-1.rm"
        assert data["erased"] == 1
        assert data["transport"] == "ssh"
        assert data["refresh_pending"] is False
        assert writes[rm + ".bak"] == original
        assert len(_page_lines(writes[rm])) == 1
        restart.assert_called_once()

    @pytest.mark.asyncio
    async def test_erase_without_match_writes_nothing(self):
        client = self._client(page_bytes=self._inked_page())

        data, writes, restart = await self._author(
            client,
            {"method": "erase", "document": "Sketchbook", "page": 1, "region": [0.9, 0, 1, 0.01]},
        )

        assert data["erased"] == 0
        assert data["refresh_pending"] is False
        assert "unchanged" in data["_hint"]
        assert writes == {}
        restart.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("defer_restart", [False, True])
    async def test_set_text_seeds_a_missing_page(self, defer_restart, tmp_path):
        import remarkable_mcp.write_tools as wt
        from remarkable_mcp.extract import extract_text_from_rm_file

        client = self._client(page_bytes=None)

        data, writes, restart = await self._author(
            client,
            {
                "method": "set_text",
                "document": "Sketchbook",
                "page": 1,
                "text": "# Plan",
                "defer_restart": defer_restart,
            },
        )

        rm = f"{wt.XOCHITL_PATH}/doc-abc/page-1.rm"
        assert data["created_page"] is True
        assert data["detached_annotations"] == 0
        assert data["refresh_pending"] is defer_restart
        assert list(writes) == [rm]
        path = tmp_path / "page.rm"
        path.write_bytes(writes[rm])
        assert extract_text_from_rm_file(path) == ["# Plan"]
        assert restart.called is not defer_restart

    @pytest.mark.asyncio
    async def test_set_text_on_pdf_is_refused(self):
        client = self._client(file_type="pdf", page_bytes=self._inked_page())

        data, writes, restart = await self._author(
            client, {"method": "set_text", "document": "Sketchbook", "page": 1, "text": "x"}
        )

        assert data["_error"]["type"] == "not_a_notebook"
        assert writes == {}
        restart.assert_not_called()

    @pytest.mark.asyncio
    async def test_unreadable_page_is_structured(self):
        client = self._client(page_bytes=b"not a page")

        data, writes, _ = await self._author(
            client, {"method": "erase", "document": "Sketchbook", "page": 1}
        )

        assert data["_error"]["type"] == "page_edit_failed"
        assert writes == {}


class TestNotebookBuilders:
    """Pure-logic tests for remarkable_mcp.notebooks (no transport)."""

    def test_blank_page_is_drawable(self):
        import io

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp import strokes as s

        raw = nb.blank_page_rm_bytes()
        blocks = list(s.read_blocks(io.BytesIO(raw)))
        assert s.find_target_layer(blocks) is not None

    def test_text_page_is_drawable_and_appendable(self):
        import io

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp import strokes as s

        raw = nb.page_rm_bytes("Hello\nWorld")
        blocks = list(s.read_blocks(io.BytesIO(raw)))
        assert s.find_target_layer(blocks) is not None
        out = s.append_strokes(
            raw, [{"points": [[0.1, 0.1], [0.5, 0.5]], "tool": "fineliner", "color": "black"}]
        )
        assert out.startswith(raw)

    def test_next_page_idx_sequence(self):
        from remarkable_mcp import notebooks as nb

        assert nb.next_page_idx([]) == "ba"
        vals = []
        for _ in range(5):
            vals.append(nb.next_page_idx(vals))
        assert vals == ["ba", "bb", "bc", "bd", "be"]
        assert nb.next_page_idx(["bz"]) == "bza"

    def test_new_notebook_content_shape(self):
        from remarkable_mcp import notebooks as nb

        au = nb.new_uuid()
        pid = nb.new_uuid()
        c = nb.new_notebook_content([pid], au)
        assert c["fileType"] == "notebook"
        assert c["formatVersion"] == 2
        assert c["pageCount"] == 1
        assert c["cPages"]["pages"][0]["id"] == pid
        assert c["cPages"]["pages"][0]["idx"]["value"] == "ba"
        assert c["cPages"]["uuids"][0]["first"] == au
        # serializable
        json.dumps(c)

    def test_content_author_uuid_matches_rm(self):
        import io

        from rmscene.scene_stream import AuthorIdsBlock

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp import strokes as s

        au = nb.new_uuid()
        raw = nb.blank_page_rm_bytes(author_uuid=au)
        blocks = list(s.read_blocks(io.BytesIO(raw)))
        author_block = next(b for b in blocks if isinstance(b, AuthorIdsBlock))
        c = nb.new_notebook_content([nb.new_uuid()], au)
        assert c["cPages"]["uuids"][0]["first"] == str(author_block.author_uuids[1])

    def test_append_page_to_content_grows(self):
        from remarkable_mcp import notebooks as nb

        au = nb.new_uuid()
        c = nb.new_notebook_content([nb.new_uuid()], au)
        res = nb.append_page_to_content(c, nb.new_uuid())
        assert res["page_index"] == 2
        assert res["total_pages"] == 2
        assert c["pageCount"] == 2
        assert c["cPages"]["pages"][1]["idx"]["value"] == "bb"

    @pytest.mark.parametrize(
        "content, expected",
        [
            ({"cPages": {"uuids": [{"first": "A1B2C3D4-0000-4000-8000-000000000001"}]}}, True),
            ({"cPages": {"uuids": [{"first": "not-a-uuid"}]}}, False),
            ({"cPages": {"uuids": []}}, False),
            ({"pages": ["a"]}, False),
        ],
        ids=["valid", "malformed", "empty", "no-cpages"],
    )
    def test_content_author_uuid(self, content, expected):
        from remarkable_mcp import notebooks as nb

        author = nb.content_author_uuid(content)
        if expected:
            assert author == "a1b2c3d4-0000-4000-8000-000000000001"
        else:
            assert author is None

    def test_append_page_rejects_non_notebook(self):
        from remarkable_mcp import notebooks as nb

        with pytest.raises(ValueError):
            nb.append_page_to_content({"pages": ["a", "b"], "fileType": "pdf"}, "x")

    def test_metadata_shape(self):
        from remarkable_mcp import notebooks as nb

        m = nb.new_document_metadata("Hello", parent="folder-uuid")
        assert m["visibleName"] == "Hello"
        assert m["type"] == "DocumentType"
        assert m["parent"] == "folder-uuid"
        assert m["deleted"] is False
        assert m["metadatamodified"] is True
        json.dumps(m)


class TestGetDocumentFileType:
    """Pure-logic tests for extract.get_document_file_type (zip .content reader)."""

    def _zip_with_content(self, content):
        import json as _json
        import tempfile
        import zipfile as _zip
        from pathlib import Path

        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as ztmp:
            zpath = Path(ztmp.name)
        with _zip.ZipFile(zpath, "w") as zf:
            if content is not None:
                zf.writestr("doc.content", _json.dumps(content))
        return zpath

    def test_reads_notebook_file_type(self):
        from remarkable_mcp.extract import get_document_file_type

        zpath = self._zip_with_content({"fileType": "notebook", "formatVersion": 2})
        try:
            assert get_document_file_type(zpath) == "notebook"
        finally:
            zpath.unlink(missing_ok=True)

    def test_reads_pdf_file_type(self):
        from remarkable_mcp.extract import get_document_file_type

        zpath = self._zip_with_content({"fileType": "pdf"})
        try:
            assert get_document_file_type(zpath) == "pdf"
        finally:
            zpath.unlink(missing_ok=True)

    def test_missing_content_returns_empty(self):
        from remarkable_mcp.extract import get_document_file_type

        zpath = self._zip_with_content(None)  # no .content entry
        try:
            assert get_document_file_type(zpath) == ""
        finally:
            zpath.unlink(missing_ok=True)

    def test_bad_zip_returns_empty(self):
        import tempfile
        from pathlib import Path

        from remarkable_mcp.extract import get_document_file_type

        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as ztmp:
            ztmp.write(b"not a zip")
            zpath = Path(ztmp.name)
        try:
            assert get_document_file_type(zpath) == ""
        finally:
            zpath.unlink(missing_ok=True)


class TestRestartXochitl:
    """_restart_xochitl avoids firmware restart limits and proves recovery."""

    @staticmethod
    def _ssh_client(is_active_sequence, boot_ids=None):
        """Mock SSHClient whose `_ssh_command` dispatches on the command text.

        `is_active_sequence` is consumed one entry per `systemctl is-active`
        call: a string is returned as stdout; a RuntimeError instance is raised
        (mirroring how the SSH layer surfaces a non-zero `is-active` exit while
        the unit is still activating).
        """
        states = iter(is_active_sequence)
        boots = iter(boot_ids or ["boot-a\n"] * 20)
        calls = []

        def _command(command, timeout=30):
            calls.append(command)
            if command == "systemctl is-active xochitl":
                state = next(states)
                if isinstance(state, Exception):
                    raise state
                return state
            if command == "cat /proc/sys/kernel/random/boot_id":
                return next(boots)
            return ""

        client = Mock(
            spec=[
                "_ssh_command",
                "probe_fresh_session",
                "effective_host",
                "host",
            ]
        )
        client.host = "10.11.99.1"
        client._ssh_command.side_effect = _command
        client.probe_fresh_session.side_effect = _command
        client.effective_host.return_value = "10.11.99.1"
        client.calls = calls
        return client

    def test_restarts_then_reports_ready_on_first_active(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(["active\n", "active\n", "active\n"])
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False),
            patch("remarkable_mcp.write_tools.time.sleep") as mock_sleep,
        ):
            write_tools._restart_xochitl(client)

        reset_index = client.calls.index("systemctl reset-failed xochitl")
        assert client.calls[reset_index + 1] == "systemctl restart xochitl"
        assert client.calls.count("systemctl is-active xochitl") == 3
        assert client.probe_fresh_session.call_count == 4
        client.effective_host.assert_called_once_with()
        mock_sleep.assert_called_once_with(write_tools._RESTART_SETTLE_SECONDS)

    def test_polls_until_active(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(
            ["active\n", "activating\n", "activating\n", "active\n", "active\n"]
        )
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False),
            patch("remarkable_mcp.write_tools.time.sleep") as mock_sleep,
        ):
            write_tools._restart_xochitl(client)

        is_active_calls = [c for c in client.calls if c == "systemctl is-active xochitl"]
        assert len(is_active_calls) == 5
        sleeps = [c.args[0] for c in mock_sleep.call_args_list]
        assert sleeps == [
            write_tools._RESTART_POLL_INTERVAL,
            write_tools._RESTART_POLL_INTERVAL,
            write_tools._RESTART_SETTLE_SECONDS,
        ]

    def test_command_failure_is_treated_as_not_ready(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(
            ["active\n", RuntimeError("SSH command failed"), "active\n", "active\n"]
        )
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False),
            patch("remarkable_mcp.write_tools.time.sleep"),
        ):
            write_tools._restart_xochitl(client)

        assert len([c for c in client.calls if c == "systemctl is-active xochitl"]) == 4

    def test_wait_ready_false_skips_poll(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(["active\n"])
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open") as mock_web,
            patch("remarkable_mcp.write_tools.time.sleep") as mock_sleep,
        ):
            write_tools._restart_xochitl(client, wait_ready=False)

        assert client.calls == [
            "systemctl is-active xochitl",
            "cat /proc/sys/kernel/random/boot_id",
            "systemctl reset-failed xochitl",
            "systemctl restart xochitl",
        ]
        mock_web.assert_not_called()
        mock_sleep.assert_not_called()

    def test_four_restarts_inside_limit_window_reset_before_each_start(self):
        from remarkable_mcp import write_tools

        calls = []
        starts_in_window = 3

        def command(command, timeout=30):
            nonlocal starts_in_window
            calls.append(command)
            if command == "systemctl is-active xochitl":
                return "active\n"
            if command == "cat /proc/sys/kernel/random/boot_id":
                return "boot-a\n"
            if command == "systemctl reset-failed xochitl":
                starts_in_window = 0
                return ""
            if command == "systemctl restart xochitl":
                starts_in_window += 1
                if starts_in_window >= 4:
                    raise RuntimeError("start-limit-hit")
                return ""
            raise AssertionError(command)

        client = Mock(spec=["_ssh_command", "host"])
        client.host = "10.11.99.1"
        client._ssh_command.side_effect = command

        for _ in range(4):
            write_tools._restart_xochitl(client, wait_ready=False)

        restart_indexes = [
            index for index, command in enumerate(calls) if command == "systemctl restart xochitl"
        ]
        assert len(restart_indexes) == 4
        assert all(
            calls[index - 1] == "systemctl reset-failed xochitl" for index in restart_indexes
        )

    def test_reset_failure_is_attributed_and_restart_is_not_attempted(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(["active\n"])
        original = client._ssh_command.side_effect

        def dispatch(command, timeout=30):
            if command == "systemctl reset-failed xochitl":
                client.calls.append(command)
                raise RuntimeError("permission denied")
            return original(command, timeout)

        client._ssh_command.side_effect = dispatch
        with pytest.raises(RuntimeError, match="clear xochitl's systemd start limiter"):
            write_tools._restart_xochitl(client, wait_ready=False)

        assert "systemctl restart xochitl" not in client.calls

    def test_start_limit_restart_failure_surfaces_emergency_reboot_risk(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(["active\n"])
        original = client._ssh_command.side_effect

        def dispatch(command, timeout=30):
            if command == "systemctl restart xochitl":
                client.calls.append(command)
                raise RuntimeError("xochitl.service: Failed with result 'start-limit-hit'")
            return original(command, timeout)

        client._ssh_command.side_effect = dispatch
        with pytest.raises(RuntimeError, match="emergency.target"):
            write_tools._restart_xochitl(client, wait_ready=False)

    def test_boot_id_change_reports_emergency_reboot(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(
            ["active\n"],
            boot_ids=["boot-a\n", "boot-b\n"],
        )
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False),
            pytest.raises(RuntimeError, match="boot ID changed.*emergency"),
        ):
            write_tools._restart_xochitl(client)

    def test_usb_web_is_required_only_when_reachable_before_restart(self):
        from remarkable_mcp import write_tools

        no_web_client = self._ssh_client(["active\n", "active\n", "active\n"])
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False) as no_web,
            patch("remarkable_mcp.write_tools.time.sleep"),
        ):
            write_tools._restart_xochitl(no_web_client)
        no_web.assert_called_once()

        web_client = self._ssh_client(
            ["active\n", "active\n", "active\n", "active\n"],
        )
        with (
            patch(
                "remarkable_mcp.write_tools._tcp_port_open",
                side_effect=[True, False, True, True],
            ) as web,
            patch("remarkable_mcp.write_tools.time.sleep"),
        ):
            write_tools._restart_xochitl(web_client)
        assert web.call_count == 4

    def test_single_active_probe_cannot_report_false_success(self):
        from remarkable_mcp import write_tools

        client = self._ssh_client(
            ["active\n", "active\n", "activating\n", "activating\n"],
        )
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False),
            patch("remarkable_mcp.write_tools._RESTART_READY_TIMEOUT", 2),
            patch("remarkable_mcp.write_tools._RESTART_POLL_INTERVAL", 1),
            patch("remarkable_mcp.write_tools._RESTART_SETTLE_SECONDS", 0),
            patch("remarkable_mcp.write_tools.time.monotonic", side_effect=lambda: now[0]),
            patch("remarkable_mcp.write_tools.time.sleep", side_effect=sleep),
            pytest.raises(RuntimeError, match="did not sustain"),
        ):
            write_tools._restart_xochitl(client)

    def test_restart_settle_blocks_other_ssh_operations(self):
        from remarkable_mcp import write_tools
        from remarkable_mcp.ssh import SSHClient

        client = SSHClient()
        settle_started = threading.Event()
        release_settle = threading.Event()

        def fake_command(command, timeout, *, fresh_connection=False):
            if command == "systemctl is-active xochitl":
                return "active\n"
            if command == "cat /proc/sys/kernel/random/boot_id":
                return "boot-a\n"
            return ""

        def fake_sleep(seconds):
            if seconds == write_tools._RESTART_SETTLE_SECONDS:
                settle_started.set()
                assert release_settle.wait(2)

        client._ssh_command_unlocked = fake_command
        client.effective_host = lambda: "10.11.99.1"
        with (
            patch("remarkable_mcp.write_tools._tcp_port_open", return_value=False),
            patch("remarkable_mcp.write_tools.time.sleep", side_effect=fake_sleep),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            restart = executor.submit(write_tools._restart_xochitl, client)
            assert settle_started.wait(1)
            competing = executor.submit(client._ssh_command, "echo ok", 5)
            assert not competing.done()
            release_settle.set()
            restart.result(timeout=2)
            assert competing.result(timeout=2) == ""


class TestDeferRestart:
    """Writes can defer the xochitl restart so a batch refreshes once.

    Each write normally restarts xochitl; deferral lets N writes skip their
    restarts and apply them all with a single remarkable_refresh, turning N
    rescans (and N races) into one.
    """

    # Tool names registered by register_write_tools(); popped between tests so
    # repeated registration across the suite stays hermetic.
    _REGISTERED = [
        "remarkable_upload",
        "remarkable_mkdir",
        "remarkable_move",
        "remarkable_rename",
        "remarkable_delete",
        "remarkable_refresh",
        "remarkable_author",
    ]

    @classmethod
    def _cleanup_tools(cls):
        for name in cls._REGISTERED:
            mcp._tool_manager._tools.pop(name, None)

    @staticmethod
    def _make_ssh_client():
        client = Mock(
            spec=[
                "get_meta_items",
                "_ssh_command",
                "_scp_download",
                "mark_operation_dirty",
                "_documents",
                "_documents_by_id",
            ]
        )
        client.get_meta_items.return_value = []
        return client

    def test_defer_restart_enabled_reads_env(self, monkeypatch):
        from remarkable_mcp import write_tools

        monkeypatch.delenv("REMARKABLE_DEFER_RESTART", raising=False)
        assert write_tools._defer_restart_enabled() is False
        monkeypatch.setenv("REMARKABLE_DEFER_RESTART", "1")
        assert write_tools._defer_restart_enabled() is True

    def test_maybe_restart_honors_per_call_defer(self):
        from remarkable_mcp import write_tools

        client = self._make_ssh_client()
        with (
            patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
            patch("remarkable_mcp.write_tools._defer_restart_enabled", return_value=False),
        ):
            assert write_tools._maybe_restart_xochitl(client, defer_restart=True) is False
            mock_restart.assert_not_called()
            assert write_tools._maybe_restart_xochitl(client, defer_restart=False) is True
            mock_restart.assert_called_once_with(client)

    def test_maybe_restart_honors_env_defer(self):
        from remarkable_mcp import write_tools

        client = self._make_ssh_client()
        with (
            patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
            patch("remarkable_mcp.write_tools._defer_restart_enabled", return_value=True),
        ):
            # env defers even though the per-call argument is False
            assert write_tools._maybe_restart_xochitl(client, defer_restart=False) is False
            mock_restart.assert_not_called()

    def test_deferred_cache_tracks_add_update_and_delete(self):
        from remarkable_mcp.ssh import Document, SSHClient
        from remarkable_mcp.write_tools import _update_deferred_ssh_cache

        client = SSHClient()
        original = Document(
            id="doc-1",
            hash="doc-1",
            name="Original",
            doc_type="DocumentType",
            parent="",
        )
        client._documents = [original]
        client._documents_by_id = {original.ID: original}
        client._file_type_cache = {original.ID: "pdf"}

        created = Document(
            id="doc-2",
            hash="doc-2",
            name="Created",
            doc_type="DocumentType",
            parent="folder-1",
        )
        _update_deferred_ssh_cache(client, False, document=created, file_type="notebook")
        assert client.get_doc("doc-2") is created
        assert client.get_file_type(created) == "notebook"

        created.name = "Renamed"
        created.parent = ""
        _update_deferred_ssh_cache(client, False, document=created)
        assert client.get_doc("doc-2").VissibleName == "Renamed"
        assert client.get_doc("doc-2").Parent == ""

        _update_deferred_ssh_cache(client, False, remove_id="doc-2")
        assert client.get_doc("doc-2") is None
        assert "doc-2" not in client._file_type_cache
        assert client.get_doc("doc-1") is original

    def test_deferred_cache_reads_documents_after_acquiring_lock(self):
        from remarkable_mcp.ssh import Document, SSHClient
        from remarkable_mcp.write_tools import _update_deferred_ssh_cache

        client = SSHClient()
        stale = Document(
            id="stale",
            hash="stale",
            name="Stale",
            doc_type="DocumentType",
        )
        current = Document(
            id="current",
            hash="current",
            name="Current",
            doc_type="DocumentType",
        )
        client._documents = [stale]
        client._documents_by_id = {stale.ID: stale}

        class SwapOnEnter:
            def __enter__(self):
                client._documents = [current]
                client._documents_by_id = {current.ID: current}

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        client._metadata_lock = SwapOnEnter()

        _update_deferred_ssh_cache(client, False, remove_id=current.ID)

        assert client._documents == []
        assert client._documents_by_id == {}

    def test_restart_invalidates_deferred_cache(self):
        from remarkable_mcp.ssh import Document, SSHClient
        from remarkable_mcp.write_tools import _update_deferred_ssh_cache

        client = SSHClient()
        doc = Document(
            id="doc-1",
            hash="doc-1",
            name="One",
            doc_type="DocumentType",
        )
        client._documents = [doc]
        client._documents_by_id = {doc.ID: doc}
        client._file_type_cache = {doc.ID: "pdf"}

        _update_deferred_ssh_cache(client, True, document=doc)

        assert client._documents == []
        assert client._documents_by_id == {}
        assert client._file_type_cache is None

    def test_local_dir_invalidation_preserves_reload_sentinel(self, tmp_path):
        from remarkable_mcp.local_dir import LocalDirClient
        from remarkable_mcp.write_tools import _invalidate_client_cache

        client = LocalDirClient(tmp_path)
        client._file_type_cache = {"doc-1": "pdf"}

        _invalidate_client_cache(client)

        assert client._file_type_cache is None

    @pytest.mark.asyncio
    async def test_upload_defer_skips_restart_and_flags_pending(self, tmp_path):
        from remarkable_mcp.write_tools import register_write_tools

        pdf = tmp_path / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        try:
            client = self._make_ssh_client()
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch("remarkable_mcp.write_tools._upload_file_bytes"),
                patch("remarkable_mcp.write_tools._write_metadata"),
                patch("remarkable_mcp.write_tools._write_content_file"),
                patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool(
                    "remarkable_upload",
                    {"file_path": str(pdf), "defer_restart": True},
                )
                data = json.loads(result.content[0].text)
                assert data["uploaded"] is True
                assert data["refresh_pending"] is True
                mock_restart.assert_not_called()
        finally:
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_upload_without_defer_restarts_and_clears_flag(self, tmp_path):
        from remarkable_mcp.write_tools import register_write_tools

        pdf = tmp_path / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        try:
            client = self._make_ssh_client()
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch("remarkable_mcp.write_tools._upload_file_bytes"),
                patch("remarkable_mcp.write_tools._write_metadata"),
                patch("remarkable_mcp.write_tools._write_content_file"),
                patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
                patch("remarkable_mcp.write_tools._defer_restart_enabled", return_value=False),
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool(
                    "remarkable_upload",
                    {"file_path": str(pdf)},
                )
                data = json.loads(result.content[0].text)
                assert data["uploaded"] is True
                assert data["refresh_pending"] is False
                mock_restart.assert_called_once_with(client)
        finally:
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_concurrent_real_ssh_client_writes_share_refresh(self):
        import asyncio

        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        client = SSHClient()
        client._metadata_loaded_all = True
        try:
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch("remarkable_mcp.write_tools._write_metadata"),
                patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                results = await asyncio.gather(
                    _call_tool("remarkable_mkdir", {"folder_name": "One"}),
                    _call_tool("remarkable_mkdir", {"folder_name": "Two"}),
                )
            payloads = [json.loads(result.content[0].text) for result in results]
            assert [payload["created"] for payload in payloads] == [True, True]
            assert all(payload["refresh_pending"] is False for payload in payloads)
            mock_restart.assert_called_once_with(client, wait_ready=True)
        finally:
            client.close()
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_ambiguous_write_is_not_replayed_and_forces_refresh(self, tmp_path):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.ssh_reliability import SSHExecutionUnknownError
        from remarkable_mcp.write_tools import register_write_tools

        pdf = tmp_path / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")
        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        client = SSHClient()
        client._metadata_loaded_all = True
        try:
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch(
                    "remarkable_mcp.write_tools._upload_file_bytes",
                    side_effect=SSHExecutionUnknownError("remote state unknown"),
                ) as mock_upload,
                patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool(
                    "remarkable_upload",
                    {"file_path": str(pdf)},
                )
            data = json.loads(result.content[0].text)
            assert data["_error"]["type"] == "write_partially_persisted"
            assert data["_error"]["cause_type"] == "SSHExecutionUnknownError"
            assert data["refresh_pending"] is False
            assert "Do not repeat" in data["_error"]["suggestion"]
            mock_upload.assert_called_once()
            mock_restart.assert_called_once_with(client, wait_ready=True)
        finally:
            client.close()
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_partial_deferred_pre_execution_error_is_not_retryable(self):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.ssh_reliability import SSHPreExecutionError
        from remarkable_mcp.write_tools import _run_ssh_tool_operation

        client = SSHClient()

        def partial_mutation():
            client.mark_operation_dirty()
            raise SSHPreExecutionError(
                "connection refused before the second step",
                reason="connection_refused",
                attempts=1,
                elapsed=0.1,
            )

        try:
            response = await _run_ssh_tool_operation(
                client,
                "partial-write",
                partial_mutation,
                defer_restart=True,
            )
            data = json.loads(response)
        finally:
            client.close()

        assert data["_error"]["type"] == "write_partially_persisted"
        assert data["_error"]["cause_type"] == "ssh_unavailable"
        assert data["refresh_pending"] is True
        assert "Do not repeat" in data["_error"]["suggestion"]

    @pytest.mark.asyncio
    async def test_partial_deferred_error_response_is_not_retryable(self):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import _run_ssh_tool_operation

        client = SSHClient()

        def partial_mutation():
            client.mark_operation_dirty()
            return make_error(
                error_type="upload_failed",
                message="metadata write failed",
                suggestion="try again",
            )

        try:
            response = await _run_ssh_tool_operation(
                client,
                "partial-write",
                partial_mutation,
                defer_restart=True,
            )
            data = json.loads(response)
        finally:
            client.close()

        assert data["_error"]["type"] == "write_partially_persisted"
        assert data["_error"]["cause_type"] == "upload_failed"
        assert data["refresh_pending"] is True
        assert "Do not repeat" in data["_error"]["suggestion"]

    @pytest.mark.asyncio
    async def test_clean_deferred_error_response_does_not_request_refresh(self):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import _run_ssh_tool_operation

        client = SSHClient()
        try:
            response = await _run_ssh_tool_operation(
                client,
                "clean-validation-error",
                lambda: make_error(
                    error_type="folder_not_found",
                    message="Folder not found",
                    suggestion="Choose an existing folder.",
                ),
                defer_restart=True,
            )
            data = json.loads(response)
        finally:
            client.close()

        assert data["_error"]["type"] == "folder_not_found"
        assert data["refresh_pending"] is False
        assert "remarkable_refresh" not in data["_hint"]

    @pytest.mark.asyncio
    async def test_refresh_tool_registered_in_ssh_and_restarts_once(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        try:
            tools = await _list_tools()
            assert "remarkable_refresh" in [t.name for t in tools]

            client = self._make_ssh_client()
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch("remarkable_mcp.write_tools._restart_xochitl") as mock_restart,
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool("remarkable_refresh", {})
                data = json.loads(result.content[0].text)
                assert data["refreshed"] is True
                mock_restart.assert_called_once_with(client)
        finally:
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_refresh_real_ssh_client_refreshes_unknown_then_noops_when_clean(self):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        client = SSHClient()
        try:
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch("remarkable_mcp.write_tools._restart_xochitl") as restart,
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                first = json.loads((await _call_tool("remarkable_refresh", {})).content[0].text)
                second = json.loads((await _call_tool("remarkable_refresh", {})).content[0].text)

            assert first["refreshed"] is True
            assert first["refresh_pending"] is False
            assert second["refreshed"] is False
            assert second["refresh_pending"] is False
            restart.assert_called_once_with(client, wait_ready=True)
        finally:
            client.close()
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_refresh_reports_concurrent_deferred_write_as_pending(self):
        from remarkable_mcp.ssh import SSHClient
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        client = SSHClient()
        try:
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch.object(
                    client._refresh_coordinator,
                    "refresh_explicit",
                    new=AsyncMock(return_value=True),
                ),
                patch.object(
                    client._refresh_coordinator,
                    "diagnostics",
                    return_value={"deferred_dirty": True},
                ),
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool("remarkable_refresh", {})
                data = json.loads(result.content[0].text)

            assert data["refreshed"] is True
            assert data["refresh_pending"] is True
            assert "concurrent deferred write" in data["_hint"]
        finally:
            client.close()
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_refresh_failure_invalidates_deferred_cache(self):
        from remarkable_mcp.ssh import Document, SSHClient
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        try:
            client = SSHClient()
            doc = Document(
                id="doc-1",
                hash="doc-1",
                name="One",
                doc_type="DocumentType",
            )
            client._documents = [doc]
            client._documents_by_id = {doc.ID: doc}
            client._file_type_cache = {doc.ID: "pdf"}
            await client._refresh_coordinator.run_write(
                lambda: _async_value("saved"),
                lambda: _async_value(None),
                deferred=True,
                persisted=lambda result: result == "saved",
            )
            with (
                patch("remarkable_mcp.write_tools.get_rmapi", return_value=client),
                patch(
                    "remarkable_mcp.write_tools._restart_xochitl",
                    side_effect=RuntimeError("SSH lost"),
                ),
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool("remarkable_refresh", {})
                data = json.loads(result.content[0].text)

            assert data["_error"]["type"] == "refresh_failed"
            assert data["refresh_pending"] is True
            assert client._documents == []
            assert client._documents_by_id == {}
            assert client._file_type_cache is None
            assert client.reliability_status()["refresh"]["last_error"] == (
                "RuntimeError: SSH lost"
            )
        finally:
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_refresh_client_failure_is_structured(self):
        from remarkable_mcp.write_tools import register_write_tools

        with patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}):
            register_write_tools()
        try:
            with (
                patch(
                    "remarkable_mcp.write_tools.get_rmapi",
                    side_effect=RuntimeError("client unavailable"),
                ),
                patch.dict(os.environ, {"REMARKABLE_USE_SSH": "1"}),
            ):
                result = await _call_tool("remarkable_refresh", {})
                data = json.loads(result.content[0].text)

            assert data["_error"]["type"] == "refresh_failed"
            assert "client unavailable" in data["_error"]["message"]
        finally:
            self._cleanup_tools()

    @pytest.mark.asyncio
    async def test_refresh_tool_hidden_in_cloud_mode(self):
        from remarkable_mcp.write_tools import register_write_tools

        env = {k: v for k, v in os.environ.items() if k != "REMARKABLE_USE_SSH"}
        env.pop("REMARKABLE_USE_USB_WEB", None)
        with patch.dict(os.environ, env, clear=True):
            register_write_tools()
            try:
                tools = await _list_tools()
                assert "remarkable_refresh" not in [t.name for t in tools]
            finally:
                self._cleanup_tools()


def _make_v6_anchored_rm_bytes():
    """Build a v6 page with typed text plus a stroke group anchored to a character.

    Returns ``(rm_bytes, anchor_char_id, raw_points)`` where the single stroke's
    group is anchored to the first character of the SECOND paragraph with
    ``anchor_origin_x=25.0``, and ``raw_points`` are the stroke's stored
    coordinates (i.e. pre-translation).
    """
    import io

    from rmscene import scene_items as si
    from rmscene import simple_text_document, write_blocks
    from rmscene.crdt_sequence import CrdtSequenceItem
    from rmscene.scene_items import LwwValue
    from rmscene.scene_stream import SceneLineItemBlock, SceneTreeBlock, TreeNodeBlock
    from rmscene.tagged_block_common import CrdtId
    from rmscene.text import TextDocument

    blocks = list(simple_text_document("Title line\nBody line"))

    text = next(b.value for b in blocks if isinstance(getattr(b, "value", None), si.Text))
    doc = TextDocument.from_scene_item(text)
    anchor_char = doc.contents[1].contents[0].i[0]

    # Parent the anchored group under an existing drawable group node.
    layer_node = next(
        b.group.node_id
        for b in blocks
        if getattr(b, "group", None) is not None and b.group.node_id != CrdtId(0, 1)
    )

    raw_points = [(-50.0, 10.0), (0.0, 20.0), (50.0, 30.0)]
    line = si.Line(
        color=si.PenColor.BLACK,
        tool=si.Pen.BALLPOINT_1,
        points=[
            si.Point(x=x, y=y, speed=0, direction=0, width=2, pressure=0) for x, y in raw_points
        ],
        thickness_scale=1.0,
        starting_length=0.0,
    )
    anchored_id = CrdtId(0, 900)
    blocks += [
        SceneTreeBlock(
            tree_id=anchored_id,
            node_id=CrdtId(0, 0),
            is_update=True,
            parent_id=layer_node,
        ),
        TreeNodeBlock(
            group=si.Group(
                node_id=anchored_id,
                anchor_id=LwwValue(timestamp=CrdtId(0, 30), value=anchor_char),
                anchor_type=LwwValue(timestamp=CrdtId(0, 31), value=2),
                anchor_threshold=LwwValue(timestamp=CrdtId(0, 32), value=100.0),
                anchor_origin_x=LwwValue(timestamp=CrdtId(0, 33), value=25.0),
            )
        ),
        SceneLineItemBlock(
            parent_id=anchored_id,
            item=CrdtSequenceItem(
                item_id=CrdtId(0, 901),
                left_id=CrdtId(0, 0),
                right_id=CrdtId(0, 0),
                deleted_length=0,
                value=line,
            ),
        ),
    ]
    buf = io.BytesIO()
    write_blocks(buf, blocks)
    return buf.getvalue(), anchor_char, raw_points


class TestTextAnchoredInk:
    """Ink groups anchored to typed text render at the anchored line's position."""

    def _blocks(self, data: bytes):
        import tempfile

        from remarkable_mcp.extract import _v6_blocks

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as tmp:
            tmp.write(data)
            path = Path(tmp.name)
        try:
            return _v6_blocks(path)
        finally:
            path.unlink(missing_ok=True)

    def test_text_layout_exposes_anchor_positions(self):
        from rmscene.tagged_block_common import CrdtId

        from remarkable_mcp.extract import (
            _ANCHOR_TEXT_BOTTOM,
            _ANCHOR_TEXT_TOP,
            _v6_text_elements_with_bounds,
        )

        data, anchor_char, _ = _make_v6_anchored_rm_bytes()
        elements, _, anchor_pos = _v6_text_elements_with_bounds(self._blocks(data))

        assert elements, "typed text should render"
        second_baseline = float(elements[1].split('y="')[1].split('"')[0])
        # Measured on a Paper Pro: a character anchors at its own line's
        # baseline, and both special markers at the top of the text block.
        assert anchor_pos[anchor_char] == second_baseline
        top = anchor_pos[CrdtId(*_ANCHOR_TEXT_TOP)]
        assert anchor_pos[CrdtId(*_ANCHOR_TEXT_BOTTOM)] == top
        assert top < second_baseline

    def test_anchored_stroke_is_translated(self):
        from remarkable_mcp.extract import (
            _v6_paths_from_blocks,
            _v6_text_elements_with_bounds,
        )

        data, anchor_char, raw_points = _make_v6_anchored_rm_bytes()
        blocks = self._blocks(data)
        _, _, anchor_pos = _v6_text_elements_with_bounds(blocks)

        unshifted, _ = _v6_paths_from_blocks(blocks)
        shifted, shifted_coords = _v6_paths_from_blocks(blocks, anchor_pos)

        assert len(unshifted) == len(shifted) == 1
        expected_dy = anchor_pos[anchor_char]
        x0, y0 = raw_points[0]
        assert f"M {x0:.1f} {y0:.1f}" in unshifted[0]
        assert f"M {x0 + 25.0:.1f} {y0 + expected_dy:.1f}" in shifted[0]
        # The crop-box coordinates shift with the ink.
        assert shifted_coords[0] == (x0 + 25.0, y0 + expected_dy)

    def test_full_render_places_ink_below_text(self):
        import tempfile

        from remarkable_mcp.extract import _render_rm_v6_to_svg

        data, _, raw_points = _make_v6_anchored_rm_bytes()
        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as tmp:
            tmp.write(data)
            path = Path(tmp.name)
        try:
            svg = _render_rm_v6_to_svg(path)
        finally:
            path.unlink(missing_ok=True)

        assert svg is not None
        # The stroke's raw stored Y must not appear: it renders translated.
        assert f"M {raw_points[0][0]:.1f} {raw_points[0][1]:.1f}" not in svg
        assert "<text " in svg and "<path " in svg

    def test_unanchored_stroke_unchanged_when_anchor_map_present(self):
        import tempfile

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import (
            _v6_blocks,
            _v6_paths_from_blocks,
            _v6_text_elements_with_bounds,
        )
        from remarkable_mcp.strokes import append_strokes

        data = append_strokes(
            nb.page_rm_bytes("Hello world"),
            [{"points": [[0.1, 0.1], [0.2, 0.2]]}],
        )
        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as tmp:
            tmp.write(data)
            path = Path(tmp.name)
        try:
            blocks = _v6_blocks(path)
        finally:
            path.unlink(missing_ok=True)

        _, _, anchor_pos = _v6_text_elements_with_bounds(blocks)
        assert anchor_pos, "text page should produce an anchor map"
        plain, _ = _v6_paths_from_blocks(blocks)
        with_map, _ = _v6_paths_from_blocks(blocks, anchor_pos)
        # A stroke on the plain drawable layer has no anchored ancestor: the
        # anchor map must not move it.
        assert plain == with_map


class TestTypedTextExtraction:
    def test_extract_text_from_rm_file_reads_typed_paragraphs(self):
        import tempfile

        from remarkable_mcp import notebooks as nb
        from remarkable_mcp.extract import extract_text_from_rm_file

        with tempfile.NamedTemporaryFile(suffix=".rm", delete=False) as tmp:
            tmp.write(nb.page_rm_bytes("Hello world\nSecond line"))
            path = Path(tmp.name)
        try:
            assert extract_text_from_rm_file(path) == ["Hello world", "Second line"]
        finally:
            path.unlink(missing_ok=True)
