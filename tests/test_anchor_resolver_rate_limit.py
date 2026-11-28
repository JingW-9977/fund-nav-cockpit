"""F10/smartbox 尝试后的限速覆盖解析和落盘异常。"""

from contextlib import nullcontext

import pytest

from core.engine import anchor_resolver as resolver


@pytest.mark.parametrize("failure_at", ["resolve", "save"])
def test_refresh_sleeps_after_failed_network_attempt(monkeypatch, failure_at):
    """解析或持久化失败都在抛回 worker 前完成 5 秒限速。"""
    calls = []
    monkeypatch.setattr(resolver, "_resolve_lock", nullcontext)
    monkeypatch.setattr(resolver, "_load", lambda: {})
    monkeypatch.setattr(resolver.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))

    def resolve(*args, **kwargs):
        calls.append(("resolve", args[0]))
        if failure_at == "resolve":
            raise RuntimeError("F10 failed")
        return {"anchor": "sz159697", "desc": "目标"}

    def save(cache):
        calls.append(("save", tuple(cache)))
        if failure_at == "save":
            raise RuntimeError("disk failed")

    monkeypatch.setattr(resolver, "resolve_anchor", resolve)
    monkeypatch.setattr(resolver, "_save", save)
    with pytest.raises(RuntimeError):
        resolver.get_resolved_anchor("019828", "鹏华国证石油天然气ETF联接", delay=5.0)
    assert calls[-1] == ("sleep", 5.0)
    assert calls.count(("sleep", 5.0)) == 1


def test_cache_hit_does_not_sleep(monkeypatch):
    """TTL 内合法缓存命中没有网络，自然无需占 5 秒。"""
    monkeypatch.setattr(resolver, "_resolve_lock", nullcontext)
    monkeypatch.setattr(resolver, "_load", lambda: {
        "019828": {
            "anchor": "sz159697", "desc": "目标",
            "anchor_source": "f10", "ts": 100.0,
        },
    })
    monkeypatch.setattr(
        resolver.time, "sleep",
        lambda seconds: pytest.fail(f"cache hit slept {seconds}"),
    )
    assert resolver.get_resolved_anchor("019828", now=101.0, delay=5.0)["anchor"] == "sz159697"
