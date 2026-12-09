# Copyright (c) 2020 Kirill Klenov

"""Simple Base for ASGI Apps."""

from __future__ import annotations

from functools import partial
from inspect import isclass, iscoroutinefunction
from typing import TYPE_CHECKING, Any, Callable, Self, TypeVar, cast

from http_router import PrefixedRoute

from .errors import (
    ASGIConnectionClosedError,
    ASGIInvalidMethodError,
    ASGINotFoundError,
    ASGIRequestEntityTooLargeError,
)
from .logs import logger
from .middleware import LifespanMiddleware, StaticFilesMiddleware
from .request import Request
from .response import Response, ResponseError, parse_response
from .router import Router
from .utils import close_websocket, parse_host, to_awaitable

if TYPE_CHECKING:
    import logging
    from collections.abc import Iterable
    from pathlib import Path

    from http_router.types import THostsArg, TMethods, TPath

    from .types import TASGIReceive, TASGIScope, TASGISend, TExceptionHandler, TVExceptionHandler

T = TypeVar("T")
TRouteHandler = TypeVar("TRouteHandler", bound=Callable[[Request], Any])
TCallable = TypeVar("TCallable", bound=Callable[..., Any])


class App:
    """A helper class to build ASGI applications quickly and efficiently.

    Features:
        - Routing with flexible path and method matching
        - ASGI-Tools :class:`Request`, :class:`Response` integration
        - Exception management and custom error handlers
        - Static files serving
        - Lifespan events (startup/shutdown)
        - Simple middleware support

    :param debug: Enable debug mode (more logging, raise unhandled exceptions)
    :type debug: bool
    :param logger: Custom logger for the application
    :type logger: logging.Logger
    :param static_url_prefix: URL prefix for static files
    :type static_url_prefix: str
    :param static_folders: List of folders to serve static files from
    :type static_folders: Optional[list[str | Path]]
    :param trim_last_slash: Treat "/path" and "/path/" as the same route
    :type trim_last_slash: bool
    :raises ValueError: If static_url_prefix is set without static_folders
    :raises TypeError: If static_folders is not a list of strings or Paths
    :raises RuntimeError: If the app is not an ASGI application

    Example:
        >>> from asgi_tools import App
        >>> app = App()
        >>> @app.route("/")
        ... async def homepage(request):
        ...     return "Hello, World!"
    """

    exception_handlers: dict[type, TExceptionHandler]

    def __init__(
        self,
        *,
        debug: bool = False,
        logger: logging.Logger = logger,
        static_url_prefix: str = "/static",
        static_folders: list[str | Path] | None = None,
        trim_last_slash: bool = False,
        use_hosts: bool = False,
    ):
        """Initialize the ASGI application with routing, logging, static files,
           and lifespan support.

        :param debug: Enable debug mode (more logging, raise unhandled exceptions)
        :type debug: bool
        :param logger: Custom logger for the application
        :type logger: logging.Logger
        :param static_url_prefix: URL prefix for static files
        :type static_url_prefix: str
        :param static_folders: List of folders to serve static files from
        :type static_folders: Optional[list[str|Path]]
        :param trim_last_slash: Treat "/path" and "/path/" as the same route
        :type trim_last_slash: bool
        :param use_hosts: Match routes registered with ``hosts`` against the request host
        :type use_hosts: bool
        """

        # Register base exception handlers
        self.exception_handlers = {
            ASGIConnectionClosedError: to_awaitable(lambda _, __: None),
            ASGIRequestEntityTooLargeError: to_awaitable(
                lambda _, __: ResponseError.REQUEST_ENTITY_TOO_LARGE()
            ),
        }

        # Setup routing
        self.router = Router(
            trim_last_slash=trim_last_slash, validator=callable, converter=to_awaitable
        )

        # Setup logging
        self.logger = logger

        # Match the request host against ``hosts`` routes
        self.use_hosts = use_hosts

        # Setup app
        self.__app__ = self.__match__

        # Setup lifespan
        self.lifespan = LifespanMiddleware(
            self.__process__, ignore_errors=not debug, logger=self.logger
        )

        # Enable middleware for static files
        if static_folders and static_url_prefix:
            md = StaticFilesMiddleware.setup(folders=static_folders, url_prefix=static_url_prefix)
            self.middleware(md)

        # Debug mode
        self.debug = debug

        # Handle unknown exceptions
        if not debug:

            async def handle_unknown_exception(_: Request, exc: BaseException) -> Response:
                self.logger.error(exc, exc_info=(type(exc), exc, exc.__traceback__))
                return ResponseError.INTERNAL_SERVER_ERROR()

            self.exception_handlers[Exception] = handle_unknown_exception

        self.internal_middlewares: list[Callable[..., Any]] = []

    async def __call__(self, scope: TASGIScope, receive: TASGIReceive, send: TASGISend) -> None:
        """ASGI entrypoint. Converts the given scope into a request and processes it."""
        await self.lifespan(scope, receive, send)

    async def __process__(  # noqa: PLR0912
        self, scope: TASGIScope, receive: TASGIReceive, send: TASGISend
    ) -> None:
        """Internal request processing: builds a Request, calls the app, and handles exceptions."""
        scope["app"] = self
        scope_type = scope["type"]
        request = Request(scope, receive, send)
        try:
            response: Response | None = await self.__app__(request, receive, send)
            if response is not None:
                if scope_type == "websocket":
                    await close_websocket(send)
                else:
                    await response(scope, receive, send)

        # Handle exceptions
        except BaseException as exc:
            for etype in type(exc).mro():
                if etype in self.exception_handlers:
                    response = await self.exception_handlers[etype](request, exc)
                    if scope_type == "websocket":
                        await close_websocket(send)
                    else:
                        await parse_response(response)(scope, receive, send)
                    break
            else:
                if isinstance(exc, Response):
                    if scope_type == "websocket":
                        await close_websocket(send)
                    else:
                        await exc(scope, receive, send)
                else:
                    raise

    async def __match__(
        self, request: Request, _: TASGIReceive, send: TASGISend
    ) -> Response | None:
        """Finds and calls a route handler, parses the response, and handles routing exceptions."""
        scope = request.scope
        scope_type = scope["type"]
        root_path = scope.get("root_path", "")
        path = root_path + scope["path"] if root_path else scope["path"]
        host = parse_host(scope["headers"]) if self.use_hosts else None
        try:
            match = self.router(path, scope.get("method", "GET"), host)

        except ASGINotFoundError as exc:
            if scope_type == "websocket":
                await close_websocket(send)
                return None
            raise ResponseError.NOT_FOUND() from exc

        except ASGIInvalidMethodError as exc:
            if scope_type == "websocket":
                await close_websocket(send)
                return None
            raise ResponseError.METHOD_NOT_ALLOWED() from exc

        scope["endpoint"] = match.target
        scope["path_params"] = {} if match.params is None else match.params
        handler = cast("Callable[[Request], Any]", match.target)
        response = await handler(request)

        if scope_type == "http":
            return parse_response(response)

        # A websocket handler must manage the connection itself with ResponseWebSocket and
        # return None. Close the connection for an HTTP response instead of dropping it (hang)
        # or sending HTTP messages over the websocket (server crash).
        if response is not None:
            await close_websocket(send)

        return None

    def __route__(
        self, router: Router, *prefixes: str, hosts: THostsArg | None = None, **_: Any
    ) -> Self:
        """Mount this app as a nested application under given prefixes."""
        if isinstance(hosts, str):
            hosts = {hosts}

        for prefix in prefixes:
            route = RouteApp(prefix, set(), target=self, hosts=hosts)
            router.dynamic.insert(0, route)

        return self

    def middleware(self, md: TCallable, *, insert_first: bool = False) -> TCallable:
        """Register a middleware for the application.

        Middleware can be a coroutine (request/response) or a regular callable (lifespan).

        :param md: The middleware function or class
        :type md: TCallable
        :param insert_first: If True, insert as the first middleware
        :type insert_first: bool
        :return: The registered middleware
        :rtype: TCallable

        Example:
            >>> @app.middleware
            ... async def log_requests(handler, request):
            ...     print(f"Request: {request.method} {request.url}")
            ...     return await handler(request)
        """
        # Register as a simple middleware
        if iscoroutinefunction(md):
            if md not in self.internal_middlewares:
                if insert_first:
                    self.internal_middlewares.insert(0, md)
                else:
                    self.internal_middlewares.append(md)

            app = self.__match__
            for md_ in reversed(self.internal_middlewares):
                app = partial(md_, app)

            self.__app__ = app

        else:
            self.lifespan.bind(md(self.lifespan.app))

        return md

    def route(
        self,
        *paths: TPath,
        methods: TMethods | None = None,
        hosts: THostsArg | None = None,
        **opts: Any,
    ) -> Callable[[TRouteHandler], TRouteHandler]:
        """Register a route handler.

        :param paths: One or more URL paths to match
        :type paths: TPath
        :param methods: HTTP methods to match (GET, POST, etc.)
        :type methods: Optional[TMethods]
        :param hosts: Restrict the route to the given host(s), compared case-insensitively
            and ignoring the port. Requires ``use_hosts=True`` on the application
        :type hosts: Optional[THostsArg]
        :param opts: Additional options for the route
        :type opts: Any
        :return: Decorator function
        :rtype: Callable[[TRouteHandler], TRouteHandler]
        """
        return self.router.route(*paths, methods=methods, hosts=hosts, **opts)

    def on_startup(self, fn: Callable[[], Any]) -> None:
        """Register a startup event handler.

        :param fn: The function to call on startup
        :type fn: Callable
        """
        return self.lifespan.on_startup(fn)

    def on_shutdown(self, fn: Callable[[], Any]) -> None:
        """Register a shutdown event handler.

        :param fn: The function to call on shutdown
        :type fn: Callable
        """
        return self.lifespan.on_shutdown(fn)

    def on_error(
        self, etype: type[BaseException]
    ) -> Callable[[TVExceptionHandler], TVExceptionHandler]:
        """Register a custom exception handler for a given exception type.

        :param etype: The exception type to handle
        :type etype: type[BaseException]
        :return: A decorator to register the handler
        :rtype: Callable

        Example:
            >>> @app.on_error(TimeoutError)
            ... async def timeout_handler(request, error):
            ...     return 'Timeout occurred'
        """
        assert isclass(etype), f"Invalid exception type: {etype}"
        assert issubclass(etype, BaseException), f"Invalid exception type: {etype}"

        def recorder(handler: TVExceptionHandler) -> TVExceptionHandler:
            self.exception_handlers[etype] = to_awaitable(handler)
            return handler

        return recorder


class RouteApp(PrefixedRoute):
    """Custom route to submount an application under a given path prefix."""

    def __init__(
        self, path: str, methods: set[str], target: App, *, hosts: Iterable[str] | None = None
    ) -> None:
        """Create a submounted app callable for the given prefix."""
        path = path.rstrip("/")

        def app(request: Request) -> Any:
            subrequest = request.__copy__(path=request.path[len(path) :])
            return target.__app__(subrequest, request.receive, request.send)

        super().__init__(path, methods, app, hosts=set(hosts) if hosts is not None else None)
