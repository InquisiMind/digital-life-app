"""模块测试的装载：模块不装进环境，源码在 ../src，由这里加进 sys.path。

跑法（仓库根目录，用仓库自带的 .venv，依赖齐全、不另装）：

    .venv/bin/python -m pytest modules/desktop-operator/tests
"""

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture(autouse=True)
def _no_resident_capture(monkeypatch):
    """测试一律关掉常驻截图进程：既有的截图路测试（stub 单发助手）不受影响，
    也不在测试环境里真去编译、拉起截图进程。常驻客户端自己的行为有专测。"""
    monkeypatch.setenv("DESKOP_RESIDENT_CAPTURE", "0")
