"""The permission catalog: administrators have all of it, members only grants."""

from app.auth.permissions import PERMISSION_IDS, effective_permissions, is_known


def test_every_catalog_permission_has_a_label_and_description():
    from app.auth.permissions import PERMISSIONS
    assert PERMISSION_IDS
    for permission in PERMISSIONS:
        assert permission.label and permission.description
        assert is_known(permission.id)


def test_unknown_permissions_are_not_known():
    assert not is_known("flows.delete_anything")
    assert not is_known("")


def test_an_administrator_has_every_permission():
    assert set(effective_permissions(True, [])) == PERMISSION_IDS


def test_a_member_has_only_granted_permissions_that_are_in_the_catalog():
    granted = effective_permissions(False, ["flows.delete", "bogus", "flows.delete"])
    assert granted == ["flows.delete"]
    assert effective_permissions(False, []) == []
