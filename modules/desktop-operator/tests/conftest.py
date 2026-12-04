"""模块测试的装载：模块不装进环境，源码在 ../src，由这里加进 sys.path。

跑法（仓库根目录，用仓库自带的 .venv，依赖齐全、不另装）：

    .venv/bin/python -m pytest modules/desktop-operator/tests
"""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
