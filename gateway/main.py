"""Gateway 入口 — 支持 master / instance / service 三种角色。

启动模式：
  1. master 模式（默认）：HTTP server + InstanceSupervisor（管理子进程）
     + 服务调度循环（扫服务队列 → 抢 lease → spawn 服务 worker）
  2. instance 模式（--instance <uuid>）：只跑这一个实例的 FeishuAdapter + Cron
  3. service 模式（--service <sid>）：一次性 worker，处理该服务到期事件后退出

master 不连飞书 WS、不跑 cron；instance 不起 HTTP server。
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from pathlib import Path

# 首 wake 竞态窗（2026-11-11 实锤：引擎重启后 1s 即说话，worker spawn 后还在
# boot，master 的 wake knock（SIGUSR2）打在未注册 handler 的默认处置上 →
# worker 被 31 号信号打死（rc=-31）→ supervisor 重启 → 首轮回复 +7~13s。
# 此处先 IGN 关掉窗口；收端 handler 在 asyncio loop 装好后由
# infrastructure/http/server.py add_signal_handler 接管（会覆盖 IGN）。
# boot 期间被 IGN 吞掉的 knock 不丢事：cron loop 是先 tick 再等拍，首轮
# 巡队天然捞起 boot 期间入账的事件。
# Windows 无 SIGUSR2 属性（引用即 AttributeError）→ hasattr 跳过（此处早于
# sys.path 注入，platform_compat 尚不可 import；boot 窗口兜底两平台一致）。
if hasattr(signal, "SIGUSR2"):
    signal.signal(signal.SIGUSR2, signal.SIG_IGN)

# 修复 SSL 证书：Claude Code 的 traffic-proxy 根 CA 会破坏真实 HTTPS 连接
# 必须在所有使用 SSL 的 import（lark_oapi、httpx 等）之前执行
_ssl_file = os.environ.get("SSL_CERT_FILE", "")
if "acp-traffic-proxy" in _ssl_file or not _ssl_file:
    import certifi
    os.environ["SSL_CERT_FILE"] = certifi.where()
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())

# 绕过本地流量代理，让飞书和智谱 API 直连外网
_no_proxy = os.environ.get("NO_PROXY", "")
_proxy_bypass = "open.feishu.cn,*.feishu.cn,open.bigmodel.cn,*.bigmodel.cn"
if _no_proxy:
    os.environ["NO_PROXY"] = f"{_no_proxy},{_proxy_bypass}"
    os.environ["no_proxy"] = os.environ["NO_PROXY"]
else:
    os.environ["NO_PROXY"] = _proxy_bypass
    os.environ["no_proxy"] = _proxy_bypass

# 将项目根目录加入 sys.path，确保所有模块可被 import
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from infrastructure.config import get_runtime_config_path, get_runtime_home


# Master/Supervisor 的 PID 文件统一在项目根 var/run/，
# 不能用 get_runtime_home() —— 那是 per-instance 路径（apps/<id>/data/）
def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _var_run_dir() -> Path:
    return _project_root() / "var" / "run"


def _setup_logging(instance_id: str = "") -> None:
    config_path = get_runtime_config_path()
    try:
        from infrastructure.ai import load_runtime_config
        cfg = load_runtime_config(config_path)
        log_level = cfg.get("logging", {}).get("level", "INFO")
    except Exception:
        log_level = "INFO"

    instance_tag = instance_id or "master"
    base_format = f"%(asctime)s [{instance_tag}] [%(name)s] %(levelname)s %(message)s"
    formatter = logging.Formatter(base_format, datefmt="%Y-%m-%d %H:%M:%S")

    root = logging.getLogger()
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    # 清掉默认 handlers（basicConfig 留下的）
    root.handlers.clear()

    # 1) stdout — 给 supervisor 重定向用
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    # 2) 主日志文件 — 每 1 天 rotate，超保留窗自动删（缺省 7 天，env LOG_RETENTION_DAYS）
    # 路径必须显式按 instance_id 解析：
    #   - instance 子进程 → apps/{id}/data/var/logs/digital-life.log（per-instance 审计）
    #   - master 进程     → 项目根 var/logs/digital-life.log（项目级审计）
    # 不能用 get_runtime_home()：它走 ContextVar/env fallback 到注册表第一个实例，
    # 结果 3 个子进程的 logger 全绑到 zero 的文件 —— alpha/beta 的实例日志自启动起从未被打开。
    # master 必须避开 per-instance 路径（和 _var_run_dir / PID 文件那条同款姿势）。
    try:
        from infrastructure.config import get_instance_data_dir
        from infrastructure.scheduler import log_gc
        if instance_id:
            data_dir = get_instance_data_dir(instance_id)
            log_dir = data_dir / "var" / "logs"
        else:
            log_dir = _project_root() / "var" / "logs"
        log_path = log_dir / "digital-life.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # handler 的构造统一收在 log_gc（2026-12-17）：此前这里只把 suffix 改成
        # "%Y-%m-%d.log"，extMatch 没跟着改，backupCount 从没删过东西；保留窗与
        # 捕获日志的清理共用 LOG_RETENTION_DAYS 一个旋钮。
        keep_days = log_gc.retention_days()
        file_handler = log_gc.make_daily_file_handler(log_path, keep_days=keep_days)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except Exception:
        # fall back: 仅 stdout
        pass


def _load_dotenv() -> None:
    runtime_home = get_runtime_home()
    config_path = get_runtime_config_path()
    try:
        from infrastructure.ai import load_runtime_dotenv
        load_runtime_dotenv(runtime_home=runtime_home, project_env=config_path.parent / ".env")
    except Exception as exc:
        logging.warning("Failed to load runtime .env: %s", exc)


def _write_pid(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()))


def _check_pid_alive(pid_file: Path) -> bool:
    """Return True if the pid file points to a running process."""
    try:
        existing = int(pid_file.read_text().strip())
        if existing and existing != os.getpid():
            # Windows 上 os.kill(pid, 0) 是 TerminateProcess 不是探活——走兼容层；
            # ours=True：号还得属于同一解释器的进程才算（防 PID 复用把无关进程
            # 当成「已在跑的 master」而拒绝启动）
            from infrastructure.platform_compat import pid_alive
            return pid_alive(existing, ours=True)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        pass
    return False


def _bind_playback_port() -> None:
    """把会话侧接到发声线的播放端口（语音栈重构 B2，2026-12-06）。

    发声线（voice_output）不 import 会话模块，只经 voice/ports 找端口。会话
    模块（web_voice）导入时自绑一次；这里再显式绑一次（幂等）——会承载会话
    或会发声的进程（master、实例 worker）不靠"恰好第一次导入"完成接线。
    加载失败只影响语音（发声线按"本进程无会话"工作），不拖垮引擎其余部分。
    """
    try:
        from infrastructure.perception import web_voice
        from infrastructure.perception.voice.ports import bind_playback_port

        bind_playback_port(web_voice.playback_provider)
    except Exception:
        logging.getLogger("gateway").exception(
            "voice session module failed to import — 发声线按「本进程无会话」工作")


def run_master() -> None:
    """master 进程：HTTP server + InstanceSupervisor。"""
    import asyncio
    from infrastructure.http.server import run_master_gateway

    master_pid = _var_run_dir() / "digital-life-master.pid"
    legacy_pid = _var_run_dir() / "digital-life.pid"  # 兼容旧 CLI
    if _check_pid_alive(master_pid) or _check_pid_alive(legacy_pid):
        existing = master_pid.read_text().strip() if master_pid.exists() else legacy_pid.read_text().strip()
        print(f"Master already running: pid={existing}")
        return
    _write_pid(master_pid)
    _write_pid(legacy_pid)

    logger = logging.getLogger("gateway.master")
    logger.info("Master gateway starting...")
    # 模块 CLI 垫片（var/bin + PATH 前插）：技能书教的裸命令（desktopctl/
    # desktop-wechat）在包装版新机上靠这一步可达——CLI 探测与 agent 终端
    # 同吃这一层。失败只记日志，不挡启动。
    try:
        from infrastructure.cli_shims import ensure_cli_shims

        ensure_cli_shims()
    except Exception:  # noqa: BLE001 — 垫片是增强，任何异常都不挡 master 起
        logger.warning("cli shims bootstrap failed", exc_info=True)
    _bind_playback_port()
    try:
        asyncio.run(run_master_gateway())
    finally:
        try:
            master_pid.unlink(missing_ok=True)
            legacy_pid.unlink(missing_ok=True)
        except OSError:
            pass


def run_instance(instance_id: str) -> None:
    """instance 子进程：只跑指定实例的 FeishuAdapter + Cron。"""
    import asyncio
    from gateway.parent_watch import watch_parent_and_die
    from infrastructure.http.server import run_instance_gateway

    pid_file = _var_run_dir() / f"digital-life-{instance_id}.pid"
    if _check_pid_alive(pid_file):
        print(f"Instance {instance_id} already running: pid={pid_file.read_text().strip()}")
        return
    _write_pid(pid_file)

    # 壳-引擎完全收拢（2026-11-08 zhp 拍板）：独立进程组（stop 整组语义保留）
    # 在壳 SIGKILL master 组时逸出成孤儿——收音类应用孤儿不安全（无头外放
    # TTS/脱管采集），父死 1s 内自发 SIGTERM 优雅退出，"保活不连坐"废止
    watch_parent_and_die()

    logger = logging.getLogger(f"gateway.instance.{instance_id[:8]}")
    logger.info("Instance gateway starting...")
    _bind_playback_port()
    try:
        asyncio.run(run_instance_gateway(instance_id))
    finally:
        try:
            pid_file.unlink(missing_ok=True)
        except OSError:
            pass


def run_service(service_id: str) -> None:
    """服务 worker 子进程：处理该服务的到期事件后退出（ephemeral，不留常驻）。"""
    from gateway.parent_watch import watch_parent_and_die
    from gateway.service_worker import run_service_worker

    watch_parent_and_die()   # 同 run_instance：壳退出全树收拢，服务 worker 不逸出
    code = run_service_worker(service_id)
    if code:
        raise SystemExit(code)


def main() -> None:
    parser = argparse.ArgumentParser(description="Digital Life gateway")
    parser.add_argument("--instance", default="", help="实例 UUID（不传则跑 master）")
    parser.add_argument("--service", default="", help="服务 ID（一次性 worker：处理到期事件后退出）")
    args = parser.parse_args()

    _load_dotenv()
    _setup_logging(instance_id=args.service or args.instance)

    if args.service:
        run_service(args.service)
    elif args.instance:
        run_instance(args.instance)
    else:
        run_master()


if __name__ == "__main__":
    main()
