"""v1.6.34 #8:/healthz(liveness)+ /readyz(readiness)端点契约测试。

/healthz 已有 test_spa_routes.py 覆盖各 SPA 路径,这里专门盯 /readyz 的三个检查项 +
status / http_code 映射 + 不触发后端依赖(不读 JSON、不抓行情)。TestClient 跑真实 app
(中间件齐全)。R10:readyz 的数据路径统一从 core.config.DATA_DIR 派生(每次调用现算),
所以只需 patch **一个根**(core.config.DATA_DIR)+ SPA_INDEX / os.access,
不再各 patch 三个路径常量;临时树布局与真实 data/ 同构,不污染真实仓库 data/。
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from web.main import app

client = TestClient(app)


def _make_ready_layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """构造 readyz 全 ok 的临时目录:dist/index.html + data/funds.json。

    返回 (spa_index, funds_json, data_dir)。所有文件 size>0、可读、可写。
    """
    # SPA dist
    spa_dir = tmp_path / "frontend" / "dist"
    spa_dir.mkdir(parents=True)
    spa_index = spa_dir / "index.html"
    spa_index.write_text("<!doctype html><div id=root></div>", encoding="utf-8")

    # data/ + funds.json
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    funds_json = data_dir / "funds.json"
    # 故意写一段非 JSON 的 bytes —— 测试 /readyz 不应 parse,size>0 即可
    funds_json.write_text("not-real-json-on-purpose", encoding="utf-8")

    return spa_index, funds_json, data_dir


class TestHealthzLiveness:
    """/healthz 保留 liveness 语义,v1.6.34 拆 readiness 后不应回归。"""

    def test_healthz_returns_200_with_version(self):
        r = client.get("/healthz")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        # version 至少是非空 str(具体值由 git describe / FC_VERSION 决定,这里不固化)
        assert isinstance(body["version"], str) and body["version"]


class TestReadyzAllOk:
    """case 1:全 ok → 200 status=ok,3 个 check 都 ok;再平衡 policy 不再参与 readiness。"""

    def test_all_checks_ok_returns_200(self, tmp_path):
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["checks"]["spa"]["status"] == "ok"
        assert body["checks"]["funds_json"]["status"] == "ok"
        assert body["checks"]["data_writable"]["status"] == "ok"
        assert "policy" not in body["checks"]
        assert isinstance(body["version"], str) and body["version"]


class TestReadyzSpaMissing:
    """case 2:dist/index.html 缺 → 503 status=fail,checks.spa=fail。"""

    def test_spa_missing_returns_503_fail(self, tmp_path):
        _, funds_json, data_dir = _make_ready_layout(tmp_path)
        # 指向不存在的 index.html
        missing_spa = tmp_path / "frontend" / "dist" / "__not_built__" / "index.html"
        with patch("web.routes.page_routes.SPA_INDEX", missing_spa), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        assert r.status_code == 503
        body = r.json()
        assert body["status"] == "fail"
        assert body["checks"]["spa"]["status"] == "fail"
        # 其它两项仍 ok(仅 spa 失败也足以 fail / 503)
        assert body["checks"]["funds_json"]["status"] == "ok"
        assert body["checks"]["data_writable"]["status"] == "ok"

    def test_spa_exists_but_empty_is_fail(self, tmp_path):
        # size==0 也视为 fail(uvicorn mount 空 index.html 会让前端整个不可用)
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        spa_index.write_text("", encoding="utf-8")
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        assert r.status_code == 503
        assert r.json()["checks"]["spa"]["status"] == "fail"


class TestReadyzDataNotWritable:
    """case 4:data/ 不可写(mock os.access)→ 503 status=fail,checks.data_writable=fail。"""

    def test_data_not_writable_returns_503_fail(self, tmp_path):
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        real_access = os.access

        def fake_access(path, mode):
            # data_dir 的 W_OK 写探测返 False,其它一律放真实结果(含 funds.json 的 R_OK)
            if mode == os.W_OK and Path(path) == data_dir:
                return False
            return real_access(path, mode)

        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir), \
             patch("web.routes.page_routes.os.access", side_effect=fake_access):
            r = client.get("/readyz")
        assert r.status_code == 503
        body = r.json()
        assert body["status"] == "fail"
        assert body["checks"]["data_writable"]["status"] == "fail"


class TestReadyzFundsJsonMissing:
    """funds.json 缺 / 不可读 / 空 → 200 degraded(v1.6.34 codex 轮1 P1 #1 弱化)。

    core/config.py:load_funds → load_json_file(FUNDS_FILE, {}) 明确允许文件不存在/
    损坏 JSON 回退空 dict,空仓首装与文件偶发损坏都不会让 app 跑不起来,
    所以缺失只算 degraded(可见但不阻 deploy)而非 critical。
    """

    def test_funds_json_missing_returns_degraded_200(self, tmp_path):
        # 「空仓首装」路径:funds.json 还没创建,app 仍可正常使用(持仓为空列表)
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        funds_json.unlink()   # R10:路径从 DATA_DIR 派生,「缺失」就真删文件
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "degraded"
        assert body["checks"]["funds_json"]["status"] == "warning"
        assert "missing" in body["checks"]["funds_json"]["reason"]

    def test_funds_json_empty_returns_degraded_200(self, tmp_path):
        # 文件存在但 size==0:算 degraded(同 load_funds fallback 为空,业务不挂)
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        funds_json.write_text("", encoding="utf-8")
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "degraded"
        assert body["checks"]["funds_json"]["status"] == "warning"


class TestReadyzNoSideEffects:
    """红线:/readyz 必须不 parse funds.json(锁竞争 / 慢)、不抓行情、不刷新缓存。

    funds.json 故意写非合法 JSON,/readyz 仍应当成 ok —— 证明根本没 parse。
    """

    def test_readyz_does_not_parse_funds_json(self, tmp_path):
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        funds_json.write_text("this is intentionally NOT valid JSON {{{{", encoding="utf-8")
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        # 非合法 JSON 但 size>0 → funds_json 检查应该 pass
        assert r.status_code == 200
        assert r.json()["checks"]["funds_json"]["status"] == "ok"


class TestReadyzMultiUserFunds:
    """v1.9.0:readyz 持仓检查优先认 data/users/*/funds.json(报用户数);legacy 布局仍 ok。"""

    def test_users_layout_ok_with_count(self, tmp_path):
        from unittest.mock import patch
        spa_index, _, data_dir = _make_ready_layout(tmp_path)
        for name in ("admin", "alice"):
            d = data_dir / "users" / name
            d.mkdir(parents=True)
            (d / "funds.json").write_text('{"funds": []}', encoding="utf-8")
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        body = r.json()
        assert body["checks"]["funds_json"]["status"] == "ok"
        assert body["checks"]["funds_json"]["users"] == 2

    def test_legacy_layout_still_ok(self, tmp_path):
        from unittest.mock import patch
        spa_index, funds_json, data_dir = _make_ready_layout(tmp_path)
        with patch("web.routes.page_routes.SPA_INDEX", spa_index), \
             patch("core.config.DATA_DIR", data_dir):
            r = client.get("/readyz")
        body = r.json()
        assert body["checks"]["funds_json"]["status"] == "ok"
        assert body["checks"]["funds_json"].get("layout") == "legacy"
