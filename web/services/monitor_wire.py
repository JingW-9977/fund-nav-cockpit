"""大账户估值回包：工作视图照常传递，写回基线无损打包，实际使用时才展开。"""
import copyreg
import io
import pickle

try:
    from compression import zstd as _codec
except ImportError:  # Python 3.10–3.13 使用标准库 zlib；管道两端由同一解释器启动。
    import zlib as _codec

from core.config import CacheSnapshot


class _ReceivedSnapshot(CacheSnapshot):
    def __getattr__(self, name):
        if name != "baseline":
            raise AttributeError(name)
        # 私有 Pipe 两端使用同一份代码。字节只来自发送方对原始基线的编码，不读取磁盘现值。
        baseline = pickle.loads(_codec.decompress(self._packed_baseline))  # nosec B301
        return self.__dict__.setdefault("baseline", baseline)


def _empty_received_snapshot():
    # 成员和条目交由标准 pickle 协议还原，避免构造器重新按工作视图生成基线。
    return _ReceivedSnapshot.__new__(_ReceivedSnapshot)


def _reduce_snapshot(view):
    state = vars(view).copy()
    baseline = state.pop("baseline")
    state["_packed_baseline"] = _codec.compress(pickle.dumps(baseline, protocol=pickle.HIGHEST_PROTOCOL), 1)
    return _empty_received_snapshot, (), state, None, iter(view.items())


def dumps_monitor_reply(message):
    """只替换本条消息中 CacheSnapshot 的编码；共享视图引用仍由同一 Pickler 去重。"""
    buffer = io.BytesIO()
    writer = pickle.Pickler(buffer, protocol=pickle.HIGHEST_PROTOCOL)
    writer.dispatch_table = {**copyreg.dispatch_table, CacheSnapshot: _reduce_snapshot}
    writer.dump(message)
    return buffer.getvalue()
