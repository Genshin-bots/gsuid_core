"""WebConsole 安全路径校验、身份鉴权、GitHub 集成、商店排序与 SSRF 防护测试。"""

from __future__ import annotations

import os
import json
import time
import base64
import socket
import asyncio
from pathlib import Path
from urllib.parse import urlparse
from collections.abc import Mapping

import pytest
from fastapi import HTTPException
from pydantic import JsonValue
from aiohttp.abc import ResolveResult, AbstractResolver
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey, X25519PrivateKey

from tests._support import make_session_record
from gsuid_core.utils.path_safety import (
    PathEscapeError,
    safe_join,
    confine_to_root,
    is_safe_relpath,
    is_safe_filename,
)
from gsuid_core.webconsole.auth_crypto import (
    PROTOCOL_ID,
    JsonObject,
    AuthCryptoError,
    auth_keystore,
    maybe_decrypt_auth_body,
)


def _frontend_encrypt(
    fields: Mapping[str, JsonValue],
    *,
    ts: float | None = None,
    tamper_ct: bool = False,
) -> JsonObject:
    info = auth_keystore.public_info()
    pad = "=" * (-len(info["pubkey"]) % 4)
    server_pub = base64.urlsafe_b64decode(info["pubkey"] + pad)

    client_priv = X25519PrivateKey.generate()
    client_pub_bytes = client_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    shared = client_priv.exchange(X25519PublicKey.from_public_bytes(server_pub))
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=PROTOCOL_ID.encode("ascii"),
    ).derive(shared)

    iv = os.urandom(12)
    payload: JsonObject = dict(fields)
    payload["ts"] = time.time() if ts is None else ts
    ct = bytearray(AESGCM(key).encrypt(iv, json.dumps(payload).encode("utf-8"), None))
    if tamper_ct:
        ct[-1] ^= 0xFF

    def _b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

    return {
        "enc": True,
        "key_id": info["key_id"],
        "client_pub": _b64(client_pub_bytes),
        "iv": _b64(iv),
        "ct": _b64(bytes(ct)),
    }


def test_path_safety_confinement_and_filename_guards(tmp_path: Path) -> None:
    root = tmp_path / "dist"
    nested = root / "assets" / "js"
    nested.mkdir(parents=True)
    target = nested / "index.js"
    target.write_text("1", encoding="utf-8")
    cn = root / "下载.jpg"
    cn.write_bytes(b"x")

    for bad in ("../../../config.json", "C:/Windows/win.ini", "/etc/passwd"):
        with pytest.raises(PathEscapeError):
            safe_join(root, bad)
    with pytest.raises(PathEscapeError):
        safe_join(root, "..", "..", "config.json")

    assert safe_join(root, "assets/js/index.js") == target.resolve()
    assert safe_join(root, "下载.jpg") == cn.resolve()
    assert confine_to_root(str(target), root) == target.resolve()
    with pytest.raises(PathEscapeError):
        confine_to_root(str(tmp_path / "outside.txt"), root)

    assert is_safe_filename("avatar.png")
    assert not is_safe_filename("../config.json") and not is_safe_filename("a/b.png")
    assert not is_safe_relpath("assets/../../../data/config.json")


def test_auth_password_roles_and_ecdh_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    import gsuid_core.webconsole.web_api as web_api
    from gsuid_core.webconsole.web_api import (
        session_role,
        require_admin,
        require_auth_header,
        require_admin_header,
    )
    from gsuid_core.webconsole.auth_api import _PASSWORD_PREFIX_BCRYPT, hash_password, verify_password

    new_hash = hash_password("s3cret!")
    assert new_hash.startswith(_PASSWORD_PREFIX_BCRYPT)
    assert verify_password("s3cret!", new_hash) and not verify_password("wrong", new_hash)

    legacy = hash_password("oldpass", salt="aabbccdd")
    assert not legacy.startswith(_PASSWORD_PREFIX_BCRYPT)
    assert verify_password("oldpass", legacy) and not verify_password("nope", legacy)

    admin, user = make_session_record("admin"), make_session_record("user")
    assert session_role(admin) == "admin" and require_admin(admin) is admin
    with pytest.raises(HTTPException) as ei:
        require_admin(user)
    assert ei.value.status_code == 403
    for fn in (require_auth_header, require_admin_header):
        with pytest.raises(HTTPException) as missing:
            fn(None)
        assert missing.value.status_code == 401

    # 有效 Bearer 但非管理员角色：require_auth_header 放行，require_admin_header 拒绝 403
    tokens = {"tok_user": user, "tok_admin": admin}
    monkeypatch.setattr(web_api.session_store, "verify", lambda raw: tokens[raw] if raw in tokens else None)
    assert require_auth_header("Bearer tok_user") is user
    assert require_admin_header("Bearer tok_admin") is admin
    with pytest.raises(HTTPException) as non_admin:
        require_admin_header("Bearer tok_user")
    assert non_admin.value.status_code == 403

    info = auth_keystore.public_info()
    assert info["alg"] == "x25519-aes256gcm" and {"key_id", "alg", "pubkey", "fingerprint"} <= set(info.keys())

    result = maybe_decrypt_auth_body(_frontend_encrypt({"email": "a@b.com", "password": "hunter2"}))
    assert result["email"] == "a@b.com" and result["password"] == "hunter2" and "ts" in result

    for bad_body in (
        {"email": "x", "password": "y"},
        _frontend_encrypt({"email": "x", "password": "y"}, tamper_ct=True),
        _frontend_encrypt({"email": "x", "password": "y"}, ts=time.time() - 300),
    ):
        with pytest.raises(AuthCryptoError):
            maybe_decrypt_auth_body(bad_body)


def test_persona_journal_read_routes_require_admin() -> None:
    from fastapi.testclient import TestClient

    import gsuid_core.webconsole.kanban_api  # noqa: F401
    import gsuid_core.webconsole.persona_api  # noqa: F401
    import gsuid_core.webconsole.plugins_api  # noqa: F401
    import gsuid_core.webconsole.approvals_api  # noqa: F401
    import gsuid_core.webconsole.artifacts_api  # noqa: F401
    import gsuid_core.webconsole.workspace_api  # noqa: F401
    import gsuid_core.webconsole.mcp_config_api  # noqa: F401
    import gsuid_core.webconsole.github_auth_api  # noqa: F401
    import gsuid_core.webconsole.capability_agents_api  # noqa: F401
    from gsuid_core.webconsole.app_app import app
    from gsuid_core.webconsole.web_api import require_auth

    user_session = make_session_record("user")
    app.dependency_overrides[require_auth] = lambda: user_session
    try:
        client = TestClient(app)
        assert client.get("/api/persona/tester/journal").status_code == 403
        assert client.get("/api/persona/tester/journal/archives").status_code == 403
        # GitHub 写端点仅限管理员
        assert client.post("/api/github/device/start").status_code == 403
        assert client.post("/api/github/device/poll").status_code == 403
        assert client.post("/api/github/disconnect").status_code == 403
        assert client.put("/api/github/star/owner/repo-a").status_code == 403
        assert client.delete("/api/github/star/owner/repo-a").status_code == 403
        # 审批中心 / 工作区 / 看板读写 / 产物读写 / 能力代理写 / 插件服务写均仅限管理员
        assert client.get("/api/ai/approvals/list").status_code == 403
        assert client.post("/api/ai/approvals/req_1/resolve", json={"approved": True}).status_code == 403
        assert client.get("/api/ai/kanban/board").status_code == 403
        assert client.get("/api/ai/kanban/tasks/t1").status_code == 403
        assert client.get("/api/ai/capability-agents/kanban-candidates").status_code == 403
        assert client.get("/api/ai/kanban/tasks/t1/workspace/files").status_code == 403
        assert client.get("/api/ai/kanban/tasks/t1/workspace/files/raw", params={"path": "a.txt"}).status_code == 403
        assert (
            client.post("/api/ai/kanban/tasks/t1/workspace/import", files={"upload": ("a.txt", b"x")}).status_code
            == 403
        )
        assert (
            client.post("/api/ai/kanban/tasks/t1/workspace/apply-patch", json={"patch_text": "diff"}).status_code == 403
        )
        assert (
            client.post("/api/ai/kanban/tasks", json={"goal": "g", "subtasks": [{"description": "s"}]}).status_code
            == 403
        )
        assert client.post("/api/ai/kanban/tasks/t1/pause").status_code == 403
        assert client.post("/api/ai/kanban/tasks/t1/resume").status_code == 403
        assert client.post("/api/ai/kanban/tasks/t1/fail", json={"reason": "x"}).status_code == 403
        assert client.delete("/api/ai/kanban/tasks/t1/hard").status_code == 403
        assert client.delete("/api/ai/kanban/tasks", params={"status": "failed"}).status_code == 403
        assert client.post("/api/ai/kanban/subtasks/t1/respawn", json={}).status_code == 403
        assert client.post("/api/ai/kanban/subtasks/t1/approve", json={"approved": True}).status_code == 403
        assert client.patch("/api/ai/kanban/subtasks/t1", json={"goal": "x"}).status_code == 403
        assert client.post("/api/ai/capability-agents/evaluate-mesh", json={"user_goal": "g"}).status_code == 403
        assert (
            client.post(
                "/api/ai/capability-agents",
                json={"node_id": "demo_u", "display_name": "d", "prompt": "p"},
            ).status_code
            == 403
        )
        assert client.patch("/api/ai/capability-agents/demo_u", json={"display_name": "d2"}).status_code == 403
        assert client.delete("/api/ai/capability-agents/demo_u").status_code == 403
        assert client.get("/api/ai/artifacts").status_code == 403
        assert client.get("/api/ai/artifacts/art_1").status_code == 403
        assert client.get("/api/ai/artifacts/art_1/raw").status_code == 403
        assert client.delete("/api/ai/artifacts/art_1").status_code == 403
        assert client.post("/api/ai/artifacts/art_1/extend-ttl").status_code == 403
        assert client.post("/api/plugins/Demo/service", json={}).status_code == 403
        assert client.post("/api/plugins/Demo/service/pm", json={}).status_code == 403
        assert client.post("/api/plugins/Demo/sv/DemoSV", json={}).status_code == 403
        assert client.post("/api/plugins/Demo/sv/DemoSV/pm", json={}).status_code == 403
        assert client.post("/api/plugins/Demo/toggle", json={}).status_code == 403
        assert client.get("/api/ai/mcp-server/status").status_code == 403
    finally:
        del app.dependency_overrides[require_auth]


def test_plugin_prefs_recent_mru_and_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gsuid_core.webconsole.plugin_prefs as plugin_prefs

    prefs_file = tmp_path / "webconsole_plugin_prefs.json"
    monkeypatch.setattr(plugin_prefs, "PLUGIN_PREFS_PATH", prefs_file)
    monkeypatch.setattr(plugin_prefs, "_cache", None)

    assert plugin_prefs.get_plugin_prefs_sync() == {"recent_plugins": [], "last_edited_plugin": ""}

    plugin_prefs.record_recent_plugin_sync("demo_plugin_a", edited=True)
    plugin_prefs.record_recent_plugin_sync("demo_plugin_b", edited=False)
    after_dup = plugin_prefs.record_recent_plugin_sync("DEMO_PLUGIN_A", edited=False)
    assert after_dup["recent_plugins"] == ["DEMO_PLUGIN_A", "demo_plugin_b"]
    assert after_dup["last_edited_plugin"] == "demo_plugin_a"

    monkeypatch.setattr(plugin_prefs, "_cache", None)
    reloaded = plugin_prefs.get_plugin_prefs_sync()
    assert reloaded["recent_plugins"] == ["DEMO_PLUGIN_A", "demo_plugin_b"]
    assert reloaded["last_edited_plugin"] == "demo_plugin_a"


def test_github_repo_and_graphql_contracts() -> None:
    from gsuid_core.webconsole.github_auth_api import (
        MAX_REPOS_PER_REQUEST,
        parse_github_repo,
        normalize_repo_names,
        parse_star_graphql_data,
        build_star_graphql_query,
    )

    repos = normalize_repo_names(
        [
            "  Owner/Repo.git  ",
            "owner/REPO",
            "https://github.com/x/y",
            "owner/re.po-1_2",
            "bad//name",
            "owner/..",
            "owner/.",
            "-bad/repo",
            "bad-/repo",
            "中文/仓库",
            "owner/repo",
            "owner/repo.git",
        ]
    )
    assert repos == ["Owner/Repo", "owner/re.po-1_2"]
    assert len(normalize_repo_names([f"a/{i}" for i in range(200)])) == MAX_REPOS_PER_REQUEST

    for raw_url, expected_repo in (
        ("https://github.com/Owner/Repo-A.git", "Owner/Repo-A"),
        ("git@github.com:Owner/Repo-B.git", "Owner/Repo-B"),
        ("https://www.github.com/Owner/Repo-D", "Owner/Repo-D"),
        ("https://gitee.com/Owner/Repo-C", None),
        ("https://notgithub.com/Owner/Repo", None),
    ):
        assert parse_github_repo(raw_url) == expected_repo, raw_url

    query = build_star_graphql_query(["Genshin-bots/gsuid_core", 'We"ird/Repo'])
    assert 'r0: repository(owner: "Genshin-bots", name: "gsuid_core")' in query
    assert "viewerHasStarred" in query and '\\"' in query

    parsed = parse_star_graphql_data(
        {"r0": {"stargazerCount": 42, "viewerHasStarred": True}, "r1": None},
        ["a/b", "c/d"],
    )
    assert parsed["a/b"] == {"count": 42, "starred": True} and parsed["c/d"] == {"count": None, "starred": None}


def test_github_oauth_encryption_star_cache_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub 授权加密落盘、切号清状态、401 退避、密钥轮换失效与磁盘缓存/429/断网短路。"""
    import httpx2

    import gsuid_core.webconsole.github_auth_api as gh

    auth_file = tmp_path / "nested" / "webconsole_github.json"
    stars_cache_file = tmp_path / "nested" / "webconsole_github_stars.json"
    reg_code = "test-register-code-123"
    fake_now = [1_700_000_000.0]

    monkeypatch.setattr(gh, "GITHUB_AUTH_PATH", auth_file)
    monkeypatch.setattr(gh, "GITHUB_STARS_CACHE_PATH", stars_cache_file)
    monkeypatch.setattr(gh, "_viewer", None)
    monkeypatch.setattr(gh, "_viewer_loaded", False)
    monkeypatch.setattr(gh, "_pending_device", None)
    monkeypatch.setattr(gh, "_star_cache", {})
    monkeypatch.setattr(gh, "_star_cache_loaded", False)
    monkeypatch.setattr(gh.core_config, "get_config", lambda key: reg_code if key == "REGISTER_CODE" else "")
    monkeypatch.setattr(gh.time, "time", lambda: fake_now[0])

    def _seed_pending(device_code: str = "dc") -> None:
        monkeypatch.setattr(
            gh, "_pending_device", {"device_code": device_code, "interval": 5.0, "expires_at": fake_now[0] + 60}
        )

    def _reset_viewer() -> None:
        monkeypatch.setattr(gh, "_viewer", None)
        monkeypatch.setattr(gh, "_viewer_loaded", False)

    admin_session = make_session_record("admin")
    oauth_scope = "public_repo"
    oauth_login = "octocat"
    graphql_status = 200
    rate_limit_all = False
    network_fail_all = False
    rest_calls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "github.com" and request.url.path == "/login/oauth/access_token":
            return httpx2.Response(200, json={"access_token": "gho_secret_token", "scope": oauth_scope})
        if request.url.path == "/user":
            return httpx2.Response(200, json={"login": oauth_login, "avatar_url": "https://example.com/a.png"})
        if request.url.path.startswith("/user/starred/"):
            return httpx2.Response(204)
        if request.url.path == "/graphql":
            if graphql_status == 401:
                return httpx2.Response(401, json={"message": "Bad credentials"})
            return httpx2.Response(200, json={"data": {"r0": {"stargazerCount": 99, "viewerHasStarred": False}}})
        if request.url.path.startswith("/repos/"):
            rest_calls.append(request.url.path)
            if network_fail_all:
                raise httpx2.ConnectError("offline", request=request)
            if request.url.path == "/repos/owner/repo-a" and not rate_limit_all:
                return httpx2.Response(200, json={"stargazers_count": 99})
            return httpx2.Response(429, json={"message": "rate limit"})
        return httpx2.Response(404, json={"message": "Not Found"})

    orig_async_client = httpx2.AsyncClient
    transport = httpx2.MockTransport(_handler)
    monkeypatch.setattr(
        httpx2, "AsyncClient", lambda *, timeout=15: orig_async_client(timeout=timeout, transport=transport)
    )

    async def scenario() -> None:
        nonlocal reg_code, oauth_scope, oauth_login, graphql_status, rate_limit_all, network_fail_all

        reg_code = ""
        _seed_pending()
        assert (await gh.github_device_poll(admin_session))["status"] == 1 and gh._pending_device is None

        reg_code = "test-register-code-123"
        oauth_scope = "read:user"
        _seed_pending()
        limited_poll = await gh.github_device_poll(admin_session)
        assert limited_poll["status"] == 0 and "data" in limited_poll
        poll_data = limited_poll["data"]
        assert "can_star" in poll_data and not poll_data["can_star"]
        assert (await gh.github_star("owner", "repo-a", admin_session))["status"] == 1

        oauth_scope = "public_repo"
        _seed_pending()
        assert (await gh.github_device_poll(admin_session))["status"] == 0 and auth_file.exists()
        assert "gho_secret_token" not in auth_file.read_text(encoding="utf-8")

        _reset_viewer()
        status_res = await gh.github_status(admin_session)
        assert "data" in status_res and status_res["data"] == {
            "connected": True,
            "login": "octocat",
            "avatar_url": "https://example.com/a.png",
            "can_star": True,
        }
        assert (await gh.github_star("owner", "..", admin_session))["status"] == 1

        stars_ok = await gh.github_stars(gh._StarsBody(repos=["owner/repo-a"]), admin_session)
        assert "data" in stars_ok and stars_ok["data"] == {
            "connected": True,
            "stars": {"owner/repo-a": {"count": 99, "starred": False}},
        }
        assert (await gh.github_star("owner", "repo-a", admin_session))["status"] == 0
        assert (await gh.github_star("owner", "repo-a", admin_session))["status"] == 0
        assert await gh.resolve_repo_star_counts(["owner/repo-a"]) == {"owner/repo-a": 100}

        oauth_login = "octocat2"
        _seed_pending("dc2")
        assert (await gh.github_device_poll(admin_session))["status"] == 0
        assert (await gh.github_unstar("owner", "repo-a", admin_session))["status"] == 0
        assert await gh.resolve_repo_star_counts(["owner/repo-a"]) == {"owner/repo-a": 100}
        assert (await gh.github_star("owner", "repo-a", admin_session))["status"] == 0
        assert await gh.resolve_repo_star_counts(["owner/repo-a"]) == {"owner/repo-a": 101}
        assert (await gh.github_unstar("owner", "repo-a", admin_session))["status"] == 0
        assert await gh.resolve_repo_star_counts(["owner/repo-a"]) == {"owner/repo-a": 100}

        graphql_status = 401
        stars_fallback = await gh.github_stars(
            gh._StarsBody(repos=["owner/repo-a", "owner/repo-b", "owner/repo-c"]), admin_session
        )
        assert not auth_file.exists() and len(rest_calls) <= 2
        assert "data" in stars_fallback and stars_fallback["data"] == {
            "connected": False,
            "stars": {
                "owner/repo-a": {"count": 100, "starred": None},
                "owner/repo-b": {"count": None, "starred": None},
                "owner/repo-c": {"count": None, "starred": None},
            },
        }

        _seed_pending()
        await gh.github_device_poll(admin_session)
        reg_code = "rotated-register-code"
        _reset_viewer()
        rotated = await gh.github_status(admin_session)
        assert "data" in rotated and rotated["data"] == {
            "connected": False,
            "login": "",
            "avatar_url": "",
            "can_star": False,
        }

        # 磁盘缓存跨重启复用（0 请求）+ 时钟前移过期遇 429 保留旧值 + 断网批量短路
        assert stars_cache_file.exists()
        monkeypatch.setattr(gh, "_star_cache", {})
        monkeypatch.setattr(gh, "_star_cache_loaded", False)
        calls_before = len(rest_calls)
        assert await gh.resolve_repo_star_counts(["owner/repo-a", "owner/repo-x"]) == {
            "owner/repo-a": 100,
            "owner/repo-x": None,
        }
        assert len(rest_calls) == calls_before + 1

        rate_limit_all = True
        fake_now[0] += 86400.0
        assert await gh.resolve_repo_star_counts(["owner/repo-a"]) == {"owner/repo-a": 100}
        assert len(rest_calls) == calls_before + 2

        network_fail_all = True
        calls_offline = len(rest_calls)
        offline = await gh.resolve_repo_star_counts([f"owner/off-{i}" for i in range(12)])
        assert all(v is None for v in offline.values()) and 0 < len(rest_calls) - calls_offline < 12

    asyncio.run(scenario())


def test_plugin_store_sorting_pagination_and_installed_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """商店列表多页单调排序、停更沉底、无 star 排已知之后、默认种子稳定与已装筛选。"""
    import httpx2
    from starlette.requests import Request as StarletteRequest

    import gsuid_core.webconsole.plugins_api as plugins_api
    import gsuid_core.webconsole.github_auth_api as gh
    from gsuid_core.plugin_registry import LocalPluginRegistry
    from gsuid_core.utils.plugins_update.api import plugins_lib

    monkeypatch.setattr(
        plugins_api,
        "plugin_registry",
        LocalPluginRegistry(
            plugins_path=tmp_path / "plugins",
            buildin_path=tmp_path / "buildin",
            core_path=tmp_path / "core",
            store_cache_path=tmp_path / "store_index.json",
        ),
    )

    store_url = urlparse(plugins_lib)
    synthetic_plugins: dict[str, dict[str, object]] = {
        f"plug_{i:02d}": {"info": f"Plugin {i}", "link": f"https://github.com/owner/plug-{i:02d}"} for i in range(70)
    }
    synthetic_plugins["plug_dep"] = {
        "info": "Deprecated",
        "link": "https://github.com/owner/plug-dep",
        "type": "danger",
        "content": "停止维护",
    }
    synthetic_plugins["plug_none"] = {"info": "Gitee", "link": "https://gitee.com/owner/plug-none"}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == store_url.hostname and request.url.path == store_url.path:
            return httpx2.Response(200, json={"plugins": synthetic_plugins})
        return httpx2.Response(404)

    orig_async_client = httpx2.AsyncClient
    transport = httpx2.MockTransport(_handler)
    monkeypatch.setattr(
        httpx2, "AsyncClient", lambda *, timeout=15: orig_async_client(timeout=timeout, transport=transport)
    )

    star_cache_map: dict[str, gh._StarCacheEntry] = {
        f"owner/plug-{i:02d}": {"count": (i * 17) % 100, "starred": None, "fetched_at": time.time()} for i in range(70)
    }
    star_cache_map["owner/plug-dep"] = {"count": 500, "starred": None, "fetched_at": time.time()}
    monkeypatch.setattr(gh, "_star_cache", star_cache_map)
    monkeypatch.setattr(gh, "_star_cache_loaded", True)

    local_plugins: dict[str, str] = {}

    async def _local_list() -> dict[str, str]:
        return dict(local_plugins)

    monkeypatch.setattr(plugins_api, "get_local_plugins_list", _local_list)
    dummy_req = StarletteRequest({"type": "http", "method": "GET", "path": "/api/plugin-store/list", "headers": []})
    admin_session = make_session_record("admin")

    async def scenario() -> None:
        async def _fetch_page(
            offset: int, sort: str, limit: int = 32, *, tab: str = "all", order_seed: str = "seed"
        ) -> tuple[list[str], str]:
            res = await plugins_api.get_plugin_store_list(
                dummy_req,
                admin_session,
                tab=tab,
                search=None,
                limit=limit,
                offset=offset,
                order_seed=order_seed,
                sort=sort,
            )
            data = res["data"]
            assert isinstance(data, dict) and isinstance(data["plugins"], list)
            return [str(item["id"]) for item in data["plugins"]], str(data["sort"])

        p1, _ = await _fetch_page(0, "stars_desc")
        p2, _ = await _fetch_page(32, "stars_desc")
        p3, _ = await _fetch_page(64, "stars_desc")
        all_desc = p1 + p2 + p3
        assert (len(p1), len(p2), len(p3)) == (32, 32, 8) and all_desc[-2:] == ["plug_none", "plug_dep"]
        counts_by_id = {f"plug_{i:02d}": (i * 17) % 100 for i in range(70)}
        assert [counts_by_id[pid] for pid in all_desc[:-2]] == sorted(counts_by_id.values(), reverse=True)

        all_asc, _ = await _fetch_page(0, "stars_asc", limit=100)
        assert all_asc[-2:] == ["plug_none", "plug_dep"]
        assert [counts_by_id[pid] for pid in all_asc[:-2]] == sorted(counts_by_id.values())

        def_a, _ = await _fetch_page(0, "default", limit=100, order_seed="seed-a")
        assert def_a == (await _fetch_page(0, "default", limit=100, order_seed="seed-a"))[0]
        assert def_a != (await _fetch_page(0, "default", limit=100, order_seed="seed-b"))[0] and def_a[-1] == "plug_dep"
        local_plugins.update({"plug_01": "p1", "plug_dep": "pd"})
        assert (await _fetch_page(0, "default", limit=100, tab="installed", order_seed="seed-a"))[0] == [
            "plug_01",
            "plug_dep",
        ]
        assert (await _fetch_page(0, "bogus"))[1] == "default"

    asyncio.run(scenario())


def test_web_fetch_ssrf_guard_blocks_private_and_redirect_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    """web_fetch SSRF 守卫拒绝内网/回环/元数据地址、私网 DNS 解析以及重定向到内网。"""
    import gsuid_core.ai_core.web_fetch as wf
    import gsuid_core.ai_core.web_fetch.url_safety as url_safety

    for blocked in (
        "http://127.0.0.1:8765/app",
        "http://localhost/api",
        "http://host.docker.internal:8765/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://[::1]:8080/",
        "file:///etc/passwd",
        "http://service.internal/admin",
    ):
        with pytest.raises(ValueError):
            asyncio.run(wf.fetch_webpage_as_markdown(blocked))

    assert url_safety.validate_public_url_syntax("https://example.com/guide") == "https://example.com/guide"

    async def _dns_private(
        _self: asyncio.AbstractEventLoop, host: str, _port: object, **_kw: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        if host == "evil-rebind.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", _dns_private)
    with pytest.raises(ValueError):
        asyncio.run(url_safety.validate_public_url_dns("https://evil-rebind.example/page"))
    assert asyncio.run(url_safety.validate_public_url_dns("https://public-ok.example/page")) == (
        "https://public-ok.example/page"
    )

    class _StubInnerResolver(AbstractResolver):
        async def resolve(
            self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
        ) -> list[ResolveResult]:
            ip = "127.0.0.1" if host == "evil-rebind.example" else "93.184.216.34"
            return [
                {
                    "hostname": host,
                    "host": ip,
                    "port": port,
                    "family": family,
                    "proto": 6,
                    "flags": 0,
                }
            ]

        async def close(self) -> None:
            return None

    async def _check_resolver() -> None:
        resolver = url_safety.PublicOnlyResolver(inner=_StubInnerResolver())
        try:
            with pytest.raises(ValueError):
                await resolver.resolve("evil-rebind.example", 443, socket.AF_INET)
            ok = await resolver.resolve("public-ok.example", 443, socket.AF_INET)
            assert ok and ok[0]["host"] == "93.184.216.34"
        finally:
            await resolver.close()

    asyncio.run(_check_resolver())

    visited_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str]) -> None:
            self.status = status
            self.headers = headers
            self.content_type = "text/html"

        async def __aenter__(self) -> _FakeResp:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    class _FakeSession:
        def __init__(self, **_kw: object) -> None:
            pass

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        def get(self, url: str, **_kw: object) -> _FakeResp:
            visited_urls.append(url)
            return _FakeResp(302, {"Location": "http://127.0.0.1:8765/secret"})

    monkeypatch.setattr(wf.aiohttp, "ClientSession", _FakeSession)
    with pytest.raises(ValueError):
        asyncio.run(wf._fetch_via_local("https://public-ok.example/start"))
    assert visited_urls == ["https://public-ok.example/start"]

    # ── session_chat_api：分页前过滤、WS 连接消歧与服务端复读防 SSRF / 越权 ──
    from fastapi.testclient import TestClient

    import gsuid_core.webconsole.session_chat_api as chat_api
    from gsuid_core.bot import _Bot
    from gsuid_core.gss import gss
    from gsuid_core.models import Event, Message
    from gsuid_core.webconsole.app_app import app
    from gsuid_core.webconsole.web_api import require_auth
    from gsuid_core.message_history.cache import CoreMessageCache
    from gsuid_core.utils.resource_manager import RM

    class _FakeSendBot:
        def __init__(self, _ws: _Bot, _ev: Event) -> None:
            pass

        async def send(self, segments: list[Message], *, wait_recall: bool = False) -> list[str]:
            assert wait_recall is True
            sent_batches.append(segments)
            return ["receipt_1"]

    class _FakeCacheRow:
        def __init__(self, sid: str, row_id: int, segments: list[dict[str, object]]) -> None:
            self.session_id = sid
            self.id = row_id
            self._segments = segments

        def to_chat_message(self) -> dict[str, object]:
            return {"segments": self._segments}

    sent_batches: list[list[Message]] = []
    fake_sessions = {
        "ws_a:onebot:100000001:group:g1": {
            "WS_BOT_ID": "ws_a",
            "bot_id": "onebot",
            "bot_self_id": "100000001",
            "group_id": "g1",
            "user_id": "",
            "history_length": 1,
            "last_access": 300.0,
            "created_at": 300.0,
        },
        "ws_a:onebot:100000001:private:u1": {
            "WS_BOT_ID": "ws_a",
            "bot_id": "onebot",
            "bot_self_id": "100000001",
            "group_id": None,
            "user_id": "u1",
            "history_length": 1,
            "last_access": 200.0,
            "created_at": 200.0,
        },
        "ws_b:onebot:100000001:group:g2": {
            "WS_BOT_ID": "ws_b",
            "bot_id": "onebot",
            "bot_self_id": "100000001",
            "group_id": "g2",
            "user_id": "",
            "history_length": 1,
            "last_access": 100.0,
            "created_at": 100.0,
        },
    }
    cache_rows = {
        ("ws_a:onebot:100000001:group:g1", 10): _FakeCacheRow(
            "ws_a:onebot:100000001:group:g1",
            10,
            [
                {"type": "text", "text": "你好"},
                {"type": "at", "qq": "100000002"},
                {"type": "text", "text": "世界"},
                {"type": "markdown", "content": "**bold**"},
                {"type": "image", "url": "/api/history/resource/img_repeat_ok"},
            ],
        ),
        ("ws_b:onebot:100000001:group:g2", 99): _FakeCacheRow(
            "ws_b:onebot:100000001:group:g2",
            99,
            [{"type": "text", "text": "secret"}],
        ),
        ("ws_a:onebot:100000001:group:g1", 11): _FakeCacheRow(
            "ws_a:onebot:100000001:group:g1",
            11,
            [{"type": "image", "url": "http://127.0.0.1:8765/private.png"}],
        ),
        ("ws_a:onebot:100000001:group:g1", 12): _FakeCacheRow(
            "ws_a:onebot:100000001:group:g1",
            12,
            [{"type": "image", "url": "https://public-ok.example/redir.png"}],
        ),
        ("ws_a:onebot:100000001:group:g1", 13): _FakeCacheRow(
            "ws_a:onebot:100000001:group:g1",
            13,
            [{"type": "image", "url": "", "error": "图片已过期"}],
        ),
    }

    async def _fake_select_by_id(sid: str, row_id: int) -> _FakeCacheRow | None:
        return cache_rows[(sid, row_id)] if (sid, row_id) in cache_rows else None

    class _FakeManager:
        def get_all_sessions_info(self) -> dict[str, dict[str, object]]:
            return fake_sessions

        def get_tail(self, _ev: Event, _n: int) -> list[object]:
            return []

        def get_history(self, _ev: Event) -> list[object]:
            return []

        def merge_session(self, _src: Event, _dst: Event) -> None:
            return None

        def resolve_resource_fallback(self, _rid: str) -> tuple[None, None]:
            return None, None

    import gsuid_core.bot as bot_mod
    import gsuid_core.utils.plugins_config.gs_config as gs_cfg_mod

    class _FakeHttpxResp:
        def __init__(self, status_code: int, headers: dict[str, str], body: bytes = b"") -> None:
            self.status_code = status_code
            self.headers = headers
            self._body = body

        async def __aenter__(self) -> _FakeHttpxResp:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self) -> object:
            yield self._body

    class _FakeHttpxClient:
        def __init__(self, **_kw: object) -> None:
            assert "follow_redirects" in _kw and _kw["follow_redirects"] is False

        async def __aenter__(self) -> _FakeHttpxClient:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        def stream(self, _method: str, _url: str) -> _FakeHttpxResp:
            return _FakeHttpxResp(302, {"location": "http://127.0.0.1:8765/internal.png"})

    class _FakeSendPicCfg:
        def get_config(self, _bot_id: str, _default: str) -> object:
            class _Item:
                data = "base64"

            return _Item()

    orig_active_bot = dict(gss.active_bot)
    fake_ws = _Bot("ws_a")
    fake_ws._supports_recall = False
    monkeypatch.setattr(chat_api, "get_history_manager", lambda: _FakeManager())
    monkeypatch.setattr(chat_api, "cache_enabled", lambda: False)
    monkeypatch.setattr(chat_api, "snapshot", lambda: {"pins": set(), "notes": {}})
    monkeypatch.setattr(chat_api, "_blacklist_ids", lambda: [])
    monkeypatch.setattr(chat_api.httpx2, "AsyncClient", _FakeHttpxClient)
    monkeypatch.setattr(bot_mod, "Bot", _FakeSendBot)
    monkeypatch.setattr(gs_cfg_mod, "send_pic_config", _FakeSendPicCfg())
    monkeypatch.setattr(CoreMessageCache, "select_by_id", _fake_select_by_id)
    monkeypatch.setattr(RM, "peek", lambda rid: b"\x89PNG\r\n\x1a\n" if rid == "img_repeat_ok" else None)
    gss.active_bot["ws_a"] = fake_ws
    admin_session = make_session_record("admin")
    app.dependency_overrides[require_auth] = lambda: admin_session
    try:
        client = TestClient(app)
        page1 = client.get("/api/history/chat/sessions", params={"limit": 1, "bot": "ws_b:100000001"}).json()
        assert page1["status"] == 0 and page1["data"]["total"] == 1
        assert [s["session_id"] for s in page1["data"]["sessions"]] == ["ws_b:onebot:100000001:group:g2"]
        assert page1["data"]["bots"] == [
            {"value": "ws_a:100000001", "label": "100000001 (ws_a)"},
            {"value": "ws_b:100000001", "label": "100000001 (ws_b)"},
        ]
        by_no = client.get(
            "/api/history/chat/sessions", params={"limit": 1, "bot": "100000001", "type": "private"}
        ).json()
        assert by_no["status"] == 0 and by_no["data"]["total"] == 1
        assert [s["session_id"] for s in by_no["data"]["sessions"]] == ["ws_a:onebot:100000001:private:u1"]
        paged = client.get(
            "/api/history/chat/sessions",
            params={"limit": 1, "cursor": "0:999.0:ws_a:onebot:100000001:group:g1"},
        ).json()
        assert paged["status"] == 0 and paged["data"]["bots"] == []
        ids_res = client.get(
            "/api/history/chat/sessions",
            params={"ids": "ws_b:onebot:100000001:group:g2", "bot": "ws_a:100000001"},
        ).json()
        assert ids_res["status"] == 0 and ids_res["data"]["bots"] == [] and len(ids_res["data"]["sessions"]) == 1
        assert client.get("/api/history/chat/sessions", params={"type": "bad"}).json()["status"] == 1

        sid = "ws_a:onebot:100000001:group:g1"
        ok_rep = client.post(f"/api/history/chat/{sid}/repeat", json={"key": "c10"}).json()
        assert ok_rep["status"] == 0 and ok_rep["data"]["segments"] == 3
        assert [(m.type, str(m.data)[:16]) for m in sent_batches[-1]] == [
            ("text", "你好 世界"),
            ("markdown", "**bold**"),
            ("image", "base64://iVBORw0"),
        ]
        assert client.post(f"/api/history/chat/{sid}/repeat", json={"key": "c99"}).json()["status"] == 1
        assert client.post(f"/api/history/chat/{sid}/repeat", json={"key": "c11"}).json()["status"] == 1
        assert client.post(f"/api/history/chat/{sid}/repeat", json={"key": "c12"}).json()["status"] == 1
        assert client.post(f"/api/history/chat/{sid}/repeat", json={"key": "c13"}).json()["status"] == 1
    finally:
        gss.active_bot.clear()
        gss.active_bot.update(orig_active_bot)
        del app.dependency_overrides[require_auth]


def test_workspace_protection_sync_and_plugin_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作区保护与快照同步单一真值源、嵌套插件工具/钩子/节点生命周期及审批门回归契约。"""
    import types

    import gsuid_core.ai_core.approval.center as ac_mod
    import gsuid_core.ai_core.planning.workspace as ws_mod
    from gsuid_core.ai_core.register import (
        _get_plugin_name_from_module,
        _plugin_name_from_source_file,
    )
    from gsuid_core.ai_core.approval.models import action_failed
    from gsuid_core.ai_core.planning.models import AIAgentArtifact

    ws_root = tmp_path / "artifacts" / "root_1" / "task_1" / "workspace"
    ws_root.mkdir(parents=True)
    ceiling = tmp_path / "host_core"
    (ceiling / "data" / "GsCore_BACKUP_PATH").mkdir(parents=True)
    (ceiling / "data" / "ai_core" / "mcp").mkdir(parents=True)
    (ceiling / "gsuid_core" / "plugins" / "DemoSelf").mkdir(parents=True)

    synced_changes: list[list[tuple[Path, int]]] = []

    async def _fake_register_artifacts(
        root_task_id: str,
        task_id: str,
        workspace: Path,
        changes: list[tuple[Path, int]],
        agent_profile: str = "",
        parent_task_id: str | None = None,
    ) -> list[AIAgentArtifact]:
        _ = root_task_id, task_id, workspace, agent_profile, parent_task_id
        synced_changes.append(list(changes))
        return []

    monkeypatch.setattr(ws_mod, "register_workspace_artifacts", _fake_register_artifacts)

    async def _exercise() -> None:
        # 1) 脱敏环境变量隔离 HOME / USERPROFILE / TEMP / TMP / TMPDIR 与 GIT_CONFIG_NOSYSTEM
        iso_home = ws_root.parent / "_isolated_home"
        env_map = ws_mod.default_sanitized_workspace_env(isolated_home=iso_home)
        expected_home = str(iso_home.resolve())
        expected_tmp = str((iso_home / "_tmp").resolve())
        assert env_map["HOME"] == expected_home and env_map["USERPROFILE"] == expected_home
        assert env_map["TEMP"] == expected_tmp and env_map["TMP"] == expected_tmp and env_map["TMPDIR"] == expected_tmp
        assert env_map["GIT_CONFIG_NOSYSTEM"] == "1"

        # 2) 路径语法与宿主敏感保护单一真值源（覆盖 .env.*、DB/WAL/Journal、配置文件、受保护目录与自定义禁写前缀）
        assert ws_mod.validate_raw_path_syntax("data/config.json::$DATA") != ""
        assert ws_mod.validate_raw_path_syntax("a\x00b") != ""
        assert ws_mod.validate_raw_path_syntax("pkg/mod.py") == ""

        for blocked in (
            ceiling / ".env",
            ceiling / ".env.production.local",
            ceiling / "data" / "config.json",
            ceiling / "data" / "webconsole_sessions.json",
            ceiling / "data" / "ai_core" / "qdrant_configs.json",
            ceiling / "data" / "ai_core" / "mcp" / "s.json",
            ceiling / "data" / "GsCore_BACKUP_PATH" / "snap.txt",
            ceiling / "data" / "GsData.db-journal",
            ceiling / ".git" / "config",
        ):
            assert ws_mod.is_protected_host_path(blocked, ceiling=ceiling, for_write=False), f"应拒绝: {blocked}"
        assert not ws_mod.is_protected_host_path(ceiling / ".env.example", ceiling=ceiling, for_write=False)
        assert not ws_mod.is_protected_host_path(
            ceiling / "gsuid_core" / "plugins" / "DemoSelf" / "a.py",
            ceiling=ceiling,
            for_write=False,
            extra_write_blocked_prefixes=(("gsuid_core", "plugins", "demoself"),),
        )
        assert ws_mod.is_protected_host_path(
            ceiling / "gsuid_core" / "plugins" / "DemoSelf" / "a.py",
            ceiling=ceiling,
            for_write=True,
            extra_write_blocked_prefixes=(("gsuid_core", "plugins", "demoself"),),
        )
        # _can_auto_import_file 已接入统一敏感路径守卫
        from gsuid_core.ai_core.planning.runtime import PlanRunContext

        monkeypatch.setattr(ws_mod, "gs_data_path", ceiling / "data")
        monkeypatch.setattr(ws_mod, "core_path", ceiling / "gsuid_core")
        pctx_guard = PlanRunContext(task_id="t1", step_id=None, root_task_id="r1", artifact_workspace=ws_root)
        assert not ws_mod._can_auto_import_file(ceiling / "data" / "gscoder" / "repos.json", pctx_guard)
        assert not ws_mod._can_auto_import_file(ceiling / "data" / "demo" / "app.db-wal", pctx_guard)
        assert ws_mod._can_auto_import_file(ceiling / "data" / "demo" / "chart.png", pctx_guard)

        # 3) 工作区文件同步去重与快照差量过滤（跳过缓存、日志与 WAL 文件）
        synced_mtimes: dict[str, float] = {}
        mod_file = ws_root / "pkg" / "mod.py"
        mod_file.parent.mkdir(parents=True)
        mod_file.write_text("x = 1\n", encoding="utf-8")
        await ws_mod.sync_workspace_file(
            mod_file,
            artifact_root=ws_root,
            root_task_id="root_1",
            task_id="task_1",
            agent_profile="coder_agent",
            synced_mtimes=synced_mtimes,
        )
        assert len(synced_changes) == 1 and synced_changes[0][0][0].name == "mod.py"
        await ws_mod.sync_workspace_file(
            mod_file,
            artifact_root=ws_root,
            root_task_id="root_1",
            task_id="task_1",
            agent_profile="coder_agent",
            synced_mtimes=synced_mtimes,
        )
        assert len(synced_changes) == 1

        before = ws_mod.take_filtered_workspace_snapshot(ws_root, ws_root)
        (ws_root / "generated.json").write_text("{}", encoding="utf-8")
        (ws_root / "cache.db-wal").write_bytes(b"wal")
        (ws_root / ".coder_logs").mkdir(exist_ok=True)
        (ws_root / ".coder_logs" / "a.log").write_text("log", encoding="utf-8")
        diff_res = ws_mod.diff_filtered_workspace_snapshot(ws_root, ws_root, before)
        diff_names = {p.name for p, _, _ in diff_res}
        assert "generated.json" in diff_names
        assert not (diff_names & {"cache.db-wal", "a.log"})

        # 4) 嵌套插件源码路径归属推断（P0-2）、action_failed 识别 ⛔（P0-7）与并发 _TOOL_GRANTS 不串味
        fake_code = types.CodeType(
            0,
            0,
            0,
            0,
            0,
            0,
            b"",
            (),
            (),
            (),
            str(tmp_path / "plugins" / "gsuid_core" / "gsuid_core" / "plugins" / "DemoNested" / "tools.py"),
            "fake_tool",
            "fake_tool",
            1,
            b"",
            b"",
            (),
            (),
        )
        fake_fn = types.FunctionType(fake_code, {})
        assert _plugin_name_from_source_file(fake_fn) == "DemoNested"
        assert _get_plugin_name_from_module("DemoNested.tools", func=fake_fn) == "DemoNested"
        assert _get_plugin_name_from_module("gsuid_core.buildin_plugins.core_command.demo", func=fake_fn) == "core"
        from gsuid_core.ai_core.agent_node.registry import _plugin_name_from_path

        assert (
            _plugin_name_from_path(
                str(tmp_path / "plugins" / "gsuid_core" / "gsuid_core" / "plugins" / "DemoNested" / "node.py")
            )
            == "DemoNested"
        )
        assert action_failed("⛔ 安全中止：TOCTOU 防掉包拦截")

        ac_mod._TOOL_GRANTS.clear()
        ac_mod.grant_tool_call("u1", "coder_shell", "args_a")
        ac_mod.grant_tool_call("u1", "coder_shell", "args_b")
        assert ac_mod.consume_tool_grant("u1", "coder_shell", "args_a")
        assert ac_mod.consume_tool_grant("u1", "coder_shell", "args_b")
        assert not ac_mod.consume_tool_grant("u1", "coder_shell", "args_a")

        # 5) AgentNodeDTO 与 capability_agents_api 往返保留 workspace_writable / allow_task_backfill
        import gsuid_core.ai_core.capability_agents.persistence as cap_persist
        from gsuid_core.ai_core.agent_node import AgentNode
        from gsuid_core.webconsole.capability_agents_api import (
            PatchNodeRequest,
            CreateNodeRequest,
            patch_capability_agent,
            create_capability_agent,
            delete_capability_agent,
        )
        from gsuid_core.ai_core.capability_agents.persistence import _dto_to_node, _node_to_dto

        dto = _node_to_dto(
            AgentNode(
                node_id="custom_writer",
                display_name="自定义写入节点",
                prompt="p",
                shared_tool_names=["demo_shared_tool"],
                workspace_writable=True,
                allow_task_backfill=False,
                wall_clock_budget=600.0,
                tool_fold_chars=0,
                source="user",
            )
        )
        assert "workspace_writable" in dto and dto["workspace_writable"] is True
        assert "allow_task_backfill" in dto and dto["allow_task_backfill"] is False
        assert "wall_clock_budget" in dto and dto["wall_clock_budget"] == 600.0
        assert "tool_fold_chars" in dto and dto["tool_fold_chars"] == 0
        assert "shared_tool_names" in dto and dto["shared_tool_names"] == ["demo_shared_tool"]
        restored = _dto_to_node(dict(dto))
        assert (
            restored is not None
            and restored.workspace_writable is True
            and restored.allow_task_backfill is False
            and restored.wall_clock_budget == 600.0
            and restored.tool_fold_chars == 0
            and restored.shared_tool_names == ["demo_shared_tool"]
        )
        for bad_wb in (721.0, float("inf")):
            bad_dto = dict(dto)
            bad_dto["wall_clock_budget"] = bad_wb
            bad_restored = _dto_to_node(bad_dto)
            assert bad_restored is not None and bad_restored.wall_clock_budget is None

        # MCP 节点覆盖层必须保留 workspace_writable / allow_task_backfill 差量并可落盘回读
        from gsuid_core.ai_core.mcp.node_profile import apply_mcp_overlay, compute_mcp_overlay

        monkeypatch.setattr(cap_persist, "_MCP_OVERLAY_DIR", tmp_path / "cap_agents" / "mcp")
        mcp_base = AgentNode(node_id="mcp_demo", display_name="Demo MCP", prompt="p", source="mcp")
        mcp_ov = compute_mcp_overlay(
            cap_persist.MCPNodeOverlay(),
            mcp_base,
            {
                "workspace_writable": True,
                "allow_task_backfill": False,
                "wall_clock_budget": 600.0,
                "tool_fold_chars": 0,
            },
        )
        cap_persist.save_mcp_overlay("mcp_demo", mcp_ov)
        loaded_ov = cap_persist.load_mcp_overlay("mcp_demo")
        assert "workspace_writable" in loaded_ov and loaded_ov["workspace_writable"] is True
        assert "allow_task_backfill" in loaded_ov and loaded_ov["allow_task_backfill"] is False
        assert "wall_clock_budget" in loaded_ov and loaded_ov["wall_clock_budget"] == 600.0
        assert "tool_fold_chars" in loaded_ov and loaded_ov["tool_fold_chars"] == 0
        merged_mcp = apply_mcp_overlay(
            AgentNode(node_id="mcp_demo", display_name="Demo MCP", prompt="p", source="mcp"),
            loaded_ov,
        )
        assert (
            merged_mcp.workspace_writable is True
            and merged_mcp.allow_task_backfill is False
            and merged_mcp.wall_clock_budget == 600.0
            and merged_mcp.tool_fold_chars == 0
        )

        monkeypatch.setattr(cap_persist, "_PERSIST_DIR", tmp_path / "cap_agents")
        admin_sess = make_session_record("admin")
        created_res = await create_capability_agent(
            CreateNodeRequest.model_validate(
                {
                    "node_id": "tmp_user_patch_node",
                    "display_name": "可写用户节点",
                    "prompt": "p",
                    "workspace_writable": True,
                    "allow_task_backfill": False,
                    "wall_clock_budget": 600.0,
                    "tool_fold_chars": 0,
                }
            ),
            admin_sess,
        )
        assert created_res["status"] == 0
        patched_res = await patch_capability_agent(
            "tmp_user_patch_node",
            PatchNodeRequest(display_name="改名不丢字段"),
            admin_sess,
        )
        assert patched_res["status"] == 0
        assert patched_res["data"]["workspace_writable"] is True
        assert patched_res["data"]["allow_task_backfill"] is False
        assert patched_res["data"]["wall_clock_budget"] == 600.0
        assert patched_res["data"]["tool_fold_chars"] == 0
        cloned_res = await create_capability_agent(
            CreateNodeRequest.model_validate(
                {
                    "node_id": "tmp_user_cloned_node",
                    "display_name": "基于模板复制节点",
                    "prompt": "p2",
                    "base": "tmp_user_patch_node",
                }
            ),
            admin_sess,
        )
        assert cloned_res["status"] == 0
        assert cloned_res["data"]["wall_clock_budget"] == 600.0
        assert cloned_res["data"]["tool_fold_chars"] == 0
        cleared_res = await patch_capability_agent(
            "tmp_user_patch_node",
            PatchNodeRequest.model_validate({"wall_clock_budget": None, "tool_fold_chars": None}),
            admin_sess,
        )
        assert cleared_res["status"] == 0
        assert "wall_clock_budget" not in cleared_res["data"] and "tool_fold_chars" not in cleared_res["data"]
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CreateNodeRequest.model_validate(
                {"node_id": "tmp_bad_wb", "display_name": "超限节点", "prompt": "p", "wall_clock_budget": 721.0}
            )
        assert (await delete_capability_agent("tmp_user_cloned_node", admin_sess))["status"] == 0
        assert (await delete_capability_agent("tmp_user_patch_node", admin_sess))["status"] == 0

        # 6) 插件热重载摘钩匹配 plugins.<Name>.* 与卸载插件 AgentNode 恢复被覆盖内置/用户节点
        from gsuid_core.ai_core.hooks import AgentHookPoint, HookRegistration, drop_hooks_for_module
        from gsuid_core.ai_core.agent_node import (
            get_node,
            register_agent_node,
            unregister_agent_node,
            unregister_nodes_of_plugin,
        )
        from gsuid_core.ai_core.hooks.registry import _REGISTRY as _HOOK_REG
        from gsuid_core.ai_core.agent_node.registry import _NODES as _NODE_REG

        def _dummy_hook(_ctx: object) -> None:
            return None

        _HOOK_REG.setdefault(AgentHookPoint.AFTER_RUN, []).extend(
            [
                HookRegistration(
                    point=AgentHookPoint.AFTER_RUN,
                    func=_dummy_hook,
                    priority=500,
                    order=999999,
                    module="plugins.DemoNested.DemoNested.hooks",
                    kit_id=None,
                    create_by=None,
                    personas=None,
                    include_subagent=False,
                    include_correction=False,
                    include_framework=False,
                    timeout_ms=500,
                ),
                HookRegistration(
                    point=AgentHookPoint.AFTER_RUN,
                    func=_dummy_hook,
                    priority=500,
                    order=999998,
                    module="gsuid_core.ai_core.approval.hooks",
                    kit_id=None,
                    create_by=None,
                    personas=None,
                    include_subagent=False,
                    include_correction=False,
                    include_framework=False,
                    timeout_ms=500,
                ),
            ]
        )
        assert drop_hooks_for_module("DemoNested") == 1
        assert drop_hooks_for_module("approval") == 0
        _HOOK_REG[AgentHookPoint.AFTER_RUN] = [
            h for h in _HOOK_REG[AgentHookPoint.AFTER_RUN] if h.module != "gsuid_core.ai_core.approval.hooks"
        ]

        register_agent_node(
            AgentNode(node_id="tmp_builtin_shadow_test", display_name="内置", prompt="b", source="builtin")
        )
        register_agent_node(
            AgentNode(node_id="tmp_builtin_after_test", display_name="后置内置", prompt="b2", source="builtin")
        )
        register_agent_node(
            AgentNode(
                node_id="tmp_builtin_shadow_test",
                display_name="插件覆盖",
                prompt="p",
                source="plugin",
                plugin="DemoNested",
            )
        )
        assert unregister_nodes_of_plugin("DemoNested") == 1
        restored_builtin = get_node("tmp_builtin_shadow_test")
        assert restored_builtin is not None and restored_builtin.source == "builtin"
        node_keys = list(_NODE_REG.keys())
        assert node_keys.index("tmp_builtin_shadow_test") < node_keys.index("tmp_builtin_after_test")
        unregister_agent_node("tmp_builtin_shadow_test")
        unregister_agent_node("tmp_builtin_after_test")

        register_agent_node(
            AgentNode(node_id="tmp_user_shadow_test", display_name="用户节点", prompt="u", source="user")
        )
        register_agent_node(
            AgentNode(
                node_id="tmp_user_shadow_test",
                display_name="插件覆盖用户",
                prompt="p",
                source="plugin",
                plugin="DemoNested",
            )
        )
        assert unregister_nodes_of_plugin("DemoNested") == 1
        restored_user = get_node("tmp_user_shadow_test")
        assert restored_user is not None and restored_user.source == "user"
        unregister_agent_node("tmp_user_shadow_test")

    asyncio.run(_exercise())


def test_capability_agent_tool_approval_suspend_resume_and_reject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """能力代理工具审批契约：flush 不断链挂起、看板单票续作 + 二次 AFTER_RUN + 清 failure_reason、拒绝与去重落态。"""
    from pydantic_ai.models.test import TestModel

    import gsuid_core.ai_core.gs_agent as gs_agent_mod
    import gsuid_core.ai_core.session_logger as slog_mod
    import gsuid_core.ai_core.approval.center as ac_mod
    import gsuid_core.ai_core.planning.kanban as kanban_mod
    import gsuid_core.ai_core.planning.workspace as ws_mod
    import gsuid_core.utils.database.base_models as base_models
    import gsuid_core.ai_core.planning.kanban_executor as kexec_mod
    from tests._support import isolated_sqlite_db
    from gsuid_core.models import Event
    from gsuid_core.ai_core import approval as approval_center
    from gsuid_core.ai_core.hooks import (
        AgentHookPoint,
        AgentHookContext,
        on_agent_hook,
        drop_hooks_for_kit,
    )
    from gsuid_core.ai_core.agent_node import AgentNode, register_agent_node, unregister_agent_node
    from gsuid_core.webconsole.kanban_api import (
        SubtaskApproveRequest,
        SubtaskRespawnRequest,
        approve_kanban_subtask,
        respawn_kanban_subtask,
    )
    from gsuid_core.ai_core.approval.models import (
        AIApprovalRequest,
        bind_caller_session,
        reset_caller_session,
        text_is_approval_halt,
    )
    from gsuid_core.ai_core.planning.kanban import create_kanban_tree
    from gsuid_core.ai_core.planning.models import AIAgentTask
    from gsuid_core.ai_core.planning.runtime import (
        PlanRunContext,
        get_plan_context,
        bind_plan_context,
        reset_plan_context,
    )
    from gsuid_core.ai_core.session_registry import get_ai_session_registry
    from gsuid_core.ai_core.capability_agents.runner import (
        CAPABILITY_AGENT_ERROR_PREFIX,
        run_capability_agent,
    )

    sub_logs = tmp_path / "session_logs" / "subagents"
    main_logs = tmp_path / "session_logs"
    sub_logs.mkdir(parents=True)
    monkeypatch.setattr(slog_mod, "AI_SESSION_LOGS_PATH", main_logs)
    monkeypatch.setattr(slog_mod, "AI_SUBAGENT_LOGS_PATH", sub_logs)
    monkeypatch.setattr(ws_mod, "ARTIFACT_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(gs_agent_mod, "get_model_for_task", lambda _lvl, _kind=None: TestModel())

    async def _noop_delivery(**_kw: object) -> None:
        return None

    monkeypatch.setattr(kexec_mod, "_finish_capability_delivery", _noop_delivery)

    executed_bodies: list[str] = []
    after_run_events: list[tuple[str, str, str, str, str]] = []
    kit_id = "test.cap_approval_lifecycle"

    @on_agent_hook(
        AgentHookPoint.AFTER_RUN,
        create_by=("CapabilityAgent",),
        include_subagent=True,
        kit_id=kit_id,
    )
    async def _observe_after_run(hctx: AgentHookContext) -> None:
        pctx = get_plan_context()
        tid = pctx.task_id if pctx is not None else ""
        t_row = await AIAgentTask.get_by_id(tid) if tid else None
        t_status = t_row.status if t_row is not None else "none"
        after_run_events.append((hctx.session_id, tid, t_status, hctx.result_text or "", hctx.query or ""))

    async def _fake_agent_run(
        self: gs_agent_mod.GsCoreAIAgent,
        user_message: object,
        ev: Event | None = None,
        is_framework_injection: bool = False,
        **_kw: object,
    ) -> str:
        tok = bind_caller_session(self.session_id)
        try:
            if self._session_logger is not None:
                if is_framework_injection:
                    self._session_logger.log_system_injection(str(user_message))
                else:
                    self._session_logger.log_user_input(str(user_message))
            if is_framework_injection:
                if "CHAIN_SECOND_GATE" in str(user_message) and "第二道审批已生效" not in str(user_message):

                    async def _second_action() -> str:
                        executed_bodies.append(f"{self.session_id}:step2")
                        return "✅ 第二道审批已生效"

                    halt2 = await approval_center.tool_call_gate(
                        ev,
                        "demo_second_tool",
                        "master",
                        "CHAIN_SECOND_GATE_STEP2",
                        _second_action,
                        title="申请第二道链式审批",
                        effect="写入第二阶段配置",
                    )
                    return halt2 or "第二阶段无需审批"
                return "审批动作已生效，子任务执行完毕。"
            if "检查禁止回填" in str(user_message):
                return "无需审批直接完成"
            dedupe = "shared:gate:demo" if "SHARED_DEDUPE" in str(user_message) else ""

            async def _frozen_action() -> str:
                executed_bodies.append(self.session_id)
                return "✅ 已单次安装示例模块"

            halt = await approval_center.tool_call_gate(
                ev,
                "demo_install_tool",
                "master",
                str(user_message)[:80],
                _frozen_action,
                title="申请单次安装示例模块",
                effect="写入示例插件目录",
                dedupe_key=dedupe,
            )
            return halt or "无需审批直接完成"
        finally:
            reset_caller_session(tok)

    monkeypatch.setattr(gs_agent_mod.GsCoreAIAgent, "run", _fake_agent_run)

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch) as (_engine, maker):
            monkeypatch.setattr(base_models, "_db_initialized", True)
            monkeypatch.setattr(kanban_mod, "async_maker", maker)
            approval_center.register_builtin_categories()
            register_agent_node(
                AgentNode(
                    node_id="test_gate_coder",
                    display_name="测试审批编码节点",
                    prompt="测试节点",
                    workspace_writable=True,
                    source="plugin",
                    plugin="TestGatePlugin",
                )
            )
            ev = Event(
                bot_id="console",
                bot_self_id="100000000",
                msg_id="m_gate_1",
                user_type="direct",
                group_id=None,
                user_id="100000001",
                user_pm=0,
            )
            try:
                root, children = await create_kanban_tree(
                    goal="测试工具审批挂起与续作",
                    owner_user_id="100000001",
                    scope_key="user:100000001",
                    bot_id="console",
                    persona_name=None,
                    subtasks=[
                        {"description": "待批准子任务", "agent_profile": "test_gate_coder"},
                        {"description": "待拒绝子任务", "agent_profile": "test_gate_coder"},
                        {"description": "撞去重子任务", "agent_profile": "test_gate_coder"},
                    ],
                )
                child_ok, child_rej, child_dup = children
                for ch in children:
                    await AIAgentTask.update_data_by_data(select_data={"id": ch.id}, update_data={"status": "running"})

                # 0) 缺失事件上下文时 master 审批门必须 fail-closed 拒放行
                missing_ev_halt = await approval_center.tool_call_gate(
                    None,
                    "demo_install_tool",
                    "master",
                    "no-ev",
                )
                assert missing_ev_halt is not None and "缺少会话身份上下文" in missing_ev_halt

                # ── 1) 挂起 → flush 不断链 → 看板批准端点复用原 tool_call 票 → 续作完成 + 二次 AFTER_RUN ──
                ws_ok = ws_mod.ensure_workspace(root.id, child_ok.id, agent_profile="test_gate_coder")
                ctx_ok = PlanRunContext(
                    task_id=child_ok.id,
                    root_task_id=root.id,
                    artifact_workspace=ws_ok,
                    allowed_write_roots=[ws_ok],
                    agent_profile="test_gate_coder",
                )
                suffix_ok = f"kanban_{root.id}_{child_ok.id}"
                sid_ok = f"capagent_test_gate_coder_{suffix_ok}"
                tok_ok = bind_plan_context(ctx_ok)
                try:
                    out_halt = await run_capability_agent(
                        "test_gate_coder",
                        "安装示例模块 A",
                        ev,
                        session_id_suffix=suffix_ok,
                    )
                finally:
                    reset_plan_context(tok_ok)

                assert text_is_approval_halt(out_halt)
                held_ok = await AIAgentTask.get_by_id(child_ok.id)
                assert held_ok is not None and held_ok.status == "waiting_approval"
                assert held_ok.failure_reason == "申请单次安装示例模块"

                # 会话保持在注册表且日志已 flush 落盘、未写入 session_ended
                kept_agent = get_ai_session_registry().get_ai_session(sid_ok)
                assert kept_agent is not None and kept_agent._session_logger is not None
                log_file_ok = kept_agent._session_logger._file_path
                assert log_file_ok.is_file()
                flushed_json = json.loads(log_file_ok.read_text(encoding="utf-8"))
                assert flushed_json["ended_at"] is None
                assert after_run_events[-1][:3] == (sid_ok, child_ok.id, "waiting_approval")
                from gsuid_core.ai_core.planning.models import AIAgentTaskLog

                ok_logs = await AIAgentTaskLog.get_for_task(child_ok.id)
                assert any(lg.event_type == "approval" for lg in ok_logs)

                admin_session = make_session_record("admin")
                # 看板批准端点直接命中关联的 tool_call 票据，后台异步执行并立即返回
                resp_ok = await approve_kanban_subtask(
                    child_ok.id,
                    SubtaskApproveRequest(approved=True, note="同意安装"),
                    _=admin_session,
                )
                assert resp_ok["status"] == 0
                assert ac_mod._BG_RESOLVE_TASKS
                await asyncio.gather(*list(ac_mod._BG_RESOLVE_TASKS))
                assert await AIApprovalRequest.list_pending(category="kanban_subtask", ref_key=child_ok.id) == []
                assert executed_bodies == [sid_ok]

                done_ok = await AIAgentTask.get_by_id(child_ok.id)
                assert done_ok is not None and done_ok.status == "completed"
                assert done_ok.failure_reason is None
                assert after_run_events[-1][:3] == (sid_ok, child_ok.id, "completed")
                assert after_run_events[-1][4] == "待批准子任务"
                assert not get_ai_session_registry().has_ai_session(sid_ok)
                closed_json = json.loads(log_file_ok.read_text(encoding="utf-8"))
                assert closed_json["ended_at"] is not None

                # ── 1b) 链式审批重挂起：续作再次撞审批墙时仍必须 flush 日志并触发 AFTER_RUN ──
                _, chain_children = await create_kanban_tree(
                    goal="测试链式审批重挂起",
                    owner_user_id="100000001",
                    scope_key="user:100000001",
                    bot_id="console",
                    persona_name=None,
                    subtasks=[{"description": "CHAIN_SECOND_GATE 链式子任务", "agent_profile": "test_gate_coder"}],
                )
                child_chain = chain_children[0]
                await AIAgentTask.update_data_by_data(
                    select_data={"id": child_chain.id},
                    update_data={"status": "running"},
                )
                ws_chain = ws_mod.ensure_workspace(
                    child_chain.root_task_id or child_chain.id, child_chain.id, agent_profile="test_gate_coder"
                )
                ctx_chain = PlanRunContext(
                    task_id=child_chain.id,
                    root_task_id=child_chain.root_task_id or child_chain.id,
                    artifact_workspace=ws_chain,
                    allowed_write_roots=[ws_chain],
                    agent_profile="test_gate_coder",
                )
                suffix_chain = f"kanban_{child_chain.root_task_id or child_chain.id}_{child_chain.id}"
                sid_chain = f"capagent_test_gate_coder_{suffix_chain}"
                tok_chain = bind_plan_context(ctx_chain)
                try:
                    out_chain_1 = await run_capability_agent(
                        "test_gate_coder",
                        "CHAIN_SECOND_GATE 阶段一",
                        ev,
                        session_id_suffix=suffix_chain,
                    )
                finally:
                    reset_plan_context(tok_chain)
                assert text_is_approval_halt(out_chain_1)
                chain_agent = get_ai_session_registry().get_ai_session(sid_chain)
                assert chain_agent is not None and chain_agent._session_logger is not None
                chain_log_path = chain_agent._session_logger._file_path
                events_before_rehalt = len(after_run_events)

                resp_chain_1 = await approve_kanban_subtask(
                    child_chain.id,
                    SubtaskApproveRequest(approved=True, note="放行第一道"),
                    _=admin_session,
                )
                assert resp_chain_1["status"] == 0
                await asyncio.gather(*list(ac_mod._BG_RESOLVE_TASKS))

                reheld_chain = await AIAgentTask.get_by_id(child_chain.id)
                assert reheld_chain is not None and reheld_chain.status == "waiting_approval"
                assert get_ai_session_registry().has_ai_session(sid_chain)
                assert len(after_run_events) == events_before_rehalt + 1
                assert after_run_events[-1][:3] == (sid_chain, child_chain.id, "waiting_approval")
                rehalt_log = json.loads(chain_log_path.read_text(encoding="utf-8"))
                assert rehalt_log["ended_at"] is None
                assert any(
                    isinstance(e, dict) and "type" in e and e["type"] == "system_injection"
                    for e in rehalt_log["entries"]
                )

                resp_chain_2 = await approve_kanban_subtask(
                    child_chain.id,
                    SubtaskApproveRequest(approved=True, note="放行第二道"),
                    _=admin_session,
                )
                assert resp_chain_2["status"] == 0
                await asyncio.gather(*list(ac_mod._BG_RESOLVE_TASKS))
                done_chain = await AIAgentTask.get_by_id(child_chain.id)
                assert done_chain is not None and done_chain.status == "completed"
                assert not get_ai_session_registry().has_ai_session(sid_chain)
                assert after_run_events[-1][:3] == (sid_chain, child_chain.id, "completed")

                # ── 2) 同任务去重复用 + 兄弟子任务隔离独立票据 + 拒绝带错误前缀回传 AFTER_RUN ──
                ws_rej = ws_mod.ensure_workspace(root.id, child_rej.id, agent_profile="test_gate_coder")
                ctx_rej = PlanRunContext(
                    task_id=child_rej.id,
                    root_task_id=root.id,
                    artifact_workspace=ws_rej,
                    allowed_write_roots=[ws_rej],
                    agent_profile="test_gate_coder",
                )
                suffix_rej = f"kanban_{root.id}_{child_rej.id}"
                sid_rej = f"capagent_test_gate_coder_{suffix_rej}"
                tok_rej = bind_plan_context(ctx_rej)
                try:
                    out_rej_halt = await run_capability_agent(
                        "test_gate_coder",
                        "SHARED_DEDUPE 危险操作",
                        ev,
                        session_id_suffix=suffix_rej,
                    )
                    # 同一子任务重复触发同 dedupe_key 复用原票据
                    same_task_dup = await approval_center.tool_call_gate(
                        ev,
                        "demo_install_tool",
                        "master",
                        "same-task-dup",
                        dedupe_key="shared:gate:demo",
                    )
                finally:
                    reset_plan_context(tok_rej)
                assert text_is_approval_halt(out_rej_halt)
                rej_tickets = await AIApprovalRequest.list_pending_for_task(child_rej.id)
                assert len(rej_tickets) == 1
                from gsuid_core.ai_core.approval.models import halt_line

                assert same_task_dup == halt_line(rej_tickets[0].short_id, delivered=False, reused=True)
                assert get_ai_session_registry().has_ai_session(sid_rej)

                # 兄弟子任务使用相同显式 dedupe_key 时应自动按 task_id 隔离建独立票据，不被前票孤立卡死
                ws_dup = ws_mod.ensure_workspace(root.id, child_dup.id, agent_profile="test_gate_coder")
                ctx_dup = PlanRunContext(
                    task_id=child_dup.id,
                    root_task_id=root.id,
                    artifact_workspace=ws_dup,
                    allowed_write_roots=[ws_dup],
                    agent_profile="test_gate_coder",
                )
                tok_dup = bind_plan_context(ctx_dup)
                try:
                    dup_halt = await approval_center.tool_call_gate(
                        ev,
                        "demo_install_tool",
                        "master",
                        "dup",
                        dedupe_key="shared:gate:demo",
                    )
                finally:
                    reset_plan_context(tok_dup)
                assert dup_halt is not None and text_is_approval_halt(dup_halt)
                held_dup = await AIAgentTask.get_by_id(child_dup.id)
                assert held_dup is not None and held_dup.status == "waiting_approval"
                dup_tickets = await AIApprovalRequest.list_pending_for_task(child_dup.id)
                assert len(dup_tickets) == 1

                # 拒绝 child_rej → 转为 failed、AFTER_RUN 收到错误前缀，且向父会话回灌失败收据
                import gsuid_core.ai_core.approval.delivery as _deliv_spy_mod

                closed_deliveries: list[tuple[str, str]] = []
                _orig_notify_closed = _deliv_spy_mod.notify_capability_approval_closed

                async def _spy_notify_closed(
                    row_arg: AIApprovalRequest,
                    task_arg: AIAgentTask,
                    reason_arg: str,
                ) -> None:
                    closed_deliveries.append((task_arg.id, reason_arg))

                monkeypatch.setattr(_deliv_spy_mod, "notify_capability_approval_closed", _spy_notify_closed)
                resp_rej = await approve_kanban_subtask(
                    child_rej.id,
                    SubtaskApproveRequest(approved=False, note="拒绝该操作"),
                    _=admin_session,
                )
                monkeypatch.setattr(_deliv_spy_mod, "notify_capability_approval_closed", _orig_notify_closed)
                assert resp_rej["status"] == 0
                assert closed_deliveries == [(child_rej.id, "拒绝该操作")]
                failed_rej = await AIAgentTask.get_by_id(child_rej.id)
                assert failed_rej is not None and failed_rej.status == "failed"
                assert failed_rej.failure_reason is not None and "拒绝该操作" in failed_rej.failure_reason
                assert not get_ai_session_registry().has_ai_session(sid_rej)
                assert after_run_events[-1][:3] == (sid_rej, child_rej.id, "failed")
                assert after_run_events[-1][3].startswith(CAPABILITY_AGENT_ERROR_PREFIX)
                assert after_run_events[-1][4] == "待拒绝子任务"
                assert len(await AIApprovalRequest.list_pending_for_task(child_dup.id)) == 1
                # 同任务若存在多张挂起票，看板拒绝应一并清理，不留僵尸票
                tok_dup2 = bind_plan_context(ctx_dup)
                try:
                    dup_halt2 = await approval_center.tool_call_gate(
                        ev,
                        "demo_install_tool",
                        "master",
                        "dup-second",
                        dedupe_key="shared:gate:demo:extra",
                    )
                finally:
                    reset_plan_context(tok_dup2)
                assert dup_halt2 is not None and len(await AIApprovalRequest.list_pending_for_task(child_dup.id)) == 2
                resp_dup_rej = await approve_kanban_subtask(
                    child_dup.id,
                    SubtaskApproveRequest(approved=False, note="独立拒绝兄弟票"),
                    _=admin_session,
                )
                assert resp_dup_rej["status"] == 0
                assert await AIApprovalRequest.list_pending_for_task(child_dup.id) == []
                failed_dup = await AIAgentTask.get_by_id(child_dup.id)
                assert failed_dup is not None and failed_dup.status == "failed"

                # 已终结任务（failed/cancelled）触发 hold_kanban_task_waiting 绝不复活回 waiting_approval
                await ac_mod.hold_kanban_task_waiting(child_dup.id, root.id, pending_note="迟到的挂起")
                still_failed = await AIAgentTask.get_by_id(child_dup.id)
                assert still_failed is not None and still_failed.status == "failed"

                # ── 3) adhoc 能力代理挂起后，_bind_task 能按冻结的 adhoc_* 重建原沙箱 PlanRunContext ──
                import gsuid_core.ai_core.approval.delivery as delivery_mod

                adhoc_ws = ws_mod.ensure_workspace("adhoc_sess_1", "adhoc_coder_1", agent_profile="test_gate_coder")
                adhoc_ctx = PlanRunContext(
                    task_id="adhoc_coder_1",
                    root_task_id="adhoc_sess_1",
                    artifact_workspace=adhoc_ws,
                    allowed_write_roots=[adhoc_ws],
                    agent_profile="test_gate_coder",
                )
                tok_adhoc = bind_plan_context(adhoc_ctx)
                try:
                    adhoc_halt = await approval_center.tool_call_gate(
                        ev,
                        "demo_install_tool",
                        "master",
                        "adhoc-op",
                        dedupe_key="adhoc:gate:ws",
                    )
                finally:
                    reset_plan_context(tok_adhoc)
                assert adhoc_halt is not None and text_is_approval_halt(adhoc_halt)
                adhoc_row = await AIApprovalRequest.get_pending_by_dedupe("adhoc:gate:ws:adhoc_coder_1")
                assert adhoc_row is not None
                adhoc_payload = json.loads(adhoc_row.payload_json)
                assert "task_id" not in adhoc_payload
                assert adhoc_payload["adhoc_task_id"] == "adhoc_coder_1"
                assert adhoc_payload["adhoc_root_task_id"] == "adhoc_sess_1"
                # 并发第二个 adhoc 会话撞同 dedupe_key 时应隔离建独立票，避免会话泄漏
                adhoc_ctx2 = PlanRunContext(
                    task_id="adhoc_coder_2",
                    root_task_id="adhoc_sess_2",
                    artifact_workspace=adhoc_ws,
                    allowed_write_roots=[adhoc_ws],
                    agent_profile="test_gate_coder",
                )
                tok_adhoc2 = bind_plan_context(adhoc_ctx2)
                try:
                    adhoc_halt2 = await approval_center.tool_call_gate(
                        ev,
                        "demo_install_tool",
                        "master",
                        "adhoc-op-2",
                        dedupe_key="adhoc:gate:ws",
                    )
                finally:
                    reset_plan_context(tok_adhoc2)
                assert adhoc_halt2 is not None and text_is_approval_halt(adhoc_halt2)
                adhoc_row2 = await AIApprovalRequest.get_pending_by_dedupe("adhoc:gate:ws:adhoc_coder_2")
                assert adhoc_row2 is not None and adhoc_row2.request_id != adhoc_row.request_id
                rebound_tok = await delivery_mod._bind_task(adhoc_row)
                assert rebound_tok is not None
                try:
                    rebound_ctx = get_plan_context()
                    assert rebound_ctx is not None
                    assert rebound_ctx.task_id == "adhoc_coder_1"
                    assert rebound_ctx.artifact_workspace == adhoc_ws
                finally:
                    reset_plan_context(rebound_tok)

                # ── 4) 重启后审批放行文案切换、同会话并发拒票透传、缺 agent_profile 回查与统一挂起刷新根状态 ──
                await AIApprovalRequest.add(
                    request_id="req_sib_rej",
                    short_id="SR01",
                    category="tool_call",
                    title="被拒并发动作",
                    audience="master",
                    origin_session_id="capagent_sib_session",
                    operator_user_id="100000001",
                    status="rejected",
                    resolved_note="高危动作拒批",
                    created_at=100,
                    resolved_at=120,
                )
                sib_ok_row = AIApprovalRequest(
                    request_id="req_sib_ok",
                    short_id="SO02",
                    category="tool_call",
                    title="批准动作",
                    audience="master",
                    origin_session_id="capagent_sib_session",
                    operator_user_id="100000001",
                    created_at=100,
                )
                sib_card = await delivery_mod._card(sib_ok_row, "已执行。")
                assert "同会话已拒/超时（请勿重试）" in sib_card and "#SR01" in sib_card

                restart_card = await delivery_mod._card(
                    adhoc_row,
                    f"已批准 #{adhoc_row.short_id}。{ac_mod.RESTART_RECALL_HINT}",
                )
                assert "已批准（待重新执行）" in restart_card
                assert "重新调用刚批准的工具" in restart_card
                assert "不要重做刚批准的那一步" not in restart_card

                no_profile_row = AIApprovalRequest(
                    request_id="req_no_prof",
                    short_id="NP01",
                    category="kanban_subtask",
                    title="补票测试",
                    audience="master",
                    ref_key=child_ok.id,
                    operator_user_id="100000001",
                    origin_session_id=sid_ok,
                    payload_json=json.dumps({"task_id": child_ok.id, "root_task_id": root.id}),
                )
                assert await delivery_mod._resolve_agent_profile(no_profile_row) == "test_gate_coder"

                root_p, children_p = await create_kanban_tree(
                    goal="测试重派主人门与暂停刷新根状态",
                    owner_user_id="100000099",
                    scope_key="user:100000099",
                    bot_id="console",
                    persona_name=None,
                    subtasks=[{"description": "普通用户子任务", "agent_profile": "test_gate_coder"}],
                )
                child_p = children_p[0]
                await AIAgentTask.update_data_by_data(select_data={"id": root_p.id}, update_data={"status": "running"})
                await AIAgentTask.update_data_by_data(select_data={"id": child_p.id}, update_data={"status": "running"})
                await ac_mod.hold_kanban_task_waiting(child_p.id, root_p.id)
                refreshed_root = await AIAgentTask.get_by_id(root_p.id)
                assert refreshed_root is not None and refreshed_root.status == "waiting_approval"

                register_agent_node(
                    AgentNode(
                        node_id="test_master_only_node",
                        display_name="主人专用测试节点",
                        prompt="m",
                        master_only=True,
                        allow_task_backfill=False,
                        source="plugin",
                        plugin="TestGatePlugin",
                    )
                )
                respawn_denied = await respawn_kanban_subtask(
                    child_p.id,
                    SubtaskRespawnRequest(new_agent_profile="test_master_only_node"),
                    _=admin_session,
                )
                assert respawn_denied["status"] == 1 and "仅主人可触发" in respawn_denied["msg"]

                # allow_task_backfill=False 时 run_capability_agent 跳过 search_tools 向量回填
                import gsuid_core.ai_core.rag.tools as rag_tools_mod

                search_called = False

                async def _fail_if_backfill(**_kw: object) -> list[object]:
                    nonlocal search_called
                    search_called = True
                    return []

                monkeypatch.setattr(rag_tools_mod, "search_tools", _fail_if_backfill)
                await run_capability_agent("test_master_only_node", "检查禁止回填", ev)
                assert not search_called

                # ── 5) 私聊确认码先发回执再后台续作 + 续作取消不留僵尸 running + 底层错误统一收口 ──
                from gsuid_core.ai_core.approval.models import action_failed
                from gsuid_core.ai_core.capability_agents.runner import (
                    is_capability_error_text,
                    normalize_capability_error,
                )

                assert action_failed("执行出错: Connection error.")
                assert is_capability_error_text("执行出错: Connection error.")
                assert normalize_capability_error("执行出错: Connection error.").startswith(
                    CAPABILITY_AGENT_ERROR_PREFIX
                )

                root_c, children_c = await create_kanban_tree(
                    goal="测试确认码异步回执与取消收尾",
                    owner_user_id="100000001",
                    scope_key="user:100000001",
                    bot_id="console",
                    persona_name=None,
                    subtasks=[{"description": "慢速续作子任务", "agent_profile": "test_gate_coder"}],
                )
                child_c = children_c[0]
                await AIAgentTask.update_data_by_data(select_data={"id": child_c.id}, update_data={"status": "running"})
                ws_c = ws_mod.ensure_workspace(root_c.id, child_c.id, agent_profile="test_gate_coder")
                ctx_c = PlanRunContext(
                    task_id=child_c.id,
                    root_task_id=root_c.id,
                    artifact_workspace=ws_c,
                    allowed_write_roots=[ws_c],
                    agent_profile="test_gate_coder",
                )
                suffix_c = f"kanban_{root_c.id}_{child_c.id}"
                sid_c = f"capagent_test_gate_coder_{suffix_c}"
                dm_acks: list[str] = []
                dm_codes: list[str] = []

                async def _capture_confirm_dm(_row: AIApprovalRequest, code: str) -> bool:
                    dm_codes.append(code)
                    return True

                async def _capture_ack_direct(_bid: str, _bsid: str, _uid: str, _ws: str, text: str) -> None:
                    dm_acks.append(text)

                monkeypatch.setattr(delivery_mod, "send_confirm_dm", _capture_confirm_dm)
                monkeypatch.setattr(delivery_mod, "ack_direct", _capture_ack_direct)
                monkeypatch.setattr(ac_mod, "is_master", lambda uid: uid == "100000001")
                import gsuid_core.ai_core.configs.ai_config as ai_cfg_mod

                class _FakeCfgItem:
                    data: bool = True

                orig_get_config = ai_cfg_mod.ai_config.get_config
                monkeypatch.setattr(
                    ai_cfg_mod.ai_config,
                    "get_config",
                    lambda k: _FakeCfgItem() if k == "enable" else orig_get_config(k),
                )

                resume_started = asyncio.Event()
                resume_block = asyncio.Event()

                async def _slow_cancel_run(
                    self: gs_agent_mod.GsCoreAIAgent,
                    user_message: object,
                    ev: Event | None = None,
                    is_framework_injection: bool = False,
                    **_kw: object,
                ) -> str:
                    if is_framework_injection:
                        resume_started.set()
                        await resume_block.wait()
                        return "unreachable"
                    return await _fake_agent_run(self, user_message, ev=ev, is_framework_injection=False)

                monkeypatch.setattr(gs_agent_mod.GsCoreAIAgent, "run", _slow_cancel_run)
                tok_c = bind_plan_context(ctx_c)
                try:
                    await run_capability_agent("test_gate_coder", "触发慢续作", ev, session_id_suffix=suffix_c)
                finally:
                    reset_plan_context(tok_c)
                assert len(dm_codes) == 1
                dm_ev = Event(
                    bot_id="console",
                    bot_self_id="100000000",
                    msg_id="m_dm_confirm",
                    user_type="direct",
                    group_id=None,
                    user_id="100000001",
                    user_pm=0,
                    raw_text=dm_codes[0],
                )
                matched = await ac_mod.match_confirm_message(dm_ev)
                assert matched is True
                assert len(dm_acks) == 1 and dm_acks[0].startswith("已确认 #")
                assert not resume_started.is_set()
                await asyncio.wait_for(resume_started.wait(), timeout=2.0)
                import gsuid_core.ai_core.planning.kanban_executor as kexec_mod

                assert child_c.id in kexec_mod._rt.running_node_tasks
                assert kexec_mod.cancel_running_node(child_c.id) is True
                await asyncio.gather(*list(ac_mod._BG_RESOLVE_TASKS), return_exceptions=True)
                assert child_c.id not in kexec_mod._rt.running_node_tasks
                cancelled_task = await AIAgentTask.get_by_id(child_c.id)
                assert cancelled_task is not None and cancelled_task.status == "failed"
                assert after_run_events[-1][:3] == (sid_c, child_c.id, "failed")
                assert after_run_events[-1][3].startswith(CAPABILITY_AGENT_ERROR_PREFIX)

                # ── 6) 群聊主会话审批续作：沉默不开窗，发出可见回复后为操作者打开免唤醒续聊窗 ──
                from gsuid_core.ai_core.followup_window import _states as fw_states, in_followup_window

                main_sid = "ws_test:console:100000000:group:group_1"
                main_uid = "100000001"
                main_agent = object.__new__(gs_agent_mod.GsCoreAIAgent)
                main_agent.session_id = main_sid
                main_agent._run_sent_texts = set()
                main_agent._last_attempt_image_sent = False
                emit_visible = False

                async def _main_resume_run(
                    self: gs_agent_mod.GsCoreAIAgent,
                    user_message: object,
                    **_kw: object,
                ) -> str:
                    assert isinstance(user_message, str)
                    self._run_sent_texts.clear()
                    self._last_attempt_image_sent = False
                    if emit_visible:
                        self._run_sent_texts.add("审批续作已回复")
                        return "审批续作已回复"
                    return "<SILENCE>"

                class _FakeIntCfgItem:
                    def __init__(self, data: int) -> None:
                        self.data = data

                def _cfg_with_followup(k: str) -> object:
                    if k == "enable":
                        return _FakeCfgItem()
                    if k == "follow_up_window":
                        return _FakeIntCfgItem(60)
                    if k == "follow_up_max_total":
                        return _FakeIntCfgItem(300)
                    return orig_get_config(k)

                monkeypatch.setattr(ai_cfg_mod.ai_config, "get_config", _cfg_with_followup)
                monkeypatch.setattr(gs_agent_mod.GsCoreAIAgent, "run", _main_resume_run)
                reg = delivery_mod.get_ai_session_registry()
                reg.set_ai_session(main_sid, main_agent)
                fw_key = f"{main_sid}::{main_uid}"
                fw_states.pop(fw_key, None)
                try:
                    main_row = AIApprovalRequest(
                        request_id="req_main_resume_fw",
                        short_id="MF01",
                        category="tool_call",
                        title="主会话工具审批",
                        audience="user",
                        bot_id="console",
                        bot_self_id="100000000",
                        user_type="group",
                        group_id="group_1",
                        operator_user_id=main_uid,
                        origin_session_id=main_sid,
                        created_at=100,
                    )
                    await delivery_mod.reinject_approved(main_row, "执行完成")
                    assert in_followup_window(main_sid, main_uid, 60, 300) is False

                    emit_visible = True
                    await delivery_mod.reinject_approved(main_row, "执行完成")
                    assert in_followup_window(main_sid, main_uid, 60, 300) is True
                finally:
                    reg._ai_sessions.pop(main_sid, None)
                    fw_states.pop(fw_key, None)
            finally:
                await ac_mod.shutdown_approval_tasks()
                drop_hooks_for_kit(kit_id)
                unregister_agent_node("test_gate_coder")
                unregister_agent_node("test_master_only_node")
                ac_mod._TOOL_BODIES.clear()
                ac_mod._PENDING_OPERATORS.clear()

    asyncio.run(_scenario())
