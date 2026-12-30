"""独立 Worker 侧轻量 Web / PluginPage / Admin 采集壳（全路由 HMAC 验签 + HTTPConnection WS 兼容）。"""

from __future__ import annotations

import sys
import json
import types
from enum import Enum
from typing import TYPE_CHECKING, Dict, List, Tuple, Union, Optional, Protocol, runtime_checkable
from pathlib import Path
from collections.abc import Callable, Iterable, Sequence

from fastapi import FastAPI, APIRouter, HTTPException
from pydantic import BaseModel
from starlette.types import Send, Scope, ASGIApp, Receive
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from fastapi.dependencies.models import Dependant

from gscore_sdk.wire.catalog import (
    PageSpec,
    RouteSpec,
    AdminTableSpec,
    AdminColumnSpec,
)
from gsuid_core.utils.database.bind import DatabaseBind
from gsuid_core.runtime_bridge.proxy_auth import verify_internal_proxy_headers

if TYPE_CHECKING:
    from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState


class _WorkerInternalHmacMiddleware:
    """ASGI 中间件：所有发往 Worker Loopback 端口的 HTTP/WS 请求均须携带宿主有效 HMAC 信封。"""

    def __init__(self, app: ASGIApp, worker_secret: str) -> None:
        self._app = app
        self._secret = worker_secret

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stype = scope["type"]
        if stype in ("http", "websocket"):
            raw_headers = scope["headers"] if "headers" in scope else []
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_headers}
            method = str(scope["method"]) if stype == "http" and "method" in scope else "WEBSOCKET"
            path = str(scope["path"]) if "path" in scope else ""
            raw_qs = scope["query_string"] if "query_string" in scope else b""
            query = raw_qs.decode("latin-1") if isinstance(raw_qs, bytes) else str(raw_qs)
            verified_ip, sess = verify_internal_proxy_headers(
                self._secret,
                hdrs,
                method=method,
                path=path,
                query=query,
                check_replay=True,
            )
            if verified_ip is None:
                if stype == "http":
                    resp = JSONResponse({"detail": "Forbidden: missing valid host proxy signature"}, status_code=403)
                    await resp(scope, receive, send)
                    return
                await send({"type": "websocket.close", "code": 1008})
                return
            scope["_gscore_verified_ip"] = verified_ip
            scope["_gscore_verified_session"] = sess
        await self._app(scope, receive, send)


def _inspect_dependant_auth(
    dependant: Dependant,
    auth_fns: frozenset[object],
    admin_fns: frozenset[object],
    header_only_fns: frozenset[object],
) -> Tuple[bool, bool, bool]:
    """递归遍历 FastAPI Dependant 树，识别普通/管理员/仅 Header 鉴权依赖。"""
    req_auth = False
    req_admin = False
    header_only = False
    stack: List[Dependant] = [dependant]
    visited: set[int] = set()
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in visited:
            continue
        visited.add(cid)
        call = cur.call
        if call in header_only_fns:
            header_only = True
        if call in admin_fns:
            req_admin = True
            req_auth = True
        elif call in auth_fns:
            req_auth = True
        for sub in cur.dependencies:
            stack.append(sub)
    return req_auth, req_admin, header_only


@runtime_checkable
class _EffectiveRouteContextProto(Protocol):
    original_route: object
    starlette_route: object
    path: str
    methods: Optional[set[str]]
    dependant: Optional[Dependant]


@runtime_checkable
class _IncludedRouterProto(Protocol):
    def effective_route_contexts(self) -> Iterable[object]: ...


def _extract_route_specs(
    route: object,
    *,
    plugin_name: str,
    auth_fns: frozenset[object],
    admin_fns: frozenset[object],
    header_only_fns: frozenset[object],
) -> List[RouteSpec]:
    """提取直接路由或 FastAPI 0.165+ _IncludedRouter 延迟组合树的全部 HTTP/WS 路由规格。"""
    from fastapi.routing import APIRoute, APIWebSocketRoute

    if isinstance(route, _IncludedRouterProto):
        specs: List[RouteSpec] = []
        for ctx in route.effective_route_contexts():
            if not isinstance(ctx, _EffectiveRouteContextProto):
                continue
            orig = ctx.original_route
            starlette_r = ctx.starlette_route
            if isinstance(orig, APIRoute):
                dep = ctx.dependant if ctx.dependant is not None else orig.dependant
                req_auth, req_admin, header_only = _inspect_dependant_auth(dep, auth_fns, admin_fns, header_only_fns)
                raw_methods = ctx.methods if ctx.methods else orig.methods
                methods = sorted(str(m) for m in raw_methods) if raw_methods else ["GET"]
                specs.append(
                    RouteSpec(
                        path=ctx.path if ctx.path else orig.path,
                        methods=methods,
                        is_websocket=False,
                        require_auth=req_auth,
                        require_admin=req_admin,
                        header_only=header_only,
                        plugin_name=plugin_name,
                    )
                )
            elif isinstance(starlette_r, APIWebSocketRoute):
                req_auth, req_admin, header_only = _inspect_dependant_auth(
                    starlette_r.dependant, auth_fns, admin_fns, header_only_fns
                )
                specs.append(
                    RouteSpec(
                        path=starlette_r.path,
                        methods=["WEBSOCKET"],
                        is_websocket=True,
                        require_auth=req_auth,
                        require_admin=req_admin,
                        header_only=header_only,
                        plugin_name=plugin_name,
                    )
                )
            elif isinstance(orig, APIWebSocketRoute):
                dep = ctx.dependant if ctx.dependant is not None else orig.dependant
                req_auth, req_admin, header_only = _inspect_dependant_auth(dep, auth_fns, admin_fns, header_only_fns)
                specs.append(
                    RouteSpec(
                        path=ctx.path if ctx.path else orig.path,
                        methods=["WEBSOCKET"],
                        is_websocket=True,
                        require_auth=req_auth,
                        require_admin=req_admin,
                        header_only=header_only,
                        plugin_name=plugin_name,
                    )
                )
        return specs

    if isinstance(route, APIRoute):
        req_auth, req_admin, header_only = _inspect_dependant_auth(
            route.dependant, auth_fns, admin_fns, header_only_fns
        )
        methods = sorted(str(m) for m in route.methods) if route.methods else ["GET"]
        return [
            RouteSpec(
                path=route.path,
                methods=methods,
                is_websocket=False,
                require_auth=req_auth,
                require_admin=req_admin,
                header_only=header_only,
                plugin_name=plugin_name,
            )
        ]
    if isinstance(route, APIWebSocketRoute):
        req_auth, req_admin, header_only = _inspect_dependant_auth(
            route.dependant, auth_fns, admin_fns, header_only_fns
        )
        return [
            RouteSpec(
                path=route.path,
                methods=["WEBSOCKET"],
                is_websocket=True,
                require_auth=req_auth,
                require_admin=req_admin,
                header_only=header_only,
                plugin_name=plugin_name,
            )
        ]
    return []


def _session_role(user_data: object) -> str:
    if not isinstance(user_data, dict) or "user" not in user_data:
        return ""
    user = user_data["user"]
    if not isinstance(user, dict) or "role" not in user:
        return ""
    role = user["role"]
    return role if isinstance(role, str) else ""


class _ShimApiResponse(BaseModel):
    status: int = 0
    msg: str = "ok"
    data: object = None


def _resolve_model_db_bind_name(model_cls: type) -> str:
    for cls in model_cls.__mro__:
        if "__db_bind__" in cls.__dict__:
            raw_bind = cls.__dict__["__db_bind__"]
            if isinstance(raw_bind, DatabaseBind):
                return raw_bind.name
    return "core"


def install_worker_web_shims(
    runtime: WorkerRuntimeState,
    shimmed: Dict[str, types.ModuleType],
    is_suppressed: Callable[[], bool],
) -> None:
    """安装 Worker 侧轻量 FastAPI 代理、HMAC 内部验签 auth 与 plugin_page 采集器。"""
    local_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    local_app.add_middleware(_WorkerInternalHmacMiddleware, worker_secret=runtime.worker_secret)

    def _verify_worker_session(conn: HTTPConnection) -> Dict[str, object]:
        scope = conn.scope
        if "_gscore_verified_session" in scope:
            cached = scope["_gscore_verified_session"]
            if cached is None:
                raise HTTPException(status_code=401, detail="未授权（缺少有效宿主内部签名信封）")
            if isinstance(cached, dict):
                return dict(cached)
        hdrs = {str(k): str(v) for k, v in conn.headers.items()}
        method = str(scope["method"]) if scope["type"] == "http" and "method" in scope else "WEBSOCKET"
        path = str(scope["path"]) if "path" in scope else ""
        raw_qs = scope["query_string"] if "query_string" in scope else b""
        query = raw_qs.decode("latin-1") if isinstance(raw_qs, bytes) else str(raw_qs)
        _ip, sess = verify_internal_proxy_headers(
            runtime.worker_secret, hdrs, method=method, path=path, query=query, check_replay=True
        )
        if sess is None:
            raise HTTPException(status_code=401, detail="未授权（缺少有效宿主内部签名信封）")
        return dict(sess)

    def _shim_require_auth(conn: HTTPConnection) -> Dict[str, object]:
        return _verify_worker_session(conn)

    def _shim_require_admin(conn: HTTPConnection) -> Dict[str, object]:
        sess = _verify_worker_session(conn)
        if _session_role(sess) != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")
        return sess

    def _shim_require_auth_header(conn: HTTPConnection) -> Dict[str, object]:
        return _verify_worker_session(conn)

    def _shim_require_admin_header(conn: HTTPConnection) -> Dict[str, object]:
        sess = _verify_worker_session(conn)
        if _session_role(sess) != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")
        return sess

    def _shim_verify_token(authorization: Optional[str] = None, token: Optional[str] = None) -> None:
        del authorization, token
        return None

    auth_fns: frozenset[object] = frozenset({_shim_require_auth, _shim_require_auth_header})
    admin_fns: frozenset[object] = frozenset({_shim_require_admin, _shim_require_admin_header})
    header_only_fns: frozenset[object] = frozenset({_shim_require_auth_header, _shim_require_admin_header})

    route_spec_map: Dict[int, List[RouteSpec]] = {}

    def _capture_new_routes(before_len: int) -> None:
        if is_suppressed():
            return
        for route in local_app.router.routes[before_len:]:
            specs = _extract_route_specs(
                route,
                plugin_name=runtime.plugin_name,
                auth_fns=auth_fns,
                admin_fns=admin_fns,
                header_only_fns=header_only_fns,
            )
            if specs:
                runtime.local_app = local_app
                route_spec_map[id(route)] = specs
                runtime.routes.extend(specs)

    class _WorkerAppProxy:
        def _wrap_deco(
            self,
            registrar: Callable[..., Callable[[Callable[..., object]], Callable[..., object]]],
            path: str,
            **kwargs: object,
        ) -> Callable[[Callable[..., object]], Callable[..., object]]:
            inner_deco = registrar(path, **kwargs)

            def _apply(fn: Callable[..., object]) -> Callable[..., object]:
                before = len(local_app.router.routes)
                res = inner_deco(fn)
                _capture_new_routes(before)
                return res

            return _apply

        def get(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.get, path, **kwargs)

        def post(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.post, path, **kwargs)

        def put(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.put, path, **kwargs)

        def patch(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.patch, path, **kwargs)

        def delete(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.delete, path, **kwargs)

        def head(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.head, path, **kwargs)

        def options(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.options, path, **kwargs)

        def api_route(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.api_route, path, **kwargs)

        def websocket(self, path: str, **kwargs: object) -> Callable[[Callable[..., object]], Callable[..., object]]:
            return self._wrap_deco(local_app.websocket, path, **kwargs)

        def add_api_websocket_route(
            self,
            path: str,
            endpoint: Callable[..., object],
            name: Optional[str] = None,
            *,
            dependencies: Optional[Iterable[object]] = None,
        ) -> None:
            from fastapi.params import Depends as DependsParam

            before = len(local_app.router.routes)
            dep_list = [d for d in dependencies if isinstance(d, DependsParam)] if dependencies is not None else None
            local_app.add_api_websocket_route(path, endpoint, name=name, dependencies=dep_list)
            _capture_new_routes(before)

        def add_api_route(
            self,
            path: str,
            endpoint: Callable[..., object],
            *,
            methods: Optional[List[str]] = None,
            dependencies: Optional[Iterable[object]] = None,
            tags: Optional[List[Union[str, Enum]]] = None,
            response_model: object = None,
            status_code: Optional[int] = None,
            name: Optional[str] = None,
            include_in_schema: bool = True,
            summary: Optional[str] = None,
            description: Optional[str] = None,
            deprecated: Optional[bool] = None,
        ) -> None:
            from fastapi.params import Depends as DependsParam

            before = len(local_app.router.routes)
            dep_list = [d for d in dependencies if isinstance(d, DependsParam)] if dependencies is not None else None
            local_app.add_api_route(
                path,
                endpoint,
                methods=methods,
                dependencies=dep_list,
                tags=tags,
                response_model=response_model,
                status_code=status_code,
                name=name,
                include_in_schema=include_in_schema,
                summary=summary,
                description=description,
                deprecated=deprecated,
            )
            _capture_new_routes(before)

        def include_router(
            self,
            router: APIRouter,
            *,
            prefix: str = "",
            tags: Optional[Sequence[Union[str, Enum]]] = None,
            dependencies: Optional[Sequence[object]] = None,
            include_in_schema: bool = True,
            deprecated: Optional[bool] = None,
        ) -> None:
            from fastapi.params import Depends as DependsParam

            if not isinstance(router, APIRouter):
                raise TypeError(f"Expected APIRouter, got {type(router).__name__}")
            before = len(local_app.router.routes)
            dep_list = [d for d in dependencies if isinstance(d, DependsParam)] if dependencies is not None else None
            tag_list: Optional[List[Union[str, Enum]]] = list(tags) if tags is not None else None
            local_app.include_router(
                router,
                prefix=prefix,
                tags=tag_list,
                dependencies=dep_list,
                include_in_schema=include_in_schema,
                deprecated=deprecated,
            )
            _capture_new_routes(before)

        def exception_handler(self, exc_class_or_status_code: Union[int, type[Exception]]) -> Callable[..., object]:
            return local_app.exception_handler(exc_class_or_status_code)

        @property
        def state(self) -> object:
            return local_app.state

        @property
        def router(self) -> APIRouter:
            return local_app.router

        def remove_routes(self, routes: Iterable[object]) -> None:
            stale_spec_ids: set[int] = set()
            for route in routes:
                specs = route_spec_map.pop(id(route), None)
                if specs:
                    stale_spec_ids.update(id(s) for s in specs)
            if stale_spec_ids:
                runtime.routes[:] = [s for s in runtime.routes if id(s) not in stale_spec_ids]

    app_proxy = _WorkerAppProxy()
    web_app_mod = types.ModuleType("gsuid_core.web_app")
    web_app_mod.__dict__["app"] = app_proxy
    shimmed["gsuid_core.web_app"] = web_app_mod

    app_app_mod = types.ModuleType("gsuid_core.webconsole.app_app")
    app_app_mod.__dict__["app"] = app_proxy
    shimmed["gsuid_core.webconsole.app_app"] = app_app_mod

    web_api_mod = types.ModuleType("gsuid_core.webconsole.web_api")
    web_api_mod.__dict__["require_auth"] = _shim_require_auth
    web_api_mod.__dict__["require_admin"] = _shim_require_admin
    web_api_mod.__dict__["require_auth_header"] = _shim_require_auth_header
    web_api_mod.__dict__["require_admin_header"] = _shim_require_admin_header
    web_api_mod.__dict__["verify_token"] = _shim_verify_token
    web_api_mod.__dict__["session_role"] = _session_role
    web_api_mod.__dict__["ApiResponse"] = _ShimApiResponse
    shimmed["gsuid_core.webconsole.web_api"] = web_api_mod

    sys.modules["gsuid_core.web_app"] = web_app_mod
    sys.modules["gsuid_core.webconsole.app_app"] = app_app_mod
    sys.modules["gsuid_core.webconsole.web_api"] = web_api_mod

    import gsuid_core.webconsole.plugin_page as pp_mod

    orig_reg_page = pp_mod.register_plugin_page

    def _shim_register_plugin_page(
        *,
        title: str,
        static_dir: str | Path,
        page_id: str = "main",
        plugin: str | None = None,
        description: str = "",
        confirm_message: str = "",
        title_i18n: dict[str, str] | None = None,
        description_i18n: dict[str, str] | None = None,
        confirm_message_i18n: dict[str, str] | None = None,
        index: str = "index.html",
        icon: str = "",
        locales_dir: str | Path | None = None,
    ) -> pp_mod.PluginPageSpec:
        caller_frame = sys._getframe(1)
        caller_dir = Path(caller_frame.f_code.co_filename).resolve().parent
        sd_path = Path(static_dir)
        resolved_static = sd_path if sd_path.is_absolute() else (caller_dir / sd_path).resolve()
        resolved_locales: Optional[Path] = None
        if locales_dir is not None:
            lp = Path(locales_dir)
            resolved_locales = lp if lp.is_absolute() else (caller_dir / lp).resolve()
        spec = orig_reg_page(
            title=title,
            static_dir=resolved_static,
            page_id=page_id,
            plugin=plugin or runtime.plugin_name,
            description=description,
            confirm_message=confirm_message,
            title_i18n=title_i18n,
            description_i18n=description_i18n,
            confirm_message_i18n=confirm_message_i18n,
            index=index,
            icon=icon,
            locales_dir=resolved_locales,
        )
        if not is_suppressed():
            new_spec = PageSpec(
                plugin=spec.plugin,
                plugin_id=spec.plugin_id,
                page_id=spec.page_id,
                static_dir=str(spec.static_dir),
                index=spec.index,
                title=dict(spec.title),
                description=dict(spec.description),
                confirm_message=dict(spec.confirm_message),
                icon=spec.icon,
                locales_dir=str(spec.locales_dir) if spec.locales_dir is not None else None,
            )
            runtime.pages[:] = [
                p for p in runtime.pages if not (p.plugin_id == new_spec.plugin_id and p.page_id == new_spec.page_id)
            ]
            runtime.pages.append(new_spec)
        return spec

    pp_mod.__dict__["register_plugin_page"] = _shim_register_plugin_page

    import gsuid_core.webconsole.mount_app as mount_mod

    orig_reg_admin = mount_mod.site.register_admin

    def _shim_register_admin(
        *admin_cls: type[mount_mod.GsAdminModel], _ADD: bool = False
    ) -> type[mount_mod.GsAdminModel]:
        res = orig_reg_admin(*admin_cls, _ADD=_ADD)
        if not is_suppressed():
            for cls in admin_cls:
                model_cls = cls.model
                if model_cls is None:
                    continue
                m_dict = model_cls.__dict__
                tname = str(m_dict["__tablename__"]) if "__tablename__" in m_dict else model_cls.__name__.lower()
                ps = cls.page_schema
                label = str(ps.label) if ps is not None and ps.label else tname
                pk = str(cls.pk_name)
                bind_name = _resolve_model_db_bind_name(model_cls)
                cols: List[AdminColumnSpec] = []
                for fname, finfo in model_cls.model_fields.items():
                    def_json: Optional[str] = None
                    raw_def = finfo.default
                    if raw_def is None or isinstance(raw_def, (bool, int, float, str)):
                        def_json = json.dumps(raw_def, ensure_ascii=False)
                    elif isinstance(raw_def, (dict, list)):
                        try:
                            def_json = json.dumps(raw_def, ensure_ascii=False)
                        except (TypeError, ValueError):
                            def_json = None
                    cols.append(
                        AdminColumnSpec(
                            name=str(fname),
                            title=str(finfo.title or fname),
                            col_type=str(finfo.annotation),
                            nullable=not finfo.is_required(),
                            default_json=def_json,
                        )
                    )
                runtime.admin_tables.append(
                    AdminTableSpec(
                        plugin_name=runtime.plugin_name,
                        table_name=tname,
                        label=label,
                        pk_name=pk,
                        db_bind_name=bind_name,
                        columns=cols,
                    )
                )
        return res

    mount_mod.site.__dict__["register_admin"] = _shim_register_admin
