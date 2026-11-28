"""Decimal 工具与自定义 JSON 响应类。

Decimal 转换逻辑（`D` / `PLACES_*`）现集中在 `core.money`（core 层可复用），
本模块只补上 Web 专属的 `DecimalJSONResponse`。旧的 `from web.decimal_utils import D, PLACES_*`
仍可用（re-export）。
"""
import json
import time
from typing import Any

from fastapi.responses import JSONResponse

from core.money import (
    D as D,
    PLACES_COST as PLACES_COST,
    PLACES_MONEY as PLACES_MONEY,
    PLACES_PNL as PLACES_PNL,
    PLACES_SHARES as PLACES_SHARES,
    decimal_default as _default,
)
from web.observability import record_stage


class DecimalJSONResponse(JSONResponse):
    """项目默认响应类：render() 与 Starlette JSONResponse 相同，只多一个 `decimal_default` 钩子。

    v1.12.8 更正：旧注释称本类「显式把 Decimal 转字符串，覆盖所有响应路径」，不成立。
    - 路由返回普通 dict 时，FastAPI `serialize_response` 先经 `jsonable_encoder` 把 Decimal
      转成 float（无小数位时为 int），到 render() 时已没有 Decimal，wire 上是 JSON 数字；
    - 带 response_model（含由返回类型注解推断）的路由先经 Pydantic 序列化，JSON 模式下
      Decimal 已是字符串；
    - 只有直接以本响应类构造、未经 `jsonable_encoder` 的内容，Decimal 才由钩子转成定点字符串
      （Starlette 原生 JSONResponse 遇到 Decimal 会抛 TypeError）。
    各端点金额字段的实际 wire 形态见 docs/API.md「1. 说明」。
    """

    def render(self, content: Any) -> bytes:
        started = time.perf_counter()
        try:
            return json.dumps(
                content,
                ensure_ascii=False,
                allow_nan=False,
                indent=None,
                separators=(",", ":"),
                default=_default,
            ).encode("utf-8")
        finally:
            # v1.12.53:JSON 渲染耗时;路由返回字典时 FastAPI 先跑的 jsonable_encoder 不在此段。
            record_stage("response_render", (time.perf_counter() - started) * 1000)
