"""Indexer API tests - file upload and indexing."""

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import TASK_TIMEOUT, wait_for_cancellation, wait_for_task

# Check if image captioning is enabled (disabled in CI)
IMAGE_CAPTIONING_ENABLED = os.environ.get("IMAGE_CAPTIONING", "").lower() not in ("false", "0", "")

# tests/resources: the fixtures are part of the repository, so a missing one is
# a broken test and fails, never a reason to skip.
RESOURCES_DIR = Path(__file__).parents[2] / "resources"
PDF_FILE = RESOURCES_DIR / "test_file.pdf"


def get_task_id(response_data: dict) -> str:
    """Extract task ID from API response."""
    if "task_status_url" in response_data:
        return response_data["task_status_url"].split("/")[-1]
    elif "task_id" in response_data:
        return response_data["task_id"]
    raise ValueError("No task ID in response")


@pytest.fixture
def pdf_file_path():
    """Path to the test PDF file."""
    assert PDF_FILE.exists(), f"Test PDF not found: {PDF_FILE}"
    return PDF_FILE


class TestSupportedTypes:
    """Test supported file types endpoint."""

    def test_get_supported_types(self, api_client):
        """Test getting supported file types."""
        response = api_client.get("/indexer/supported/types")
        assert response.status_code == 200
        data = response.json()
        assert "extensions" in data
        assert "mimetypes" in data
        # Check common types are supported
        assert "txt" in data["extensions"]
        assert "pdf" in data["extensions"]
        assert "md" in data["extensions"]


class TestFileIndexing:
    """Test file upload and indexing operations."""

    def test_upload_markdown_file(self, api_client, created_partition, sample_markdown_file):
        """Test uploading and indexing a markdown file."""
        file_id = "test-md-001"

        with open(sample_markdown_file, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.md", f, "text/markdown")},
                data={"metadata": "{}"},
            )

        assert response.status_code in [200, 201, 202]

    def test_upload_with_metadata(self, api_client, created_partition, sample_text_file):
        """Test uploading file with custom metadata."""
        file_id = "test-metadata-001"
        metadata = '{"author": "test", "category": "documentation"}'

        with open(sample_text_file, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.txt", f, "text/plain")},
                data={"metadata": metadata},
            )

        assert response.status_code in [200, 201, 202]

    def test_upload_duplicate_file_replaces(self, api_client, created_partition, sample_text_file):
        """Uploading the same content under the same file ID remains a valid replacement."""
        file_id = "duplicate-file"

        with open(sample_text_file, "rb") as f:
            first_response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.txt", f, "text/plain")},
                data={"metadata": "{}"},
            )

        assert first_response.status_code in [200, 201, 202]
        wait_for_task(api_client, get_task_id(first_response.json()))

        with open(sample_text_file, "rb") as f:
            response = api_client.put(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.txt", f, "text/plain")},
                data={"metadata": "{}"},
            )

        assert response.status_code in [200, 201, 202]

    def test_a_replace_without_metadata_keeps_the_files_metadata(self, api_client, created_partition, tmp_path):
        """#1425: the new version keeps ``created_at`` and ``title``, in the catalog and in its chunks."""
        file_id = "replace-keeps-metadata"
        url = f"/indexer/partition/{created_partition}/file/{file_id}"
        first = tmp_path / "report-v1.txt"
        first.write_text("Annual report, first draft.\n" * 20)
        second = tmp_path / "report-v2.txt"
        second.write_text("Annual report, revised edition.\n" * 20)
        created_at = datetime(2024, 3, 1, tzinfo=UTC)

        with open(first, "rb") as f:
            uploaded = api_client.post(
                url,
                files={"file": (first.name, f, "text/plain")},
                data={"metadata": json.dumps({"created_at": created_at.isoformat(), "title": "Annual report"})},
            )
        assert uploaded.status_code in [200, 201, 202], uploaded.text
        wait_for_task(api_client, get_task_id(uploaded.json()))

        with open(second, "rb") as f:
            replaced = api_client.put(url, files={"file": (second.name, f, "text/plain")}, data={"metadata": "{}"})
        assert replaced.status_code in [200, 201, 202], replaced.text
        wait_for_task(api_client, get_task_id(replaced.json()))

        stored = api_client.get(f"/partition/{created_partition}/file/{file_id}")
        assert stored.status_code == 200, stored.text
        metadata = stored.json()["metadata"]
        assert datetime.fromisoformat(metadata["created_at"]) == created_at
        assert metadata["title"] == "Annual report"
        # Uploads store the sanitized name: report-v2.txt becomes report_v2.txt.
        assert metadata["filename"] == "report_v2.txt"

        listed = api_client.get(
            f"/partition/{created_partition}/chunks", params={"file_id": file_id, "include_embedding": False}
        )
        assert listed.status_code == 200, listed.text
        chunks = listed.json()["chunks"]
        assert chunks
        assert all("revised edition" in chunk["content"] for chunk in chunks)
        assert all(datetime.fromisoformat(chunk["metadata"]["created_at"]) == created_at for chunk in chunks)

    def test_duplicate_content_with_different_file_id_returns_conflict(
        self,
        api_client,
        created_partition,
        sample_text_file,
    ):
        """Identical content must not be indexed twice in one partition."""
        first_file_id = "content-dedup-source"
        duplicate_file_id = "content-dedup-copy"

        with open(sample_text_file, "rb") as file_handle:
            first_response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{first_file_id}",
                files={"file": ("source.txt", file_handle, "text/plain")},
                data={"metadata": "{}"},
            )

        assert first_response.status_code in [200, 201, 202]
        wait_for_task(api_client, get_task_id(first_response.json()))

        with open(sample_text_file, "rb") as file_handle:
            duplicate_response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{duplicate_file_id}",
                files={"file": ("copy.txt", file_handle, "text/plain")},
                data={"metadata": "{}"},
            )

        assert duplicate_response.status_code == 409
        assert duplicate_response.json()["extra"]["existing_file_id"] == first_file_id


class TestCopyReservedPartition:
    """The store reads `all` as every partition, so a copy may neither read from it nor write into it."""

    @pytest.mark.parametrize(
        ("source", "target"),
        [("all", None), ("ALL", None), (None, "all")],
        ids=["from-all", "from-ALL", "into-all"],
    )
    def test_copy_with_a_reserved_partition_is_refused(self, api_client, created_partition, source, target):
        response = api_client.post(
            f"/indexer/partition/{target or created_partition}/file/copy-target/copy",
            data={"source_partition": source or created_partition, "source_file_id": "copy-source"},
        )
        # 400 RESERVED_PARTITION_NAME from the service under SUPER_ADMIN_MODE
        # (CI); 403 from the role check otherwise. Never a 201.
        assert response.status_code in (400, 403), response.text
        if response.status_code == 400:
            assert response.json()["detail"].startswith("[RESERVED_PARTITION_NAME]")


class TestIndexedDocuments:
    """Test document retrieval after indexing."""

    def test_indexed_file_creates_documents(self, api_client, created_partition, pdf_file_path):
        """Test that indexed file creates retrievable documents."""
        file_id = "doc-test-001"

        with open(pdf_file_path, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": (pdf_file_path.name, f, "application/pdf")},
                data={"metadata": "{}"},
            )

        data = response.json()
        task_id = get_task_id(data)
        wait_for_task(api_client, task_id)

        # Retrieve file and verify documents
        file_response = api_client.get(f"/partition/{created_partition}/file/{file_id}")
        assert file_response.status_code == 200, f"Get file failed: {file_response.text}"

        file_data = file_response.json()
        assert "metadata" in file_data
        assert "documents" in file_data
        assert len(file_data["documents"]) > 0, "No documents created from file"


class TestTaskStatus:
    """Test task status endpoints."""

    def test_get_task_status(self, api_client, created_partition, sample_text_file):
        """Test getting task status after file upload."""
        file_id = "task-test-file"

        with open(sample_text_file, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.txt", f, "text/plain")},
                data={"metadata": "{}"},
            )

        data = response.json()

        # Extract task ID from response
        if "task_status_url" in data:
            task_url = data["task_status_url"]
            # Get relative path
            task_path = "/" + "/".join(task_url.split("/")[3:])
        elif "task_id" in data:
            task_path = f"/indexer/task/{data['task_id']}"
        else:
            pytest.skip("No task ID in response")

        # Check task status (retry on 404 as task may not be registered yet)
        for _ in range(10):
            task_response = api_client.get(task_path)
            if task_response.status_code != 404:
                break
            time.sleep(0.5)

        assert task_response.status_code == 200, f"Task status failed: {task_response.text}"
        task_data = task_response.json()
        assert "task_state" in task_data

    def test_get_nonexistent_task(self, api_client):
        """Test getting non-existent task returns error."""
        response = api_client.get("/indexer/task/nonexistent-task-12345")
        assert response.status_code == 404

    def test_task_state_transitions(self, api_client, created_partition, pdf_file_path):
        """Test that file processing goes through expected states."""
        file_id = "state-test-001"
        observed_states = set()
        valid_states = {"QUEUED", "SERIALIZING", "COMPLETED", "FAILED"}

        with open(pdf_file_path, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": (pdf_file_path.name, f, "application/pdf")},
                data={"metadata": "{}"},
            )

        data = response.json()
        task_id = get_task_id(data)

        start = time.time()
        while time.time() - start < TASK_TIMEOUT:
            status_response = api_client.get(f"/indexer/task/{task_id}")

            # Handle 404 for task not yet registered
            if status_response.status_code == 404:
                time.sleep(0.5)
                continue

            status = status_response.json()
            state = status.get("task_state")

            if state:
                observed_states.add(state)
                assert state in valid_states, f"Invalid state: {state}"

            if state == "COMPLETED":
                break
            elif state == "FAILED":
                pytest.fail(f"Task failed: {status}")

            time.sleep(0.5)

        assert "COMPLETED" in observed_states, f"Never completed. Observed: {observed_states}"


class TestErrorHandling:
    """Test error handling in file processing."""

    def test_invalid_file_handling(self, api_client, created_partition, tmp_path):
        """Test that invalid files are handled gracefully."""
        # Create an invalid PDF file
        invalid_file = tmp_path / "invalid.pdf"
        invalid_file.write_text("This is not a valid PDF file")

        file_id = "invalid-file-test"

        with open(invalid_file, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("invalid.pdf", f, "application/pdf")},
                data={"metadata": "{}"},
            )

        # Upload should be accepted, but task may fail
        if response.status_code in [200, 201, 202]:
            data = response.json()
            task_id = get_task_id(data)

            # Wait and check if it fails gracefully
            start = time.time()
            state = None
            while time.time() - start < 60:
                status_response = api_client.get(f"/indexer/task/{task_id}")

                if status_response.status_code == 404:
                    time.sleep(0.5)
                    continue

                status = status_response.json()
                state = status.get("task_state")

                if state in ["COMPLETED", "FAILED"]:
                    break
                time.sleep(1)

            # Either state is acceptable - task should not hang
            assert state in ["COMPLETED", "FAILED"], f"Task stuck in state: {state}"


class TestSVGIndexing:
    """Test SVG file indexing (Issue #127)."""

    def test_upload_svg_file(self, api_client, created_partition):
        """Test uploading and indexing an SVG file."""
        svg_file = RESOURCES_DIR / "test_file.svg"
        assert svg_file.exists(), f"Test SVG not found: {svg_file}"
        file_id = "test-svg-001"

        with open(svg_file, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test_file.svg", f, "image/svg+xml")},
                data={"metadata": "{}"},
            )

        assert response.status_code in [200, 201, 202]

        data = response.json()
        task_id = get_task_id(data)
        wait_for_task(api_client, task_id)

        # Verify file was indexed
        file_response = api_client.get(f"/partition/{created_partition}/file/{file_id}")
        assert file_response.status_code == 200

        file_data = file_response.json()
        assert "documents" in file_data
        assert len(file_data["documents"]) > 0, "No documents created from SVG file"


@pytest.mark.skipif(not IMAGE_CAPTIONING_ENABLED, reason="IMAGE_CAPTIONING disabled")
class TestImageCaptioning:
    """Test image captioning during file indexing."""

    def test_markdown_with_data_uri_image_gets_captioned(
        self, api_client, created_partition, sample_markdown_with_image
    ):
        """Test that data URI images in markdown are captioned."""
        file_id = "image-caption-test"

        with open(sample_markdown_with_image, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.md", f, "text/markdown")},
                data={"metadata": "{}"},
            )

        task_id = get_task_id(response.json())
        wait_for_task(api_client, task_id)

        # Retrieve indexed content
        file_response = api_client.get(f"/partition/{created_partition}/file/{file_id}")
        assert file_response.status_code == 200

        file_data = file_response.json()
        documents = file_data.get("documents", [])
        assert len(documents) > 0

        # Verify image was replaced with caption (not raw data URI)
        indexed_content = " ".join(doc.get("page_content", "") for doc in documents)
        assert "data:image/png;base64" not in indexed_content, "Image should be captioned, not raw"
        assert "<image_description>" in indexed_content or "image" in indexed_content.lower()

    def test_markdown_with_http_image_url(self, api_client, created_partition, tmp_path):
        """Test that HTTP image URLs in markdown are kept unchanged.

        Remote images are not fetched, so the URL should remain in the text.
        """
        # Use a placeholder URL (never fetched)
        image_url = "https://example.com/test-image.png"
        content = f"# Test\n\n![test image]({image_url})\n\nSome text."

        md_file = tmp_path / "test_http_image.md"
        md_file.write_text(content)
        file_id = "http-image-caption-test"

        with open(md_file, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("test.md", f, "text/markdown")},
                data={"metadata": "{}"},
            )

        task_id = get_task_id(response.json())
        wait_for_task(api_client, task_id)

        # Retrieve indexed content
        file_response = api_client.get(f"/partition/{created_partition}/file/{file_id}")
        assert file_response.status_code == 200

        file_data = file_response.json()
        documents = file_data.get("documents", [])
        assert len(documents) > 0

        indexed_content = " ".join(doc.get("page_content", "") for doc in documents)
        assert image_url in indexed_content, "HTTP image URL should be preserved unchanged"
        assert "<image_description>" not in indexed_content, "A remote image should not be captioned"


class TestUserQuotaEnforcement:
    """Test user file quota enforcement during file uploads."""

    def _create_user_with_quota(self, api_client, display_name: str, file_quota: int | None = None):
        """Helper to create a user with specific quota and return user data with token."""
        data = {"display_name": display_name}
        if file_quota is not None:
            data["file_quota"] = file_quota
        response = api_client.post("/users/", json=data)
        assert response.status_code == 201, f"Failed to create user: {response.text}"
        return response.json()

    def _create_partition(self, api_client, partition_name: str, user_token: str):
        """Helper to create a partition for user user given its token."""
        # Create partition as the user
        response = api_client.post(
            f"/partition/{partition_name}",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code in [200, 201], f"Failed to create partition: {response.text}"

    def _upload_file(self, api_client, partition: str, file_id: str, user_token: str, content: str = "Test content"):
        """Helper to upload a file as a specific user."""
        import io

        file_obj = io.BytesIO(content.encode())
        headers = {"Authorization": f"Bearer {user_token}"}
        response = api_client.post(
            f"/indexer/partition/{partition}/file/{file_id}",
            files={"file": (f"{file_id}.txt", file_obj, "text/plain")},
            data={"metadata": "{}"},
            headers=headers,
        )
        return response

    def _cleanup_user(self, api_client, user_id: int):
        """Helper to clean up a user."""
        try:
            api_client.delete(f"/users/{user_id}")
        except Exception:
            pass

    def _cleanup_partition(self, api_client, partition_name: str):
        """Helper to clean up a partition."""
        try:
            api_client.delete(f"/partition/{partition_name}")
        except Exception:
            pass

    def test_unlimited_quota_user_can_upload(self, api_client, tmp_path):
        """Test that user with unlimited quota (<0) can upload files."""
        user = self._create_user_with_quota(api_client, "unlimited_quota_user", file_quota=-1)
        user_id = user["id"]
        user_token = user["token"]
        partition_name = f"quota-test-unlimited-{user_id}"

        try:
            self._create_partition(api_client, partition_name, user_token)

            for i in range(2):
                response = self._upload_file(api_client, partition_name, f"file-{i}", user_token, f"Content {i}")
                assert response.status_code in [200, 201, 202], (
                    f"File {i} upload failed with status {response.status_code}: {response.text}"
                )
                data = response.json()
                if "task_status_url" in data:
                    task_id = get_task_id(data)
                    wait_for_task(api_client, task_id, headers={"Authorization": f"Bearer {user_token}"})

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, user_id)

    def test_quota_limit_blocks_excess_uploads(self, api_client, tmp_path):
        """Test that user with quota 5 cannot upload a 6th file."""
        # Create user with quota of 5
        user = self._create_user_with_quota(api_client, "limited_quota_user", file_quota=5)
        user_id = user["id"]
        user_token = user["token"]
        partition_name = f"quota-test-limited-{user_id}"

        try:
            self._create_partition(api_client, partition_name, user_token)

            # Upload 5 files successfully
            for i in range(5):
                response = self._upload_file(api_client, partition_name, f"file-{i}", user_token, f"Content {i}")
                assert response.status_code in [200, 201, 202], (
                    f"File {i} upload should succeed, got {response.status_code}: {response.text}"
                )
                # Wait for task to complete
                if response.status_code in [200, 201, 202]:
                    data = response.json()
                    if "task_status_url" in data:
                        task_id = get_task_id(data)
                        wait_for_task(api_client, task_id, headers={"Authorization": f"Bearer {user_token}"})

            # 6th file should be rejected due to quota
            response = self._upload_file(api_client, partition_name, "file-5", user_token, "Content 5")
            assert response.status_code == 403, (
                f"6th file should be rejected with 403 Forbidden, got {response.status_code}: {response.text}"
            )

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, user_id)

    def _get_user_file_count(self, api_client, user_token: str) -> int:
        """Helper to get the file_count for a user."""
        response = api_client.get(
            "/users/info",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 200, f"Failed to get user info: {response.text}"
        return response.json().get("file_count", 0)

    def test_file_count_increments_on_upload(self, api_client):
        """Test that file_count increments when a user uploads files."""
        user = self._create_user_with_quota(api_client, "file_count_test_user", file_quota=-1)
        user_id = user["id"]
        user_token = user["token"]
        partition_name = f"file-count-test-{user_id}"

        try:
            # Initial file_count should be 0
            initial_count = self._get_user_file_count(api_client, user_token)
            assert initial_count == 0, f"Initial file_count should be 0, got {initial_count}"

            self._create_partition(api_client, partition_name, user_token)

            # Upload 3 files and verify count increments
            for i in range(1, 4):
                response = self._upload_file(api_client, partition_name, f"file-{i}", user_token, f"Content {i}")
                assert response.status_code in [200, 201, 202], (
                    f"File {i} upload failed with status {response.status_code}: {response.text}"
                )
                # Wait for task to complete
                data = response.json()
                if "task_status_url" in data:
                    task_id = get_task_id(data)
                    wait_for_task(api_client, task_id, headers={"Authorization": f"Bearer {user_token}"})

                # Verify file_count incremented
                current_count = self._get_user_file_count(api_client, user_token)
                expected_count = i
                assert current_count == expected_count, (
                    f"After uploading file {i}, file_count should be {expected_count}, got {current_count}"
                )

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, user_id)

    def test_file_count_decrements_on_delete(self, api_client):
        """Test that file_count decrements when a user deletes files or a partition."""
        user = self._create_user_with_quota(api_client, "file_count_delete_test_user", file_quota=-1)
        user_id = user["id"]
        user_token = user["token"]
        partition_name = f"file-count-delete-test-{user_id}"

        try:
            self._create_partition(api_client, partition_name, user_token)

            # Upload 5 files
            for i in range(5):
                response = self._upload_file(api_client, partition_name, f"file-{i}", user_token, f"Content {i}")
                assert response.status_code in [200, 201, 202]
                data = response.json()
                if "task_status_url" in data:
                    task_id = get_task_id(data)
                    wait_for_task(api_client, task_id, headers={"Authorization": f"Bearer {user_token}"})

            # Verify file_count is 5
            count_after_upload = self._get_user_file_count(api_client, user_token)
            assert count_after_upload == 5, f"After uploading 5 files, file_count should be 5, got {count_after_upload}"

            headers = {"Authorization": f"Bearer {user_token}"}

            # Delete one file
            response = api_client.delete(f"/indexer/partition/{partition_name}/file/file-0", headers=headers)

            assert response.status_code in [200, 204], f"Failed to delete file: {response.text}"

            # Verify file_count decremented to 4
            count_after_delete = self._get_user_file_count(api_client, user_token)
            assert count_after_delete == 4, f"After deleting 1 file, file_count should be 4, got {count_after_delete}"

            # Delete another file
            response = api_client.delete(f"/indexer/partition/{partition_name}/file/file-1", headers=headers)
            assert response.status_code in [200, 204], f"Failed to delete file: {response.text}"

            # Verify file_count decremented to 3
            count_after_second_delete = self._get_user_file_count(api_client, user_token)
            assert count_after_second_delete == 3, (
                f"After deleting 2 files, file_count should be 3, got {count_after_second_delete}"
            )

            # Delete the partition (with remaining 3 files)
            response = api_client.delete(f"/partition/{partition_name}", headers=headers)
            assert response.status_code in [200, 204], f"Failed to delete partition: {response.text}"

            # Verify file_count decremented to 0
            count_after_partition_delete = self._get_user_file_count(api_client, user_token)
            assert count_after_partition_delete == 0, (
                f"After deleting partition with 3 files, file_count should be 0, got {count_after_partition_delete}"
            )

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, user_id)

    def test_file_count_tracks_uploader_not_owner(self, api_client):
        """Test that file_count increments for the uploader, not the partition owner."""
        # Create owner (User A) and editor (User B)
        owner = self._create_user_with_quota(api_client, "partition_owner", file_quota=-1)
        editor = self._create_user_with_quota(api_client, "partition_editor", file_quota=-1)
        owner_token = owner["token"]
        editor_token = editor["token"]
        partition_name = f"uploader-track-test-{owner['id']}"

        try:
            self._create_partition(api_client, partition_name, owner_token)

            # Add editor to partition
            response = api_client.post(
                f"/partition/{partition_name}/users",
                data={"user_id": editor["id"], "role": "editor"},
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            assert response.status_code == 201, f"Failed to add editor: {response.text}"

            # Editor uploads 2 files
            for i in range(2):
                response = self._upload_file(
                    api_client, partition_name, f"editor-file-{i}", editor_token, f"Content {i}"
                )
                assert response.status_code in [200, 201, 202]
                data = response.json()
                if "task_status_url" in data:
                    task_id = get_task_id(data)
                    wait_for_task(api_client, task_id, headers={"Authorization": f"Bearer {editor_token}"})

            # Owner uploads 1 file
            response = self._upload_file(api_client, partition_name, "owner-file-0", owner_token, "Owner content")
            assert response.status_code in [200, 201, 202]
            data = response.json()
            if "task_status_url" in data:
                task_id = get_task_id(data)
                wait_for_task(api_client, task_id, headers={"Authorization": f"Bearer {owner_token}"})

            # Verify: editor has count 2, owner has count 1
            editor_count = self._get_user_file_count(api_client, editor_token)
            owner_count = self._get_user_file_count(api_client, owner_token)
            assert editor_count == 2, f"Editor file_count should be 2, got {editor_count}"
            assert owner_count == 1, f"Owner file_count should be 1, got {owner_count}"

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, editor["id"])
            self._cleanup_user(api_client, owner["id"])

    def test_partition_delete_decrements_per_uploader(self, api_client):
        """Test that deleting a partition decrements file_count for each uploader independently."""
        user_a = self._create_user_with_quota(api_client, "partition_del_user_a", file_quota=-1)
        user_b = self._create_user_with_quota(api_client, "partition_del_user_b", file_quota=-1)
        token_a = user_a["token"]
        token_b = user_b["token"]
        partition_name = f"partition-del-multi-{user_a['id']}"

        try:
            self._create_partition(api_client, partition_name, token_a)

            # Add user B as editor
            response = api_client.post(
                f"/partition/{partition_name}/users",
                data={"user_id": user_b["id"], "role": "editor"},
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert response.status_code == 201, f"Failed to add user B: {response.text}"

            # User A uploads 2 files
            for i in range(2):
                response = self._upload_file(api_client, partition_name, f"a-file-{i}", token_a, f"A content {i}")
                assert response.status_code in [200, 201, 202]
                data = response.json()
                if "task_status_url" in data:
                    wait_for_task(api_client, get_task_id(data), headers={"Authorization": f"Bearer {token_a}"})

            # User B uploads 2 files
            for i in range(2):
                response = self._upload_file(api_client, partition_name, f"b-file-{i}", token_b, f"B content {i}")
                assert response.status_code in [200, 201, 202]
                data = response.json()
                if "task_status_url" in data:
                    wait_for_task(api_client, get_task_id(data), headers={"Authorization": f"Bearer {token_b}"})

            # Verify counts before deletion
            count_a = self._get_user_file_count(api_client, token_a)
            count_b = self._get_user_file_count(api_client, token_b)
            assert count_a == 2, f"User A should have 2 files, got {count_a}"
            assert count_b == 2, f"User B should have 2 files, got {count_b}"

            # Delete partition — should decrement each uploader's count independently
            response = api_client.delete(f"/partition/{partition_name}")
            assert response.status_code in [200, 204], f"Failed to delete partition: {response.text}"

            # Both users' counts should be 0
            count_a = self._get_user_file_count(api_client, token_a)
            count_b = self._get_user_file_count(api_client, token_b)
            assert count_a == 0, f"User A file_count should be 0 after partition delete, got {count_a}"
            assert count_b == 0, f"User B file_count should be 0 after partition delete, got {count_b}"

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, user_b["id"])
            self._cleanup_user(api_client, user_a["id"])

    def test_file_count_stable_on_replace(self, api_client):
        """Test that put_file (replace) keeps file_count unchanged."""
        import io

        user = self._create_user_with_quota(api_client, "replace_test_user", file_quota=-1)
        user_id = user["id"]
        user_token = user["token"]
        partition_name = f"replace-test-{user_id}"
        headers = {"Authorization": f"Bearer {user_token}"}

        try:
            self._create_partition(api_client, partition_name, user_token)

            # Upload a file
            response = self._upload_file(api_client, partition_name, "replaceable-file", user_token, "Original")
            assert response.status_code in [200, 201, 202]
            data = response.json()
            if "task_status_url" in data:
                task_id = get_task_id(data)
                wait_for_task(api_client, task_id, headers=headers)

            count_before = self._get_user_file_count(api_client, user_token)
            assert count_before == 1, f"Expected file_count 1 before replace, got {count_before}"

            # Replace the file via PUT
            file_obj = io.BytesIO(b"Updated content")
            response = api_client.put(
                f"/indexer/partition/{partition_name}/file/replaceable-file",
                files={"file": ("replaceable-file.txt", file_obj, "text/plain")},
                data={"metadata": "{}"},
                headers=headers,
            )
            assert response.status_code in [200, 201, 202], f"Replace failed: {response.text}"
            data = response.json()
            if "task_status_url" in data:
                task_id = get_task_id(data)
                wait_for_task(api_client, task_id, headers=headers)

            # file_count should still be 1
            count_after = self._get_user_file_count(api_client, user_token)
            assert count_after == 1, f"Expected file_count 1 after replace, got {count_after}"

        finally:
            self._cleanup_partition(api_client, partition_name)
            self._cleanup_user(api_client, user_id)


class TestTaskCancellation:
    """Test task cancellation state transitions and queue info counters."""

    @pytest.fixture
    def file_to_cancel(self, request, pdf_file_path, tmp_path):
        """The PDF, or on ``queue`` a text that takes seconds to index.

        A worker can commit the small PDF before the cancel arrives, which then answers 409.
        """
        if os.environ.get("INDEXING_BACKEND") == "ray":
            return pdf_file_path, "application/pdf"
        path = tmp_path / "to-cancel.txt"
        path.write_text("\n\n".join(f"Paragraph {i} of {request.node.name}, to be cancelled." for i in range(20000)))
        return path, "text/plain"

    def test_cancel_task_sets_cancelled_state(self, api_client, created_partition, file_to_cancel):
        """Cancelling a task immediately after upload must set its state to CANCELLED."""
        file_id = "cancel-state-test-001"

        path, mimetype = file_to_cancel
        with open(path, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": (path.name, f, mimetype)},
                data={"metadata": "{}"},
            )

        assert response.status_code in [200, 201, 202]
        task_id = get_task_id(response.json())

        # Cancel while the task is most likely still QUEUED
        cancel_response = api_client.delete(f"/indexer/task/{task_id}")
        assert cancel_response.status_code == 200
        assert "Cancellation signal sent" in cancel_response.json()["message"]

        if os.environ.get("INDEXING_BACKEND") != "ray":
            # A job a worker already claimed is cancelled once that worker has stopped it.
            wait_for_cancellation(api_client, task_id)

        # On Ray, the state must be CANCELLED right after the cancel endpoint returns
        status_response = api_client.get(f"/indexer/task/{task_id}")
        assert status_response.status_code == 200
        assert status_response.json()["task_state"] == "CANCELLED"

    def test_cancel_increments_total_cancelled(self, api_client, created_partition, file_to_cancel):
        """Cancelling a task must increment total_cancelled in /queue/info."""
        info_before = api_client.get("/queue/info")
        assert info_before.status_code == 200
        cancelled_before = info_before.json()["tasks"]["total_cancelled"]

        file_id = "cancel-count-test-001"

        path, mimetype = file_to_cancel
        with open(path, "rb") as f:
            response = api_client.post(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": (path.name, f, mimetype)},
                data={"metadata": "{}"},
            )

        assert response.status_code in [200, 201, 202]
        task_id = get_task_id(response.json())

        cancel_response = api_client.delete(f"/indexer/task/{task_id}")
        assert cancel_response.status_code == 200

        wait_for_cancellation(api_client, task_id)

        info_after = api_client.get("/queue/info")
        assert info_after.status_code == 200
        cancelled_after = info_after.json()["tasks"]["total_cancelled"]

        assert cancelled_after == cancelled_before + 1

    def test_cancel_nonexistent_task_returns_404(self, api_client):
        """Cancelling a task that does not exist must return 404."""
        response = api_client.delete("/indexer/task/nonexistent-cancel-task-99999")
        assert response.status_code == 404


@pytest.mark.skipif(
    os.environ.get("FILE_FENCES", "postgres") != "postgres" or os.environ.get("INDEXING_BACKEND") != "ray",
    reason="Postgres file fences on the Ray path only (#1430)",
)
class TestPostgresFileFences:
    """Run by the api-tests-ray-backend job, on the default FILE_FENCES; api-tests-ray-fences skips it.

    On ``queue`` a replace of a file being indexed is accepted (``TestQueueReplace``).
    """

    def test_a_replace_while_the_file_is_indexing_is_refused(self, api_client, created_partition, tmp_path):
        file_id = "fenced-replace-001"
        first = api_client.post(
            f"/indexer/partition/{created_partition}/file/{file_id}",
            files={"file": ("first.txt", b"The first version of the file.", "text/plain")},
            data={"metadata": "{}"},
        )
        assert first.status_code in [200, 201, 202]
        wait_for_task(api_client, get_task_id(first.json()))

        # Large enough to take seconds to chunk and embed, and needs no fixture
        # file: the PDF the other tests use isn't present in CI.
        large = tmp_path / "large.txt"
        large.write_text(
            "\n\n".join(f"Paragraph {i}: the fence holds this file while it is indexed." for i in range(20000))
        )
        with open(large, "rb") as f:
            running = api_client.put(
                f"/indexer/partition/{created_partition}/file/{file_id}",
                files={"file": ("large.txt", f, "text/plain")},
                data={"metadata": "{}"},
            )
        assert running.status_code in [200, 201, 202]
        task_id = get_task_id(running.json())

        refused = api_client.put(
            f"/indexer/partition/{created_partition}/file/{file_id}",
            files={"file": ("replacement.txt", b"A different, short replacement.", "text/plain")},
            data={"metadata": "{}"},
        )

        if refused.status_code != 409:
            state = api_client.get(f"/indexer/task/{task_id}").json().get("task_state")
            pytest.fail(
                f"the second replace answered {refused.status_code}, not 409; the first replace ({task_id}) "
                f"is now {state}. COMPLETED means it may have finished before the second one arrived, "
                "so the test indexed too fast for the race; any other state means the fence did not hold."
            )
        assert refused.json()["detail"].startswith("[DOCUMENT_INDEXING_IN_PROGRESS]")
        assert refused.json()["extra"]["existing_task_id"] == task_id
        wait_for_task(api_client, task_id)


@pytest.mark.skipif(os.environ.get("INDEXING_BACKEND") == "ray", reason="the queue backend only (#1602)")
class TestQueueReplace:
    """Run by the api-tests job, on the default INDEXING_BACKEND; the api-tests-ray-* jobs skip it."""

    def test_the_last_of_two_replaces_is_the_version_kept(self, api_client, created_partition):
        """The queue refuses neither: a replace still waiting is cancelled, and one that runs is followed."""
        url = f"/indexer/partition/{created_partition}/file/queued-replace-001"

        def send(method: str, name: str) -> str:
            response = api_client.request(
                method,
                url,
                files={"file": (f"{name}.txt", f"The {name} version of the file.".encode(), "text/plain")},
                data={"metadata": "{}"},
            )
            assert response.status_code in [201, 202], response.text
            return get_task_id(response.json())

        wait_for_task(api_client, send("POST", "original"))
        second, third = send("PUT", "second"), send("PUT", "third")
        wait_for_task(api_client, third)

        state = api_client.get(f"/indexer/task/{second}").json()["task_state"]
        assert state in {"CANCELLED", "COMPLETED"}
        kept = api_client.get(f"/partition/{created_partition}/file/queued-replace-001")
        assert kept.status_code == 200, kept.text
        assert kept.json()["metadata"]["filename"] == "third.txt"
