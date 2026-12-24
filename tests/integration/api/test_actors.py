"""Ray actors API tests."""

import os

INDEXING_BACKEND = os.environ.get("INDEXING_BACKEND", "queue")


class TestActorsAPI:
    """Test Ray actors management endpoints."""

    def test_list_actors(self, api_client):
        """The listing names the backend of the stack under test; the queue backend runs no actors."""
        # Use trailing slash to avoid redirect
        response = api_client.get("/actors/")

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["backend"] == INDEXING_BACKEND, "INDEXING_BACKEND didn't reach the API"
        assert bool(data["actors"]) == (INDEXING_BACKEND == "ray")
