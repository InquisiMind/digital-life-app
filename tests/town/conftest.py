"""小镇模块测试：把 modules/town 加进 sys.path（模块是独立顶层目录，不在包树下）。"""

import sys
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parents[2] / "modules" / "town"
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))
