"""`python -m wechat_perception` 等同于 wechat-perception 命令：只读自检。"""

from __future__ import annotations

import sys

from wechat_perception.cli import main

if __name__ == "__main__":
    sys.exit(main())
