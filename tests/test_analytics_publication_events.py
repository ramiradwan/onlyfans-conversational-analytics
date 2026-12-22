import pytest

from app.api.endpoints import insights

pytestmark = pytest.mark.ci_tier("fast")


def test_only_the_bridge_delivers_publication_changes():
    assert not any(route.path.endswith("/events") for route in insights.router.routes)
