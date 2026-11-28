"""进程隔离 builder 子进程入口(协议见 web/services/build_process.py,业务见 web/services/build_jobs.py)。

子进程反序列化入口函数时会先导入它所在的模块及其上级包：`web.services` 包初始化即导入全部服务模块，
其中一些在导入期就从 `core.config.DATA_DIR` 派生可写路径。入口因此放在空包 `web` 下：先标记进程角色、
按主进程的数据根重设 `core.config`,再导入业务模块，导入期派生的路径随之落到同一数据根。
"""
import os
from pathlib import Path

ROLE_ENV = "FC_BUILD_PROCESS_ROLE"      # 与 build_process.ROLE_ENV 同值(本模块不能导入 web.services)


def prepare(settings) -> None:
    """标记 builder 角色，按主进程数据根重设 core.config。须先于任何业务模块导入。"""
    os.environ[ROLE_ENV] = "builder"
    if not settings:
        return
    from core import config
    config.DATA_DIR = Path(settings["data_dir"])
    config.CACHE_FILE = Path(settings["cache_file"])
    config.FUNDS_FILE = Path(settings["funds_file"])
    config.FUNDS_LOCK = config._InterProcessRLock(config.FUNDS_FILE.with_name(config.FUNDS_FILE.name + ".lock"))


def main(conn, epoch, settings) -> None:
    prepare(settings)
    from web.services import build_jobs
    build_jobs.serve(conn, epoch)
