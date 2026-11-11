# Quickstart：两种运行形态

## 单进程简化模式（开发 / 最小部署）

全部模块装进一个进程（HTTP + 飞书 + 闹钟 + 实例唤醒）：

```bash
digital-life start --single     # （现有 legacy 入口保留，FR-017）
```

适合：本机调试、单人单实例。不需要保活后端。

## 多进程分层模式（目标形态）

每类角色一个进程，事件队列互联：

```bash
digital-life start              # 起各模块进程 + 实例进程（经保活方法声明/收编）
digital-life status             # 看每个进程的声明与心跳
digital-life restart --only <name>   # 滚动发布：点名停一个，看护用新代码拉起
```

模块清单：飞书适配 / 闹钟 / 精力模拟 / 感知守护 / 语音前端 / 控制台前端 / 实例×N / 支撑守护（TTS 等）。

## 保活后端选择

- 内建看护（默认，跨平台一致）
- launchd（Mac）/ systemd（生产）：scripts/deploy/ 有单元模板，实现同一声明/收编约定

## 切换与回滚

两形态行为等价（同一套模块库，容器不同）。出问题可切回单进程模式整体回滚。
