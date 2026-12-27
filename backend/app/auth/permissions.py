"""The permissions an administrator can grant to a user.

Administrators have every permission implicitly; a non-administrator has only the
permissions granted to them. The catalog is the whole vocabulary: granting a name
that is not here is an error, so a new permission is added here (and to the route
that enforces it) rather than being invented at grant time.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Permission:
    id: str
    label: str
    description: str


PERMISSIONS = (
    Permission("flows.delete", "Remove a task flow",
               "Delete a task flow and everything recorded for it."),
    Permission("settings.change", "Change settings",
               "Change the workflow and agent settings on the Settings page."),
    Permission("settings.change_endpoint", "Change the OpenAI endpoint",
               "Set up, change or remove the shared OpenAI-compatible endpoint."),
    Permission("settings.change_build_cache", "Change the build-cache registry",
               "Set up, change or remove the registry that keeps Docker build caches."),
    Permission("onboarding.start", "Start an onboarding",
               "Start a new onboarding for a repository."),
    Permission("requirements.start", "Start a requirements session",
               "Start a new requirements session, from a task or from a chat."),
    Permission("github.configure", "Configure GitHub",
               "Set up, check, replace or disconnect the shared GitHub App connection."),
    Permission("skills.manage", "Manage global skills",
               "Upload, replace, re-stage or delete the global skills."),
    Permission("surfaces.decide", "Decide surface runner code",
               "Approve or reject a surface's runner code before it is used."),
)

PERMISSION_IDS = frozenset(permission.id for permission in PERMISSIONS)


def is_known(permission: str) -> bool:
    return permission in PERMISSION_IDS


def effective_permissions(is_admin: bool, granted: list[str] | tuple[str, ...]) -> list[str]:
    """The permissions a user actually has, in catalog order: all of them for an
    administrator, otherwise only the granted ones that are still in the catalog."""
    if is_admin:
        return [permission.id for permission in PERMISSIONS]
    wanted = set(granted)
    return [permission.id for permission in PERMISSIONS if permission.id in wanted]


def label(permission: str) -> str:
    for item in PERMISSIONS:
        if item.id == permission:
            return item.label
    return permission
