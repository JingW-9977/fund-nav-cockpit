"""v1.10.18 T57 后测试用的 UserStore 替身。

legacy `store=None → 全局 data/funds.json` 分支收口后,业务函数一律 store 必传
(`core.user_store.require_store`)。原先靠 `patch("web.services.X.load_funds", return_value=...)` /
`patch("...save_funds")` 喂数据的测试,改为传一个内存版 store:

- 读(`load_funds` / `load_funds_with_status` / `load_funds_raw_with_status`)返回 `funds` **同一对象**,
  与旧 patch 的 `return_value` 语义一致(测试可事后检查行是否被就地改写);
- `save_funds` / `save_user_cache` 是 `Mock`(可 `assert_called_once()` / 看 `call_args`),
  副作用只更新内存,不落盘;
- `lock` 是进程内 RLock(不碰锁文件),`username` 默认 `tester`,`funds_file` / `history_file`
  仍按 `UserStore` 规则落在(已被 conftest 重定向的)临时 DATA_DIR 下,只 stat 不写。

要真落盘 / 真走迁移链的测试仍用真 `UserStore`(monkeypatch DATA_DIR 到 tmp_path)。
"""
from pathlib import Path
from threading import RLock
from unittest.mock import Mock

from core.config import FUNDS_STATUS_OK
from core.user_store import UserStore


class FakeStore(UserStore):
    """内存版 UserStore:不碰磁盘。`funds` / `status` / `user_cache` 可随时改。"""

    def __init__(self, funds=None, username="tester", status=FUNDS_STATUS_OK, root=None):
        super().__init__(username)
        if root is not None:
            self.root = Path(root)      # 真要落 history 文件的测试:指到 tmp_path
        self.funds = [] if funds is None else funds
        self.status = status
        self.user_cache = {}
        self._lock = RLock()
        self.save_funds = Mock(side_effect=self._save_funds)
        self.save_user_cache = Mock(side_effect=self._save_user_cache)

    @property
    def lock(self):
        return self._lock

    def exists(self):
        return True

    def ensure_dirs(self):
        pass

    def load_funds(self):
        return self.funds

    def load_funds_with_status(self):
        # v1.12.19:经 load_funds 取行 —— 用例 monkeypatch load_funds 注入磁盘视图时,
        # load_funds_with_status / load_funds_table(结算锁内重读)看到的是同一份。
        return self.load_funds(), self.status

    def load_funds_raw_with_status(self):
        return self.funds, self.status

    def _save_funds(self, fl):
        self.funds = fl

    def load_user_cache(self):
        return self.user_cache

    def _save_user_cache(self, funds_map):
        self.user_cache = funds_map
