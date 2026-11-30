"""Instance bootstrap module.

实例创建逻辑的正式归属层（不是 scripts/ 本地工具）。由：
  - master 启动时 seed_factory_presets()（出厂预置小满+小力+内部群）调
  - 控制台 POST /api/system/instances 调
  - CLI python -m infrastructure.bootstrap.instance 调
"""
