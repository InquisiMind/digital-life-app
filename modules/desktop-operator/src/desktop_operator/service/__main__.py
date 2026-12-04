"""python -m desktop_operator.service serve：常驻服务的入口（被拉到后台时用的就是它）。"""

from desktop_operator.cli import main

raise SystemExit(main())
