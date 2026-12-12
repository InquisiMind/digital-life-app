"""打包版解释器的启动钩子——出包时原样拷成 deps/sitecustomize.py（deps-site 步骤）。

包里的第三方依赖装在 deps/ 一个目录里，壳用 PYTHONPATH 指给解释器。PYTHONPATH 上的
目录只是普通查找路径：里面的 .pth 配置文件不会被处理。个别依赖正是靠 .pth 才能用
——Windows 上的 pywin32：靠它把 win32、win32\\lib 挂上查找路径、登记 pywintypes312.dll
所在的目录。不处理，这个包一个模块都导入不了，连带 mcp 也起不来（2026-12-12 云端
出包实锤：import 失败 mcp: No module named 'pywintypes'）。

解释器启动时 site 模块会自动导入 sitecustomize——deps 本来就在 PYTHONPATH 上，所以
把这个文件放进 deps 即可，壳不用多传任何参数。它自己看自己在哪，把所在目录按
site 目录登记（site.addsitedir：处理里面的 .pth）。

引擎拉起的子进程（实例 worker、模块进程）继承 PYTHONPATH，同样走这一步。
本文件只随包出，不进开发环境的查找路径；开发态用的是虚拟环境里正常装的依赖。
"""
import os
import site

site.addsitedir(os.path.dirname(os.path.abspath(__file__)))
