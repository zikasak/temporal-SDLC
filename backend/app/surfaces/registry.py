"""Registry of the kinds of surface a criterion can be routed to and verified through.

A surface is something of a project that tests can observe: its HTTP API, a seam of its
code, a page of its web client or, for any other application, whatever a repository's own
descriptor (`.sdlc/surfaces.yaml`) says a runner can drive, such as a command line, a
terminal screen or a desktop window. The platform knows no framework, toolkit or language
of such an application: the `command` kind is defined by the repository alone.

To add a kind, call `register`.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class SurfaceKind:
    # The registry key, and what a surface and its verification record as its kind.
    name: str
    # What the routing agent and the user are shown.
    label: str
    # How the routing agent is told what the route observes.
    description: str
    # The route a criterion has when it is observed through the kind. The HTTP contract
    # tests keep the route they always had.
    route: str
    # Whether a project declares it in its descriptor. A built-in kind that is not
    # declared (component, browser) is found in the code instead.
    declared: bool
    # Whether verification starts the service beside the kind's runner: only HTTP.
    needs_service: bool = False


# The routes that are available whatever surfaces a project has (FR-337): a criterion no
# surface observes, and one the code already meets.
UNOBSERVABLE = 'unobservable'
ALREADY_MET = 'already_met'
FALLBACK_ROUTES: dict[str, str] = {
    'component': ('The criterion is observed in-process at a seam of the code, through a '
                  'component contract of stubs.'),
    UNOBSERVABLE: ('No surface can observe the criterion, such as one that only says how '
                   'something looks (pixels, layout, colour) and no declared surface can '
                   'check it.'),
    ALREADY_MET: ('The code as the repository holds it already does all of the criterion.'),
}

_KINDS: dict[str, SurfaceKind] = {}


class UnknownSurfaceKind(ValueError):
    pass


def register(kind: SurfaceKind) -> SurfaceKind:
    if kind.name in _KINDS:
        raise ValueError(f'Surface kind {kind.name} is already registered.')
    if any(item.route == kind.route for item in _KINDS.values()):
        raise ValueError(f'Route {kind.route} is already taken by another surface kind.')
    _KINDS[kind.name] = kind
    return kind


def kinds() -> list[SurfaceKind]:
    return list(_KINDS.values())


def declared_kinds() -> list[SurfaceKind]:
    """The kinds a repository's descriptor may declare."""
    return [kind for kind in _KINDS.values() if kind.declared]


def get_kind(name: str | None) -> SurfaceKind:
    kind = _KINDS.get((name or '').strip().lower())
    if kind is None:
        raise UnknownSurfaceKind(
            f'Unknown surface kind {name!r}. Known: {", ".join(_KINDS)}.')
    return kind


def kind_of_route(route: str) -> SurfaceKind | None:
    """The kind a route is observed through; None for a route no kind owns."""
    return next((kind for kind in _KINDS.values() if kind.route == route), None)


def all_routes() -> tuple[str, ...]:
    """Every route a criterion can have: those of the registered kinds, then the fallback
    routes."""
    routes = [kind.route for kind in _KINDS.values()]
    return tuple([*routes, *(route for route in FALLBACK_ROUTES if route not in routes)])


# The HTTP kind is registered first: its route, `contract`, is the one the delivery always
# had, and the routes are listed in this order.
http = register(SurfaceKind(
    name='http', label='HTTP API', route='contract', declared=True, needs_service=True,
    description=('The criterion is observed over HTTP against the running service, by '
                 'contract tests written from the OpenAPI document.')))
component = register(SurfaceKind(
    name='component', label='Component', route='component', declared=False,
    description=FALLBACK_ROUTES['component']))
browser = register(SurfaceKind(
    name='browser', label='Browser page', route='browser', declared=False,
    description=('The criterion is observed in a real browser on a page of a part\'s built '
                 'web client, through a page contract.')))
command = register(SurfaceKind(
    name='command', label='Command', route='command', declared=True,
    description=('The criterion is observed by the repository\'s own runner, which the '
                 'descriptor defines: it drives the application however the repository '
                 'says and writes JUnit XML.')))


def route_names(offered: tuple[str, ...] | list[str] | None = None) -> tuple[str, ...]:
    """The routes the routing agent may choose from: those of the kinds in `offered` (kind
    names; every registered kind when None) and the fallback routes, which are always
    available (FR-337)."""
    routes = [kind.route for kind in _KINDS.values() if offered is None or kind.name in offered]
    # A fallback route a kind owns (the component seam) needs the kind: a language without
    # component contracts has no seam to route to. The others are always there.
    return tuple([*routes, *(route for route in FALLBACK_ROUTES
                             if route not in routes and kind_of_route(route) is None)])


def kind_name_of(route: str | None) -> str | None:
    """The name of the kind a route is observed through; None for a fallback route."""
    kind = kind_of_route(route) if route else None
    return kind.name if kind else None


def describe_routes(offered: tuple[str, ...] | list[str] | None = None,
                    surfaces: list[dict[str, str]] | None = None) -> str:
    """The list of routes the routing agent's prompt gives, assembled from the registered
    kinds' descriptions and the fallback routes. `surfaces` are the project's declared
    surfaces that are offered (`name`, `kind`, `description`), listed under their kind's
    route."""
    lines: list[str] = []
    for route in route_names(offered):
        kind = kind_of_route(route)
        text = kind.description if kind else FALLBACK_ROUTES[route]
        lines.append(f'- `{route}`: {text}')
        if kind and kind.declared and kind.name != 'http':
            for surface in surfaces or []:
                if surface.get('kind') == kind.name:
                    lines.append(f'    surface `{surface["name"]}`: {surface.get("description", "")}')
    return '\n'.join(lines)
