"""Tests for the item models."""

from typing import Any

import pytest

from onedrive_personal_sdk.models.items import ItemParentReference, ItemUpdate

NEW_PARENT = ItemParentReference(
    id="folder-id", drive_id="drive-id", path="/drive/root:/Backups", name="Backups"
)


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        pytest.param(ItemUpdate(name="new.tar"), {"name": "new.tar"}, id="rename"),
        pytest.param(
            ItemUpdate(parent_reference=NEW_PARENT),
            {"parentReference": {"id": "folder-id"}},
            id="move",
        ),
        pytest.param(
            ItemUpdate(name="new.tar", description="", parent_reference=NEW_PARENT),
            {
                "name": "new.tar",
                "description": "",
                "parentReference": {"id": "folder-id"},
            },
            id="all",
        ),
    ],
)
def test_item_update(update: ItemUpdate, expected: dict[str, Any]) -> None:
    """Test only changed properties are sent, in the format of the Graph API."""
    assert update.to_dict() == expected
